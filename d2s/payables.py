"""应付台账：让 Agent 自己知道"该结哪一批"，而不是等人逐笔念。

为什么这块必须存在：
- 只会"听一句、填一张单"的东西，本质还是表单。真正代办一件事，第一步是
  "有哪些事要办"——这一步在柜面叫翻台账，普通系统要人先把清单贴进去。
- 台账里必然有不干净的数据：已付过的、卡号抄错的、户名和卡对不上的。
  这些不是异常，是日常。Agent 的价值就体现在它逐笔过一遍，把干净的和
  不干净的分开，而不是把 11 笔一股脑推给人。

台账是只读的：本作品不写回业务系统，避免演示时误改数据。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "payables.json"


def load(path: str | Path | None = None) -> dict:
    p = Path(path) if path else DEFAULT_PATH
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _money(items: list[dict]) -> str:
    total = Decimal("0")
    for x in items:
        try:
            total += Decimal(str(x.get("amount") or "0"))
        except Exception:  # noqa: BLE001 - 台账里金额写坏时不能整批崩
            continue
    return f"{total:.2f}"


def query(book: dict, period: str = "", status: str = "") -> dict:
    """按账期/状态筛出台账，并给出笔数与合计。"""
    items = list(book.get("items") or [])
    if period:
        items = [x for x in items if str(x.get("due") or "").startswith(period)]
    if status:
        items = [x for x in items if str(x.get("status") or "") == status]
    return {
        "count": len(items),
        "total": _money(items),
        "period": period or (book.get("meta") or {}).get("period", ""),
        "items": items,
    }
