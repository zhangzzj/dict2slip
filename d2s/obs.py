"""可观测：把每一次委托都记一笔，让"系统在跑"这件事能被看见。

为什么 demo 里必须有这一层：
- 只讲一次成功，评委会当成 ppt；给他看"已经办了 37 单、其中 9 单被我拦下、
  5 次记忆命中、平均 18ms"，他才会当成系统。
- 指标全部来自真实请求的 trace 与结果，不采集、不估算、不补零；
  没跑过就是 0，界面上也写 0。

只放内存：一次进程生命周期内的记账，重启归零。持久化留给真正的监控系统，
这里不假装自己是 Prometheus。
"""

from __future__ import annotations

import threading
import time
from collections import Counter, deque


class Observability:
    def __init__(self, keep: int = 12) -> None:
        self._lock = threading.Lock()
        self.total = 0
        self.decisions: Counter = Counter()
        self.latencies: list[int] = []
        self.steps: list[int] = []
        self.via: Counter = Counter()
        self.spoken: Counter = Counter()
        self.innovations: Counter = Counter()
        self.memory_kinds: Counter = Counter()
        self.challenges = 0
        self.mcp_calls = 0
        self.started = time.time()
        self.recent: deque = deque(maxlen=keep)

    # ---------------------------------------------------------- 记账
    def reset(self) -> None:
        """观测清零（演示复位用）：数字归零，运行时长也重新计。"""
        with self._lock:
            self.total = 0
            self.decisions = Counter()
            self.latencies = []
            self.steps = []
            self.via = Counter()
            self.spoken = Counter()
            self.innovations = Counter()
            self.memory_kinds = Counter()
            self.challenges = 0
            self.mcp_calls = 0
            self.started = time.time()
            self.recent.clear()

    def record(self, text: str, out: dict) -> None:
        trace = out.get("trace") or []
        bp = out.get("blueprint") or {}
        board = out.get("consult") or {}
        kind = out.get("kind") or ""

        if out.get("error"):
            verdict = "error"
        elif kind in ("task", "task_done", "task_hold"):
            verdict = kind
        elif out.get("decision"):
            verdict = out["decision"]
        elif out.get("ready"):
            verdict = "ready"
        elif out.get("missing"):
            verdict = "need_more"
        else:
            verdict = "other"

        ms = int(out.get("latency_ms") or 0)
        with self._lock:
            self.total += 1
            self.decisions[verdict] += 1
            self.latencies.append(ms)
            if len(self.latencies) > 500:
                del self.latencies[:200]
            self.steps.append(len(trace))
            for s in trace:
                v = s.get("via") or ""
                if v:
                    self.via[v] += 1
                    if v == "mcp":
                        self.mcp_calls += 1
            for line in board.get("lines") or []:
                self.spoken[line.get("name") or line.get("agent") or ""] += 1
            self.challenges += len(board.get("conflicts") or [])
            for inv in bp.get("innovations_hit") or []:
                self.innovations[inv] += 1
            for h in out.get("memory") or []:
                self.memory_kinds[h.get("kind") or "?"] += 1
            self.recent.appendleft({
                "at": time.strftime("%H:%M:%S"),
                "text": (text or "")[:34],
                "verdict": verdict,
                "ms": ms,
                "steps": len(trace),
                "hits": list(bp.get("innovations_hit") or []),
            })

    # ---------------------------------------------------------- 读数
    def snapshot(self) -> dict:
        with self._lock:
            lat = sorted(self.latencies)
            n = len(lat)
            p95 = lat[min(n - 1, int(n * 0.95))] if n else 0
            avg = round(sum(lat) / n, 1) if n else 0
            steps_avg = round(sum(self.steps) / len(self.steps), 1) if self.steps else 0
            return {
                "uptime_s": int(time.time() - self.started),
                "total": self.total,
                "decisions": dict(self.decisions),
                "latency": {"avg": avg, "p95": p95, "max": lat[-1] if lat else 0},
                "steps_avg": steps_avg,
                "via": dict(self.via),
                "mcp_calls": self.mcp_calls,
                "spoken": dict(self.spoken),
                "innovations": dict(self.innovations),
                "memory": dict(self.memory_kinds),
                "challenges": self.challenges,
                "recent": list(self.recent),
            }
