"""会话状态：把"一单"从单轮抽字段，变成一个能来回追问的对话。

为什么需要它：柜面口述一次说不全是常态（漏金额、漏尾号、撞号要选），
只会出一次单的接口本质上还是个表单，不是 Agent。这里保存的只有
"这一单已经确认了什么、用户又说了一段什么"，不保存任何模型内部状态，
所以进程重启最多让进行中的单子回到第一轮，不会出现错乱。

存储刻意放在内存 + TTL：演示与比赛都跑单实例，不引入数据库依赖。
"""

from __future__ import annotations

import secrets
import threading
import time


class SessionStore:
    def __init__(self, ttl: float = 1800.0, max_sessions: int = 500):
        self.ttl = ttl
        self.max_sessions = max_sessions
        self._data: dict[str, dict] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 基础
    def new_id(self) -> str:
        return "s_" + secrets.token_hex(6)

    def _purge(self) -> None:
        now = time.time()
        dead = [k for k, v in self._data.items() if now - v["updated"] > self.ttl]
        for k in dead:
            self._data.pop(k, None)
        # 兜底：超量时按最旧淘汰，避免长时间压测把内存撑爆
        if len(self._data) > self.max_sessions:
            for k, _ in sorted(self._data.items(), key=lambda kv: kv[1]["updated"])[:len(self._data) - self.max_sessions]:
                self._data.pop(k, None)

    def get(self, sid: str) -> dict | None:
        with self._lock:
            self._purge()
            st = self._data.get(sid)
            return dict(st) if st else None

    def put(self, sid: str, state: dict) -> None:
        with self._lock:
            state = dict(state)
            state["updated"] = time.time()
            self._data[sid] = state
            self._purge()

    def drop(self, sid: str) -> None:
        with self._lock:
            self._data.pop(sid, None)

    # ------------------------------------------------------------ 一单的状态
    @staticmethod
    def new_state() -> dict:
        return {"texts": [], "known": {}, "turns": 0, "updated": time.time()}

    def append(self, sid: str, text: str) -> dict:
        """把本轮口述追加进这一单，返回合并后的状态。"""
        st = self.get(sid) or self.new_state()
        st["texts"].append((text or "").strip())
        st["turns"] = int(st.get("turns", 0)) + 1
        return st

    @staticmethod
    def merged_text(st: dict) -> str:
        """多轮口述按顺序拼接：让抽取看到完整上下文，而不是只剩最后一句。"""
        return "\n".join(t for t in st.get("texts", []) if t)

    def stats(self) -> dict:
        with self._lock:
            self._purge()
            return {"sessions": len(self._data), "ttl_sec": int(self.ttl)}
