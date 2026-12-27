"""本地账户表：卡号只做查表，不交给模型记忆。

这条设计来自实际教训——让模型去"记住"19 位卡号，正确率会掉得很难看，
而且幻觉出来的号一旦落单就是资金风险。所以模型只负责听出尾号，
补全、归属校验、限额判断全部在本地确定性完成。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "data" / "accounts.json"


class AccountBook:
    def __init__(self, path: Path | None = None):
        data = json.loads(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))
        self.accounts = data["accounts"]
        self.payer_context = data.get("payer_context") or {}
        self.per_transfer_limit = float(data.get("meta", {}).get("per_transfer_limit", 5_000_000))

    def resolve(self, query: str, name: str = "") -> list[dict]:
        """按完整账号或尾号匹配；尾号撞号时用口述里的户名做二次消歧。

        柜面真实场景里"尾号 8842"撞号并不罕见，这时真正能区分的是户名，
        所以双要素（尾号 + 户名）都命中才算唯一，只命中尾号就交给人来选。
        """
        q = "".join(ch for ch in str(query) if ch.isdigit())
        if not q:
            return []
        hits = [a for a in self.accounts if a["account"] == q]
        if not hits and len(q) <= 6:
            hits = [a for a in self.accounts if a["account"].endswith(q)]
        if len(hits) > 1 and name:
            hits = [a for a in hits if a["name"] == name]
        return hits

    def search(self, keyword: str, limit: int = 10) -> list[dict]:
        kw = (keyword or "").strip()
        if not kw:
            return self.accounts[:limit]
        out = []
        for a in self.accounts:
            if kw in a["name"] or kw in a["account"] or kw in a["bank"]:
                out.append(a)
        return out[:limit]

    def as_public(self, acct: dict) -> dict:
        """对外展示时卡号打码，避免演示时把整串号投到屏幕上。"""
        no = acct["account"]
        masked = no[:6] + "*" * (len(no) - 10) + no[-4:]
        return {**acct, "account_masked": masked}
