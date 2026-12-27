"""规则抽取的本地替身（--mock 模式专用）。

用途只有一个：在没有 GPU、模型还没起来的开发期，让整条链路（界面、接口、
后处理、追问、批量）先跑通，不至于 D1 之前所有联调都卡在等算力上。

评审走模型模式，不能拿这个冒充模型能力——作品要求写明"功能不靠写死结果"，
所以这里只在 mock 模式生效，界面上也会明确标出 MOCK 水印。
"""

from __future__ import annotations

import re

_CN_NUM = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "贰": 2, "三": 3, "叁": 3,
    "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6, "七": 7, "柒": 7,
    "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_UNIT = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000, "万": 10000}

_PURPOSES = ["货款", "工资", "房租", "租金", "还款", "备用金", "服务费", "运费", "定金", "尾款", "往来款", "报销", "保证金"]
_NAME_STOP = set("给向从把对的在是了转账打付汇")


def cn_to_int(text: str) -> int | None:
    """覆盖柜面常见口述：三万二 / 两千三 / 八百零五 / 十万零五千。

    末尾孤立的个位数按"上一个单位的十分之一"计：三万二=32000、两千三=2300。
    但被"零"隔开的个位是真个位：八千零五=8005、一万零五十=10050——不能当成 8500，
    这是会直接导致错款的那类错误。
    """
    total = 0
    section = 0
    num = 0
    last_unit = 1
    zero_seen = False
    tail_after_zero = False
    seen = False
    for ch in text:
        if ch in _CN_NUM:
            d = _CN_NUM[ch]
            seen = True
            if d == 0:
                zero_seen = True
                num = 0
            else:
                tail_after_zero = zero_seen
                zero_seen = False
                num = d
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            seen = True
            last_unit = unit
            zero_seen = False
            tail_after_zero = False
            if unit == 10000:
                if section == 0 and num == 0:
                    section = unit          # 裸"万"按 1 万
                else:
                    section = (section + num) * unit  # 十万=10 万，六百万=600 万
                total += section
                section = 0
                num = 0
            else:
                section += (num or 1) * unit
                num = 0
    if not seen:
        return None
    if num:
        section += num if tail_after_zero else num * max(last_unit // 10, 1)
    return total + section


_TAIL_FRAG = re.compile(r"(?:尾号|卡号|账号)[^0-9]{0,6}\d{4,10}(?:\s*那?张卡)?|\d{4,10}\s*那?张卡")

# 柜面改单的口头标志："金额改成八千五""不是八千零五，是八千五"
_CORRECTION = re.compile(r"改成|改为|更正|纠正|不是|记错|说错|应该是|应当是|重新说")


def _amount_candidates(text: str) -> list[tuple[int, str]]:
    """把文本里所有金额表述按出现位置列出来，供"最后一次为准"的改单场景使用。"""
    t = _TAIL_FRAG.sub("", text)
    out: list[tuple[int, str]] = []
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(万|千)?", t):
        val = float(m.group(1)) * ({"万": 10000, "千": 1000}.get(m.group(2) or "", 1))
        out.append((m.start(), f"{val:.2f}"))
    for m in re.finditer(r"[零〇一壹二两贰三叁四肆五伍六陆七柒八捌九玖十拾百佰千仟万]{2,8}", t):
        val = cn_to_int(m.group(0))
        if val:
            out.append((m.start(), f"{val:.2f}"))
    out.sort(key=lambda x: x[0])
    return out


def _amount(text: str) -> str:
    """取金额；口述里出现"改成/不是/记错了"时以最后一次表述为准。

    不这样做，多轮改单会一直被第一轮的数字钉住——mock 模式没有提示词可依赖，
    只能靠这个显式规则对齐模型侧的行为。
    """
    cands = _amount_candidates(text)
    if not cands:
        return ""
    if _CORRECTION.search(text):
        return cands[-1][1]
    return cands[0][1]


_NOT_NAME = {"尾号", "卡号", "账号", "那张", "这张", "货款", "工资", "运费",
             "报销", "备用金", "保证金", "服务费", "材料款", "这个", "那个"}


def _payee_name(text: str) -> str:
    m = re.search(r"(?:给|向|付给|转给|汇给)([\u4e00-\u9fa5]{2,4}?)(?:打|转|汇|付|的|尾号|\d|，|,|。|$)", text)
    if m:
        name = m.group(1)
        # "给尾号8842那张"里的"尾号"不是人名。这种词一旦被当成户名，
        # 后面查账会变成"户名对不上"，把一句正常口述冤枉成矛盾。
        if not (set(name) & _NAME_STOP) and name not in _NOT_NAME:
            return name
    return ""


def _purpose(text: str) -> str:
    """取用途；出现纠正词且报了不止一个用途时，以最后一次为准。

    和 _amount 同一个道理：多轮拼接后"不是货款，是运费"两个词都在，
    没有这条规则，改用途永远被第一轮钉死。
    """
    hits = sorted((text.find(p), p) for p in _PURPOSES if p in text)
    if not hits:
        return ""
    if _CORRECTION.search(text) and len(hits) > 1:
        return hits[-1][1]
    return hits[0][1]


def _tail(text: str) -> str:
    tails = re.findall(r"尾号[^0-9]{0,6}(\d{4,6})", text)
    if tails:
        return tails[-1] if _CORRECTION.search(text) else tails[0]
    m = re.search(r"(\d{4})\s*(?:那?张卡|的卡|卡)", text)
    if m:
        return m.group(1)
    return ""


def extract_rule_based(text: str, names: list[str] | None = None) -> dict:
    purpose = _purpose(text)
    # 口述里出现账户表姓名时直接用最长匹配，比正则猜边界稳得多（仅 mock 模式）
    hit = ""
    for n in names or []:
        if n and n in text and len(n) > len(hit):
            hit = n
    return {
        "payer_name": "",
        "payer_account": "",
        "payee_name": hit or _payee_name(text),
        "payee_account": _tail(text),
        "amount": _amount(text),
        "amount_cn": "",
        "purpose": purpose,
        "urgent": "是" if ("加急" in text and "不加急" not in text) else "否",
    }
