"""决策层：把"这单需要人拿主意"的地方，做成一句话 + 可选项。

普通系统碰到说不清的事只有两条路：报错，或者猜一个。柜面转账两条都不能走——
报错把人推回表单，猜错就是错款。所以这里做第三件事：把歧义、矛盾、超限
翻译成"你选哪个"，人选完这一单接着往下走，不用重新报一遍。

三类决策全部本地可算，不额外花一次模型调用：
1. 歧义：尾号撞号，到底转给哪个户主；
2. 矛盾：尾号归属的户主和口述的户名对不上（口述报了错人，或报错了卡）；
3. 超限：单笔超过限额，怎么拆。

这也是本作品与"表单填充器"的分界线：表单只能告诉你填错了，
这里要告诉你怎么改、并且能直接接着办。
"""

from __future__ import annotations

import re

AMBIGUOUS = "ambiguous"
CONFLICT = "conflict"
OVER_LIMIT = "over_limit"
BLOCKED = "blocked"

_LETTERS = "ABCD"


def _money(v: float) -> str:
    return f"{v:,.2f}"


def _opt(idx: int, label: str, apply: dict, keywords: list[str]) -> dict:
    return {"id": _LETTERS[idx] if idx < len(_LETTERS) else str(idx + 1),
            "label": label, "apply": apply, "keywords": keywords}


def check(doc: dict, book, hits: list) -> dict:
    """出单前检查有没有要人拿主意的事。

    hits 是本次查询命中的账户列表：多于一个说明撞号，恰好一个可能对不上户名。
    返回空字典表示这一单没什么要问的，直接往后走。
    """
    name = (doc.get("payee_name") or "").strip()
    amount = (doc.get("amount") or "").strip()

    # 0) 不能办：账户状态异常。这一类排在所有判断之前——
    #    户名对不对、金额多少都不重要了，钱转过去会被退回。
    #    普通系统到这里只会报一句错，把人推回表单；这里要给一条能走的路。
    if len(hits) == 1 and hits[0].get("status", "normal") != "normal":
        owner = hits[0]
        from .fields import STATUS_LABEL

        label = STATUS_LABEL.get(owner.get("status"), owner.get("status"))
        return {
            "kind": BLOCKED,
            "blocking": True,
            "question": (f"{owner['name']}这张卡（{owner['bank']} 尾号 {owner['account'][-4:]}）"
                         f"状态是{label}，现在转过去会被收款行退回。要么换一张卡，"
                         f"要么让对方先去开户行处理。"),
            "options": [
                _opt(0, "我另报一张卡", {"clear_account": True, "payee_name": name or owner["name"]},
                     ["换张卡", "另报", "换一张", "换卡", "重报", "报张卡", "报卡号"]),
            ],
            "hits": [{"name": owner["name"], "bank": owner["bank"],
                      "tail": owner["account"][-4:]}],
        }

    # 1) 矛盾：卡是真的，但户主不是口述那个人。这是最危险的一类——
    #    照原样落单就是打给错的人，所以必须当场问清楚，而不是只报"不一致"。
    if len(hits) == 1:
        owner = hits[0]
        if name and name != owner["name"]:
            return {
                "kind": CONFLICT,
                "question": (f"尾号 {owner['account'][-4:]} 这张卡是「{owner['name']}」"
                             f"（{owner['bank']}）的，不是「{name}」。是要转给{owner['name']}，"
                             f"还是{name}另有卡号？"),
                "options": [
                    _opt(0, f"转给{owner['name']}",
                         {"payee_name": owner["name"], "payee_account": owner["account"]},
                         [owner["name"], "转给他", "改户名"]),
                    _opt(1, f"仍转给{name}，我另报卡号",
                         {"payee_name": name, "clear_account": True},
                         [name, "换张卡", "另报卡号", "重报尾号"]),
                ],
                "hits": [{"name": owner["name"], "bank": owner["bank"],
                          "tail": owner["account"][-4:]}],
            }

    # 2) 歧义：同一尾号对应多个户主。列出来让人挑，比让人回表单重输完整账号有用得多。
    if len(hits) > 1:
        opts = [
            _opt(i, f"{h['name']}（{h['bank']} 尾号{h['account'][-4:]}）",
                 {"payee_name": h["name"]}, [h["name"], h["account"][-4:]])
            for i, h in enumerate(hits[:4])
        ]
        cand = "、".join(f"{h['name']}（{h['bank']}）" for h in hits[:4])
        return {
            "kind": AMBIGUOUS,
            "question": f"尾号 {doc.get('_tail') or ''} 对应 {len(hits)} 个户主：{cand}。要转给哪一位？",
            "options": opts,
            "hits": [{"name": h["name"], "bank": h["bank"], "tail": h["account"][-4:]}
                     for h in hits[:4]],
        }

    # 3) 超限：给拆单方案，而不是甩一句"需大额审批"让人自己算。
    value = None
    from .fields import parse_amount

    value = parse_amount(amount) if amount else None
    if value is not None and value > book.per_transfer_limit:
        limit = book.per_transfer_limit
        rest = float(value) - limit
        return {
            "kind": OVER_LIMIT,
            "question": (f"金额 {_money(float(value))} 元超过单笔限额 {_money(limit)} 元。"
                         f"可以拆成 {_money(limit)} + {_money(rest)} 两笔走大额审批，或者改小金额。"),
            "options": [
                _opt(0, f"拆两笔：{_money(limit)} + {_money(rest)}",
                     {"split": [limit, rest]}, ["拆", "分两笔", "两笔", "拆分"]),
                _opt(1, "我改金额", {}, ["改金额", "改小", "不拆"]),
            ],
            "hits": [],
        }

    return {}


# ------------------------------------------------------------------ 接受选择
_ORDINAL = re.compile(r"第?\s*([1-4一二三四])\s*(个|位|笔|条)?")
_YES = re.compile(r"^(对|是|是的|对的对的|就要他|就他|就这个|那就这个|按这个|好)[。.!！]?$")


def _ordinal_index(text: str) -> int:
    m = _ORDINAL.search(text or "")
    if not m:
        return -1
    ch = m.group(1)
    if ch.isdigit():
        return int(ch) - 1
    return "一二三四".index(ch)


def resolve(text: str, pending: dict | None) -> dict | None:
    """把人对上一条提问的回答，映射回具体选项；匹配不上返回 None。

    宁可返回 None 让流程当"新信息"继续，也不要猜一个选项——
    猜错选项等于替客户决定了钱打给谁。
    """
    if not pending:
        return None
    options = pending.get("options") or []
    if not options:
        return None
    t = (text or "").strip()
    if not t:
        return None

    # 1) 选项名原样命中：人点了按钮，发回来的就是这句 label，先认它
    for opt in options:
        label = (opt.get("label") or "").strip()
        if label and (t == label or label in t):
            return opt
    # 2) 关键词命中（"转给吴涛""王建国""拆两笔"）
    for opt in options:
        for kw in opt.get("keywords") or []:
            if kw and kw in t:
                return opt
    # 3) 单选一句"对""就他"，只在确实只有一个选项时才认
    if len(options) == 1 and _YES.match(t):
        return options[0]
    # 4) 序号或选项字母
    m = re.match(r"^([A-Da-d])[\.、)）]?$", t)
    if m:
        idx = _LETTERS.index(m.group(1).upper())
        return options[idx] if idx < len(options) else None
    idx = _ordinal_index(t)
    if 0 <= idx < len(options) and len(t) <= 8:
        return options[idx]
    return None
