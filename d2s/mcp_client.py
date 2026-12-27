"""MCP 客户端：拉起工具子进程，用 JSON-RPC 跟它说话。

设计上只做同步一问一答，够用且好排障：
- 读 stdout 放到后台线程塞进队列，主线程按 id 取响应，超时就报错而不是卡死；
- 子进程起不来、或者协议对不上时，桥接层会退回进程内直调，
  演示不会因为一个工具进程挂掉而整场失败（降级要说出来，不能装作还在走 MCP）。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class McpError(RuntimeError):
    pass


class MCPClient:
    def __init__(self, cmd: list[str] | None = None, timeout: float = 20.0):
        self.timeout = timeout
        self.cmd = cmd or [sys.executable, "-m", "d2s.mcp_server"]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        self.proc = subprocess.Popen(
            self.cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1, cwd=str(ROOT), env=env,
        )
        self._q: queue.Queue[str] = queue.Queue()
        self._id = 0
        self.tools: list[dict] = []
        threading.Thread(target=self._read_loop, daemon=True).start()

    # ------------------------------------------------------------ 内部
    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if line:
                self._q.put(line)

    def _send(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})
        while True:
            try:
                line = self._q.get(timeout=self.timeout)
            except queue.Empty as exc:
                raise McpError(f"MCP 调用超时：{method}") from exc
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise McpError(str(msg["error"]))
            return msg.get("result") or {}

    # ------------------------------------------------------------ 对外
    def initialize(self) -> dict:
        res = self._rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "dict2slip", "version": "1.0.0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        return res

    def list_tools(self) -> list[dict]:
        res = self._rpc("tools/list")
        self.tools = res.get("tools") or []
        return self.tools

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        content = res.get("content") or []
        text = content[0].get("text", "") if content else ""
        if res.get("isError"):
            raise McpError(text or "工具执行失败")
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {"raw": text}

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:  # noqa: BLE001 - 关进程失败不值得让演示崩掉
            pass
