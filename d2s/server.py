"""HTTP 服务：一个填单接口、一个批量接口、一个静态页。

刻意只用标准库，不引 FastAPI/uvicorn：评审在断网机器上跑一键脚本，
少一个依赖就少一个起不来的理由。批量并发靠线程池，够 50 单压测用。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import blueprint, chat, decide, fields, intent, taskrun, team
from .accounts import AccountBook
from .agent import AGENT_VERSION, AgentRuntime
from .brain import Brain, ModelError
from .memory import PayMemory
from .obs import Observability
from .session import SessionStore

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
MAX_BATCH = 50
MAX_TURNS = 8


class App:
    def __init__(self, brain: Brain, book: AccountBook, batch_workers: int = 8,
                 double_check: bool = False, use_mcp: bool = True,
                 memory_path: str | None = None, persist_memory: bool = True):
        self.brain = brain
        self.book = book
        # 记忆跟着柜口走，不跟着对话走：会话结束、服务重启都还在。
        # 评测必须关掉它（persist_memory=False）：否则同一份历史会在用例之间串味，
        # 测出来的就不再是"这一句能不能办"，而是"这台机器记得多少"。
        self.memory = (PayMemory(Path(memory_path) if memory_path else ROOT / "data" / "memory.json",
                                 seed=ROOT / "data" / "memory.seed.json")
                       if persist_memory else None)
        self.obs = Observability()
        self.runtime = AgentRuntime(brain, book, double_check=double_check,
                                    use_mcp=use_mcp, memory=self.memory)
        self.double_check = double_check
        self.sessions = SessionStore()
        self.pool = ThreadPoolExecutor(max_workers=batch_workers)

    def fill(self, text: str, ctx: dict | None = None, sid: str | None = None) -> dict:
        """单笔填单。带 session_id 时走多轮：追问 → 补充 → 出单/改单/作废。"""
        text = (text or "").strip()
        if not text:
            return {"input": "", "error": "口述内容为空", "ready": False, "done": False}
        # 第一句没带 session_id 也要当场建一个：不建，下一句就接不上这一单，
        # 用户说"改成八千五"会被当成新单一从头问起。
        if not sid:
            sid = self.sessions.new_id()
        st = self.sessions.append(sid, text)
        if st["turns"] > MAX_TURNS:
            self.sessions.drop(sid)
            return {"input": text, "error": f"同一单超过 {MAX_TURNS} 轮仍未补齐，已结束，请重新开单",
                    "ready": False, "done": False, "session_id": sid}
        merged = SessionStore.merged_text(st)
        out = self._safe_fill(merged, ctx, known=st.get("known") or {}, turn=st["turns"],
                              route_text=text, pending=st.get("pending"))
        out["session_id"] = sid
        out["turn"] = st["turns"]
        # 作废：会话直接结束，别再让下一句接在这张作废的单上
        if out.get("cancelled"):
            self.sessions.drop(sid)
            out["done"] = True
            return out
        out["done"] = bool(out.get("ready")) and not out.get("error")
        # 出单后仍保留会话：柜面最常见的是"金额说错了，改一下"，
        # 保留才能带着已确认字段继续纠正；要开新单由调用方换一个 session_id。
        # 只有真的产出了单据才更新已确认字段：
        # 中途问一句"他尾号多少"走的是快路径，不能把这一单的进度冲掉。
        if out.get("document"):
            st["known"] = {k: v for k, v in out["document"].items() if v}
        # 抛给用户的选择题要存下来，下一轮才认得出"王建国""拆两笔"是在回答它
        if out.get("options"):
            st["pending"] = {"kind": out.get("decision") or "", "options": out["options"],
                             "question": out.get("question") or ""}
        else:
            st.pop("pending", None)
        st["status"] = "done" if out["done"] else "need_info"
        self.sessions.put(sid, st)
        return out

    def stamp(self, out: dict) -> dict:
        """每个出口统一盖上"这一单走了哪几层、命中了哪几个创新点"。

        放在出口而不是编排里，是因为四条路径（单笔/多轮/任务/挂起）都要有；
        分开写四遍，早晚有一处忘了盖。
        """
        try:
            out["blueprint"] = blueprint.validate(out.get("trace") or [], out)
        except Exception:
            pass
        return out

    def chat(self, text: str, sid: str | None = None) -> dict:
        """对话入口：同一句话，先判是"办一批"、"办一笔"，还是"在回答我刚问的"。

        这三条岔路就是普通表单系统与代办的区别：表单只有一条路——填字段。
        """
        text = (text or "").strip()
        if not text:
            return {"kind": "empty", "answer": "没听清，再说一遍？", "trace": []}

        # 1) 上一轮抛了任务卡，这一句可能是在点上面的按钮
        st = self.sessions.get(sid) if sid else None
        if st and st.get("task"):
            hit = decide.resolve(text, {"options": st["task"].get("options") or []})
            if hit:
                ap = hit.get("apply") or {}
                if ap.get("run_ready"):
                    out = taskrun.execute_ready(self.runtime, st["task"].get("ready_ids") or [])
                else:
                    out = taskrun.hold(self.runtime, hit.get("label") or "")
                st.pop("task", None)
                st["status"] = "done"
                self.sessions.put(sid, st)
                out["session_id"] = sid
                out["turn"] = int(st.get("turns") or 1)
                return out

        # 2) 新委托：办一批
        routed = intent.route(text)
        if routed["primary"] == intent.TASK:
            out = taskrun.run(self.runtime, text, period=taskrun.period_of(text))
            if not sid:
                sid = self.sessions.new_id()
            st = self.sessions.get(sid) or self.sessions.new_state()
            st["turns"] = int(st.get("turns") or 0) + 1
            st["task"] = {
                "options": out.get("options") or [],
                "ready_ids": [r.get("id") for r in (out.get("plan") or {}).get("ready_items") or []],
            }
            st["status"] = "need_info"
            self.sessions.put(sid, st)
            out["session_id"] = sid
            out["turn"] = st["turns"]
            return out

        # 3) 其余照旧走单笔填单
        return self.fill(text, sid=sid)

    def _safe_fill(self, text: str, ctx: dict | None = None,                   known: dict | None = None, turn: int = 1,
                   route_text: str | None = None,
                   pending: dict | None = None) -> dict:
        try:
            return self.runtime.fill(text, ctx or self.book.payer_context, known=known,
                                     turn=turn, route_text=route_text, pending=pending)
        except ModelError as exc:
            return {"input": text, "error": str(exc), "ready": False,
                    "mode": "mock" if self.brain.mock else "model"}

    def batch(self, texts: list[str]) -> dict:
        started = time.time()
        items = [t for t in texts if (t or "").strip()][:MAX_BATCH]
        results = list(self.pool.map(self.fill, items))
        summary = {
            "total": len(results),
            "ready": sum(1 for r in results if r.get("ready")),
            "need_info": sum(1 for r in results if not r.get("ready") and not r.get("error")),
            "error": sum(1 for r in results if r.get("error")),
            "elapsed_ms": int((time.time() - started) * 1000),
        }
        return {"results": results, "summary": summary}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Dict2Slip/0.1"

        # ---------------------------------------------------- 基础
        def log_message(self, fmt, *args):  # 安静一点，别把每行请求都刷进日志
            return

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: Path):
            if not path.is_file():
                self.send_error(404, "not found")
                return
            body = path.read_bytes()
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return {}

        # ---------------------------------------------------- GET
        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                self._file(STATIC / "index.html")
                return
            if path.startswith("/static/"):
                self._file(STATIC / path[len("/static/"):])
                return
            if path == "/api/health":
                self._json({
                    "ok": True,
                    "mode": "mock" if app.brain.mock else "model",
                    "model": app.brain.model,
                    "upstream": app.brain.endpoint(),
                    "authed": bool(app.brain.api_key),
                    "no_thinking": app.brain.no_thinking,
                    "double_check": app.double_check,
                    "agent": AGENT_VERSION,
                    "tools": app.runtime.tools.names(),
                    "fields": [{"key": k, "label": cn, "required": req} for k, cn, req in FIELDS_VIEW],
                })
                return
            if path == "/api/agent/tools":
                self._json({"agent": AGENT_VERSION, "tools": app.runtime.tool_schemas()})
                return
            if path == "/api/team":
                self._json({
                    "agents": team.AGENTS,
                    "skills": app.runtime.skills.as_public(),
                    "mcp": {
                        "source": app.runtime.bridge.source,
                        "tools": [t.get("name") for t in app.runtime.bridge.tools],
                        "error": app.runtime.bridge.error,
                    },
                })
                return
            if path == "/api/architecture":
                # 架构只从 blueprint 出一份，界面画的和代码走的是同一份数据
                self._json(blueprint.public())
                return
            if path == "/api/obs":
                self._json(app.obs.snapshot())
                return
            if path == "/api/sessions":
                self._json(app.sessions.stats())
                return
            if path == "/api/accounts":
                q = (parse_qs(parsed.query).get("q") or [""])[0]
                self._json({"accounts": [app.book.as_public(a) for a in app.book.search(q)]})
                return
            self.send_error(404, "not found")

        # ---------------------------------------------------- POST
        def do_POST(self):
            path = urlparse(self.path).path
            body = self._body()
            if path == "/api/reset":
                # 演示复位：记忆退回样例历史、观测清零、会话清空。
                # 只为把 demo 从同一个已知状态开始录，不参与任何判定逻辑。
                app.sessions = SessionStore()
                kept = app.memory.reset() if app.memory else 0
                app.obs.reset()
                self._json({"ok": True, "memory_items": kept})
                return
            if path == "/api/fill":
                out = app.fill(body.get("text", ""), sid=body.get("session_id") or None)
                app.stamp(out)
                self._json(out)
                return
            if path == "/api/chat":
                out = app.chat(body.get("text", ""), sid=body.get("session_id") or None)
                app.stamp(out)
                app.obs.record(body.get("text", "") or "", out)
                self._json(chat.package(out))
                return
            if path == "/api/batch":
                texts = body.get("texts") or []
                if isinstance(texts, str):
                    texts = [t for t in texts.splitlines()]
                self._json(app.batch(texts))
                return
            self.send_error(404, "not found")

    return Handler


FIELDS_VIEW = fields.FIELDS


def main(argv=None):
    ap = argparse.ArgumentParser(description="鉴付 Dict2Slip 服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--mock", action="store_true", help="规则替身模式，无需 GPU，用于开发自测")
    ap.add_argument("--base-url", default="http://127.0.0.1:30000", help="SGLang 或 OpenAI 兼容入口")
    ap.add_argument("--model", default="qwen4-35b", help="与推理服务一致的模型名")
    ap.add_argument("--api-key", default=os.environ.get("D2S_API_KEY") or None,
                    help="云端兼容接口的 key；也可用环境变量 D2S_API_KEY，避免写进命令行历史")
    ap.add_argument("--no-thinking", action="store_true",
                    help="关闭思考型模型的推理段（云端 Qwen 走这个）")
    ap.add_argument("--accounts", default=None, help="账户表路径")
    ap.add_argument("--batch-workers", type=int, default=8)
    ap.add_argument("--double-check", action="store_true",
                    help="复核时额外做一次独立重听（多一次模型调用，延迟约翻倍）")
    ap.add_argument("--no-mcp", action="store_true",
                    help="不拉起 MCP 工具子进程，退回进程内直调（排障用）")
    args = ap.parse_args(argv)

    book = AccountBook(Path(args.accounts) if args.accounts else None)
    brain = Brain(args.base_url, args.model, mock=args.mock,
                  names=[a["name"] for a in book.accounts],
                  api_key=args.api_key, no_thinking=args.no_thinking)
    app = App(brain, book, batch_workers=args.batch_workers,
              double_check=args.double_check, use_mcp=not args.no_mcp)

    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    mode = "MOCK（规则替身，仅开发自测）" if args.mock else f"MODEL（上游 {args.base_url}）"
    print(f"鉴付 Dict2Slip 已启动  http://{args.host}:{args.port}  模式：{mode}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
