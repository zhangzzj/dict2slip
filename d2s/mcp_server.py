"""MCP 服务端：把本地确定性工具按 Model Context Protocol 暴露到独立进程。

为什么真跑一层协议，而不是在代码里"假装有"：
- 账户查询、限额校验、账户状态这类工具，评审最该追问的是"数据在哪、谁在算"。
  走 MCP 之后工具跑在另一个进程，主程序连账户表地址都不用知道，
  这正好对上银行"数据不出主机"的要求；
- 协议本身就是 JSON-RPC 2.0，标准库能实现，断网可跑，不引任何依赖；
- 将来换模型或换 Agent 框架，这层工具不用重写。

协议行为：
    stdin  每行一条 JSON-RPC 消息
    stdout 每行一条 JSON-RPC 响应（绝不允许打印别的东西，否则客户端解析就崩）
    stderr 日志

支持的方法：initialize / tools/list / tools/call，
以及 notifications/initialized 这类没有 id 的通知（不回包）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import fields, payables
from .accounts import AccountBook

PROTOCOL = "2025-06-18"
SERVER_INFO = {"name": "dict2slip-tools", "version": "1.0.0"}


def _tool_defs() -> list[dict]:
    return [
        {
            "name": "lookup_account",
            "description": "按完整账号或尾号查本地账户表。尾号撞号时用户名二次消歧；返回命中数与打码后的候选。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "账号或尾号"},
                    "name": {"type": "string", "description": "口述户名，可为空"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "account_status",
            "description": "查收款账户状态：normal 正常 / frozen 冻结 / dormant 久悬 / closed 销户。非正常状态不得出单。",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "账号或尾号"}},
                "required": ["query"],
            },
        },
        {
            "name": "check_limit",
            "description": "判断金额是否超过单笔转账限额，超过时给出拆分方案。",
            "inputSchema": {
                "type": "object",
                "properties": {"amount": {"type": "string", "description": "金额字符串"}},
                "required": ["amount"],
            },
        },
        {
            "name": "list_payables",
            "description": "查应付台账：按账期和状态列出待付款项（含已付标记）。Agent 靠它自己知道该结哪一批，不用人先整理清单。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "period": {"type": "string", "description": "账期前缀，如 2026-12；留空为全部"},
                    "status": {"type": "string", "description": "open 未付 / paid 已付；留空为全部"},
                },
            },
        },
        {
            "name": "emit_voucher",
            "description": "按字段口径生成单据：补全账号、算大写、收集校验问题与追问话术。",
            "inputSchema": {
                "type": "object",
                "properties": {"doc": {"type": "object", "description": "字段字典"}},
                "required": ["doc"],
            },
        },
    ]


class McpServer:
    def __init__(self, book: AccountBook, ledger: dict | None = None):
        self.book = book
        self.ledger = ledger if ledger is not None else payables.load()

    # ------------------------------------------------------------ 工具实现
    def _mask(self, no: str) -> str:
        no = str(no or "")
        if len(no) <= 10:
            return no
        return no[:6] + "*" * (len(no) - 10) + no[-4:]

    def lookup_account(self, query: str, name: str = "") -> dict:
        hits = self.book.resolve(query, name)
        out = {
            "count": len(hits),
            "unique": None,
            "candidates": [
                {"name": h["name"], "bank": h["bank"],
                 "account_masked": self._mask(h["account"]),
                 "status": h.get("status", "normal")}
                for h in hits
            ],
        }
        if len(hits) == 1:
            out["unique"] = {
                "name": hits[0]["name"], "bank": hits[0]["bank"],
                "account": hits[0]["account"],
                "status": hits[0].get("status", "normal"),
            }
        return out

    def account_status(self, query: str) -> dict:
        hits = self.book.resolve(query)
        if not hits:
            return {"found": False, "status": "", "name": ""}
        h = hits[0]
        status = h.get("status", "normal")
        return {
            "found": True,
            "status": status,
            "name": h["name"],
            "bank": h["bank"],
            "tail": h["account"][-4:],
            "blocking": status != "normal",
        }

    def check_limit(self, amount: str) -> dict:
        value = fields.parse_amount(amount)
        limit = self.book.per_transfer_limit
        if value is None:
            return {"ok": False, "within_limit": False, "limit": limit}
        rest = max(float(value) - limit, 0.0)
        return {
            "ok": True,
            "value": fields.money_str(value),
            "within_limit": value <= limit,
            "limit": limit,
            "split": [limit, round(rest, 2)] if value > limit else [],
        }

    def emit_voucher(self, doc: dict) -> dict:
        return fields.postprocess(doc, self.book)

    def list_payables(self, period: str = "", status: str = "") -> dict:
        return payables.query(self.ledger, period=period or "", status=status or "")

    # ------------------------------------------------------------ 分发
    def call(self, name: str, args: dict) -> dict:
        fn = {
            "lookup_account": self.lookup_account,
            "account_status": self.account_status,
            "check_limit": self.check_limit,
            "list_payables": self.list_payables,
            "emit_voucher": self.emit_voucher,
        }.get(name)
        if fn is None:
            raise ValueError(f"未知工具：{name}")
        return fn(**(args or {}))

    def handle(self, msg: dict) -> dict | None:
        method = msg.get("method")
        mid = msg.get("id")
        if mid is None:
            return None                      # 通知不回包
        if method == "initialize":
            return _ok(mid, {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            })
        if method == "tools/list":
            return _ok(mid, {"tools": _tool_defs()})
        if method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            try:
                result = self.call(name, params.get("arguments") or {})
                return _ok(mid, {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "isError": False,
                })
            except Exception as exc:  # noqa: BLE001 - 协议层必须把错误包成正常响应
                return _ok(mid, {
                    "content": [{"type": "text", "text": f"工具执行失败：{exc}"}],
                    "isError": True,
                })
        return {
            "jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"不支持的方法：{method}"},
        }


def _ok(mid, result) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Dict2Slip MCP 工具服务")
    ap.add_argument("--accounts", default=None)
    ap.add_argument("--payables", default=None)
    args = ap.parse_args(argv)

    book = AccountBook(Path(args.accounts) if args.accounts else None)
    ledger = payables.load(args.payables) if args.payables else payables.load()
    server = McpServer(book, ledger)
    print(f"[mcp] dict2slip-tools 就绪，账户 {len(book.accounts)} 条，台账 {len(ledger.get('items') or [])} 条",
          file=sys.stderr, flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print("[mcp] 收到非法 JSON，已丢弃", file=sys.stderr, flush=True)
            continue
        resp = server.handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
