"""Agent 运行时：模型抽取 + 本地工具 + 状态机，一单一条可回溯的 trace。

为什么自己写这一层，而不是套 LangChain / AgentScope：
1/16 评审在**断网机器**上跑一键脚本，任何框架依赖都得预装进统一镜像，
只要有一步 pip 拉不到，作品直接不进入评审。所以这一层只用标准库。
更关键的是：填单是"槽位填充 + 确定性校验"，工具边界清楚，
用几十行的显式状态机比通用 agent 框架更稳，也更好讲清楚。

设计约束（和 fields.py 的分工）：
- 业务规则只在 fields.postprocess 里实现一次，工具层不复制规则；
- 工具负责"查询/校验/出单"，状态机负责"下一步做什么"；
- 每一步都留 trace，demo 与排障都靠它，评审也能看到决策过程。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import fields

AGENT_VERSION = "dict2slip-agent/0.1"

# 多轮时可以从上一轮继承的字段：只有柜员口述出来的那些。
# amount_cn 是从金额派生的，payer_* 是业务上下文，都不能当"上一轮记忆"往下传。
CARRY_FIELDS = ("payee_name", "payee_account", "amount", "purpose", "urgent")


@dataclass
class Tool:
    """一个可被模型或状态机调用的本地工具。"""

    name: str
    description: str
    args_schema: dict
    fn: Callable[..., Any]

    def as_tool_schema(self) -> dict:
        """OpenAI tools 协议格式，供 SGLang 侧做 tool calling 时使用。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_schema,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise KeyError(f"未注册的工具：{name}")
        return self._tools[name]

    def call(self, tool_name: str, **kwargs) -> Any:
        # 参数名用 tool_name：工具自身可能有名为 name 的入参（如 lookup_account）
        return self.get(tool_name).fn(**kwargs)

    def schemas(self) -> list[dict]:
        return [t.as_tool_schema() for t in self._tools.values()]

    def names(self) -> list[str]:
        return list(self._tools)


def _digits(s: str) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def mask(account: str) -> str:
    """卡号一律打码再进 trace，避免演示时把整串号写进日志。"""
    no = str(account or "")
    if len(no) <= 10:
        return no
    return no[:6] + "*" * (len(no) - 10) + no[-4:]


class AgentRuntime:
    """一单的完整编排：感知 → 查账户 → 校金额 → 限额 → 出单 → 追问/放行。"""

    def __init__(self, brain, book):
        self.brain = brain
        self.book = book
        self.tools = ToolRegistry()
        self._register_tools()

    # ---------------------------------------------------------- 工具注册
    def _register_tools(self) -> None:
        self.tools.register(Tool(
            name="lookup_account",
            description="按完整账号或尾号查本地账户表，尾号撞号时用口述户名二次消歧。返回命中数与被打码的候选。",
            args_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "口述里出现的账号或尾号"},
                    "name": {"type": "string", "description": "口述里的收款人户名，可为空"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            fn=self._tool_lookup_account,
        ))
        self.tools.register(Tool(
            name="validate_amount",
            description="把口述金额解析成两位小数，并生成中文大写，用于大小写一致性校验。",
            args_schema={
                "type": "object",
                "properties": {"raw": {"type": "string", "description": "模型抽出的金额字符串"}},
                "required": ["raw"],
                "additionalProperties": False,
            },
            fn=self._tool_validate_amount,
        ))
        self.tools.register(Tool(
            name="check_limit",
            description="判断金额是否超过单笔转账限额，超过则必须走大额审批。",
            args_schema={
                "type": "object",
                "properties": {"amount": {"type": "string", "description": "两位小数金额字符串"}},
                "required": ["amount"],
                "additionalProperties": False,
            },
            fn=self._tool_check_limit,
        ))
        self.tools.register(Tool(
            name="emit_voucher",
            description="按字段口径生成最终单据：补全账号、算大写、收集校验问题与追问话术。",
            args_schema={
                "type": "object",
                "properties": {"doc": {"type": "object", "description": "已抽取的字段字典"}},
                "required": ["doc"],
                "additionalProperties": False,
            },
            fn=self._tool_emit_voucher,
        ))

    # ---------------------------------------------------------- 工具实现
    def _tool_lookup_account(self, query: str, name: str = "") -> dict:
        hits = self.book.resolve(query, name)
        out = {
            "count": len(hits),
            "unique": None,
            "candidates": [
                {"name": h["name"], "bank": h["bank"], "account_masked": mask(h["account"])}
                for h in hits
            ],
        }
        if len(hits) == 1:
            out["unique"] = {
                "name": hits[0]["name"],
                "bank": hits[0]["bank"],
                "account": hits[0]["account"],
            }
        return out

    def _tool_validate_amount(self, raw: str) -> dict:
        value = fields.parse_amount(raw)
        if value is None:
            return {"ok": False, "value": "", "cn": ""}
        return {"ok": True, "value": fields.money_str(value), "cn": fields.to_cn_amount(value)}

    def _tool_check_limit(self, amount: str) -> dict:
        value = fields.parse_amount(amount)
        limit = self.book.per_transfer_limit
        if value is None:
            return {"ok": False, "within_limit": False, "limit": limit}
        return {"ok": True, "within_limit": value <= limit, "limit": limit}

    def _tool_emit_voucher(self, doc: dict) -> dict:
        return fields.postprocess(doc, self.book)

    # ---------------------------------------------------------- 编排
    def fill(self, text: str, ctx: dict | None = None,
             known: dict | None = None, turn: int = 1) -> dict:
        started = time.time()
        trace: list[dict] = []

        def step(name: str, tool: str, args: dict, result: Any, ms: int, note: str = "") -> None:
            trace.append({
                "step": len(trace) + 1,
                "stage": name,
                "tool": tool,
                "args": args,
                "result": result,
                "note": note,
                "ms": ms,
            })

        # 1) 感知：模型（或 mock 规则替身）把口述变成字段
        t = time.time()
        got = self.brain.extract(text, ctx or self.book.payer_context, known)
        raw = dict(got.get("raw") or {})
        # mock 替身不读提示词，多轮时得手动把上一轮已确认的字段补到空位上，
        # 否则第二轮只会看到本轮这一小段口述。模型模式下这件事由提示词完成。
        # 只继承"柜员口述出来的"字段：amount_cn 是派生值、payer_* 是上下文，
        # 继承它们会在改金额时留下一个对不上的旧大写。
        if known:
            for key in CARRY_FIELDS:
                if known.get(key) and not raw.get(key):
                    raw[key] = known[key]
        step("perceive", "model_extract",
             {"turn": turn, "text": text[:60] + ("…" if len(text) > 60 else "")},
             {"fields_filled": [k for k, v in raw.items() if v]},
             int((time.time() - t) * 1000),
             note="mock 模式为规则替身，非模型能力")

        # 2) 查账户：只信听见的数字，补全留在本地
        tail = _digits(raw.get("payee_account", ""))
        if tail:
            t = time.time()
            got_acct = self.tools.call("lookup_account", query=tail, name=raw.get("payee_name", ""))
            note = "唯一命中，补全账号" if got_acct["unique"] else (
                f"撞号 {got_acct['count']} 个，交给人来选" if got_acct["count"] > 1 else "账户表未命中，拦下"
            )
            # trace 只留打码后的号，完整账号只在内存里用于补全
            shown = {
                "count": got_acct["count"],
                "unique": ({**got_acct["unique"], "account": mask(got_acct["unique"]["account"])}
                           if got_acct["unique"] else None),
                "candidates": got_acct["candidates"],
            }
            step("resolve_account", "lookup_account", {"query": tail}, shown,
                 int((time.time() - t) * 1000), note=note)
            if got_acct["unique"]:
                raw["payee_account"] = got_acct["unique"]["account"]
                if not raw.get("payee_name"):
                    raw["payee_name"] = got_acct["unique"]["name"]

        # 3) 校金额：解析 + 大写，必须大小写一致
        if raw.get("amount"):
            t = time.time()
            got_amt = self.tools.call("validate_amount", raw=raw["amount"])
            step("normalize_amount", "validate_amount", {"raw": raw["amount"]}, got_amt,
                 int((time.time() - t) * 1000),
                 note="解析成功" if got_amt["ok"] else "金额无法识别，交给后处理报错")
            if got_amt["ok"]:
                raw["amount"] = got_amt["value"]
                if not raw.get("amount_cn"):
                    raw["amount_cn"] = got_amt["cn"]

        # 4) 限额：超了就不许放行
        if raw.get("amount"):
            t = time.time()
            got_lim = self.tools.call("check_limit", amount=raw["amount"])
            step("limit_check", "check_limit", {"amount": raw["amount"]},
                 {"within_limit": got_lim["within_limit"], "limit": got_lim["limit"]},
                 int((time.time() - t) * 1000),
                 note="未超限" if got_lim["within_limit"] else "超单笔限额，需大额审批")

        # 5) 出单：业务规则全部在 fields.postprocess
        t = time.time()
        doc = self.tools.call("emit_voucher", doc=raw)
        step("compose", "emit_voucher",
             {"ready": doc["ready"], "missing": doc["missing"], "issues": len(doc["issues"])},
             {"ready": doc["ready"], "question": doc["question"]},
             int((time.time() - t) * 1000),
             note="可落单" if doc["ready"] else "待补充/待人工确认")

        out = dict(doc)
        out.update({
            "input": text,
            "raw": raw,
            "turn": turn,
            "latency_ms": int((time.time() - started) * 1000),
            "model_latency_ms": got.get("latency_ms", 0),
            "mode": got.get("mode", "model"),
            "agent": AGENT_VERSION,
            "tools": self.tools.names(),
            "trace": trace,
        })
        return out

    def tool_schemas(self) -> list[dict]:
        """给 SGLang 侧 tool calling 用的工具清单（D1 之后可选启用）。"""
        return self.tools.schemas()


def dump_trace(result: dict, max_chars: int = 400) -> str:
    """把一单的 trace 压成一行可读文本，便于日志与 demo 字幕。"""
    parts = []
    for s in result.get("trace") or []:
        parts.append(f"{s['step']}.{s['stage']}({s['tool']}) {s['note']} [{s['ms']}ms]")
    line = " → ".join(parts)
    return line[:max_chars]


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)
