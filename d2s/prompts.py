"""提示词改写：把柜员那句口语，改写成模型和工具都吃得准的指令。

为什么单独一层，而不是把这活丢给模型：
- 模型最怕的不是听不懂专业词，是听不懂"半句话"。"改成八千五"离开上一句
  不知道改哪个字段；"他尾号多少"不知道"他"是谁。这类活让模型自己在长上下文
  里猜，猜错的代价是错款。
- 改写必须确定性、可解释。每一条都要能说出"按哪条规则改的"，柜员能看见
  "系统把我的话理解成了什么"，评审问起来能当场演示。

三条原则：
1. 只改确定能改的，拿不准就保留原话并记进 uncertain，交给追问；
2. 不编账号：账号错一位就是资金事故，宁可多问一句；
3. 改写结果与原文一起进 trace，人是最终裁判。

口语金额是这里最实在的一块。"八千零五"被听成 8500 这类错，靠提示词反复
叮嘱是压不住的，只能靠确定性解析给出唯一答案，再让模型去抄。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

# ------------------------------------------------------------------ 词法
_FILLER = re.compile(r"(?:嗯+|呃+|额+|就是说|然后呢|啊对)")
_PRONOUN = re.compile(r"他|她|对方|那个人")

_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
          "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_UNIT = {"十": 10, "百": 100, "千": 1000}
_BIG = {"万": 10000, "亿": 100000000}

_CN_RUN = r"[零〇一二三四五六七八九十百千万亿两]+"
_RE_CN_WITH_YUAN = re.compile(r"(" + _CN_RUN + r")\s*(?:元|块)\s*(" + _CN_RUN + r")?")
_RE_CN_PLAIN = re.compile(_CN_RUN)
_RE_ARABIC = re.compile(r"\d+(?:\.\d+)?")

# 中文数字后面跟这些字，说的是"几张卡 / 跑一趟"，不是钱。
# 少了这张表，"我另报一张卡"会被解成 1.00 元，然后拿它去改金额——
# 这正是能让人赔钱的错，不能靠提示词兜。
_NON_MONEY_AFTER = set("张笔份个次条家位年月日天时点遍套台件只名人间层号期轮步批")
# 没有金额单位时，句子里出现这些词才认它是钱（"打三万""还八千"）
_MONEY_VERB = re.compile(r"[转打付汇划借还收发赔退]|金额|钱|款")


def _cn_int(s: str) -> int | None:
    """中文数字转整数，支持口语省略尾数（"三万二"=32000）。

    "八千零五"和"三万二"的差别只在有没有那个"零"字：有"零"说明后面的
    数字是独立的一位（5），没有"零"说明它省掉了单位（2 个千）。这一条
    分不清，就会把 8005 读成 8500。
    """
    total = 0
    section = 0
    num = 0
    last_unit = 0
    seen = False
    for ch in s:
        if ch in _DIGIT:
            num = _DIGIT[ch]
            seen = True
        elif ch in _UNIT:
            if num == 0:
                num = 1
            section += num * _UNIT[ch]
            last_unit = _UNIT[ch]
            num = 0
            seen = True
        elif ch in _BIG:
            section += num
            total += (section or 1) * _BIG[ch]
            section = 0
            num = 0
            last_unit = _BIG[ch]
            seen = True
        else:
            return None
    if not seen:
        return None
    if num and len(s) >= 2 and s[-2] != "零" and last_unit and num < 10:
        nxt = last_unit // 10
        if nxt >= 1:
            section += num * nxt
            num = 0
    return total + section + num


def parse_cn_amount(text: str) -> Decimal | None:
    """从一句口语里解出金额；没有中文金额表达就返回 None。

    只在原文确实用中文说了金额时才认——纯阿拉伯数字交给 fields.parse_amount，
    那条路模型本来就不容易错，没必要在这里抢。
    """
    t = str(text or "")
    if not t:
        return None

    m = _RE_CN_WITH_YUAN.search(t)
    if m:
        yuan = _cn_int(m.group(1))
        if yuan is None:
            return None
        value = Decimal(yuan)
        tail = m.group(2) or ""
        if tail:
            # "两块五"=2.5，"三块二毛"=3.2：元后面的单个数是角
            jiao = _cn_int(tail)
            if jiao is not None and 0 <= jiao <= 9:
                value += Decimal(jiao) / Decimal(10)
        return value

    m = _RE_CN_PLAIN.search(t)
    if not m:
        return None
    span = m.group(0)
    start, end = m.span()
    tail = t[end] if end < len(t) else ""
    # "一张卡""两笔""三位"——量词跟在后头，这不是金额
    if tail in _NON_MONEY_AFTER:
        return None
    # 单个"十"多半是"十分钟""十点"这类时间词，不当金额
    if span in ("十",) and not re.search(r"[元块万]", t):
        return None
    # 没有"元/块/万/亿"兜底时，句子里既没有转账动词也不是纯金额，就别认
    if not re.search(r"[元块万亿]", t) and not _MONEY_VERB.search(t):
        rest = (t[:start] + t[end:]).strip(" ，。！？,.!?、")
        if len(rest) > 2:
            return None
    n = _cn_int(span)
    return Decimal(n) if n is not None else None


def has_cn_amount(text: str) -> bool:
    """原文是否用中文说了金额。用来决定要不要拿确定性结果去校准模型。"""
    return parse_cn_amount(text) is not None and bool(_RE_CN_PLAIN.search(text))


# ------------------------------------------------------------------ 改写
def rewrite(text: str, known: dict | None = None, kind: str = "") -> dict:
    """把一句话改成自足指令，并逐条记录改了什么。

    kind 是规则判出来的意图（填单/改单/…）。改写要看意图，因为
    "改成八千五"和"打八千五"该补的东西不一样。
    """
    raw = str(text or "").strip()
    out = {
        "raw": raw,
        "rewritten": raw,
        "applied": [],
        "uncertain": [],
        "amount": None,      # (value, cn) 确定性金额，供上层校准
        "amount_text": "",
    }
    if not raw:
        return out

    s = raw

    # 1) 语气词：只在句首或标点后剥，避免把"那个人"里的词剥掉
    stripped = _FILLER.sub("", s)
    if stripped != s:
        out["applied"].append({"rule": "去语气词", "from": s, "to": stripped,
                               "why": "口头填充词不承载信息"})
        s = stripped

    # 2) 代词消解：用上一轮已确认的收款人，不去账户表里猜
    name = ((known or {}).get("payee_name") or "").strip()
    if name and _PRONOUN.search(s):
        before = s
        s = _PRONOUN.sub(name, s)
        out["applied"].append({"rule": "代词消解", "from": before, "to": s,
                               "why": f"「他/她/对方」指上一轮收款人「{name}」"})
    elif _PRONOUN.search(s) and not name:
        out["uncertain"].append("这句里的「他/她/对方」没有可指代的人，按原话追问")

    # 3) 金额：确定性解析，结果单独给出，供上层与模型结果比对
    value = parse_cn_amount(raw)
    if value is not None:
        from . import fields as _f

        cn = _f.to_cn_amount(value)
        out["amount"] = {"value": _f.money_str(value), "cn": cn}
        out["amount_text"] = _RE_CN_PLAIN.search(raw).group(0) if _RE_CN_PLAIN.search(raw) else ""
        out["applied"].append({"rule": "金额规范化",
                               "from": out["amount_text"] or raw,
                               "to": f"{_f.money_str(value)}（{cn}）",
                               "why": "中文金额按口语省略规则解析，避免模型听成近似数"})

    # 4) 省略补全：离开上下文就是半句话的，按意图补字段名
    if kind == "modify":
        if re.search(r"金额|数额|钱数|用途|附言|摘要|户名|名字|尾号|卡号|账号", s):
            pass
        elif out["amount"]:
            s2 = f"把金额改为{out['amount']['value']}"
            out["applied"].append({"rule": "省略补全", "from": s, "to": s2,
                                   "why": "没说改哪个字段，内容只有金额，按金额改写"})
            s = s2
        else:
            out["uncertain"].append("看不出要改哪个字段，保留原话追问")
    elif kind == "fill" and out["amount"] and not re.search(r"打|转|付|汇|划|给", s):
        # 只报了金额、没有动词：多半是接上一轮
        s2 = f"转账金额{out['amount']['value']}，其余沿用上一轮"
        out["applied"].append({"rule": "省略补全", "from": s, "to": s2,
                               "why": "只有金额、没有动作，按补充上一笔处理"})
        s = s2

    out["rewritten"] = s
    return out


def _arith(raw: str) -> Decimal | None:
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
