"""单据字段定义、约束解码用 JSON Schema、金额处理与后处理管线。

这份文件是"字段口径"的唯一来源：模型提示词、约束解码 schema、界面展示、
评测脚本都从这里取，避免三处各写一份导致对不齐。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

# (字段名, 中文名, 是否必填)
FIELDS = [
    ("payer_name", "付款人户名", True),
    ("payer_account", "付款人账号", True),
    ("payee_name", "收款人户名", True),
    ("payee_account", "收款人账号", True),
    ("amount", "金额（元）", True),
    ("amount_cn", "金额大写", False),
    ("purpose", "用途／附言", True),
    ("urgent", "加急", False),
]
LABEL = {k: cn for k, cn, _ in FIELDS}
REQUIRED = [k for k, _, req in FIELDS if req]

# 收款账户状态：非正常状态一律不出单。这不是"填错了"，是"办不了"。
STATUS_LABEL = {
    "frozen": "已冻结",
    "dormant": "久悬未动",
    "closed": "已销户",
    "normal": "正常",
}

# 全字段强制为 string，缺失用空串表示。
# 约束解码里 nullable/union 类型在部分后端支持不稳，用空串最不容易翻车。
JSON_SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "string"} for k, _, _ in FIELDS},
    "required": [k for k, _, _ in FIELDS],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """你是银行柜面转账单据的填单助手。把柜员或客户的口述内容，抽取成一张转账单据的字段。

抽取规则：
1. 只抽取口述里明确出现的信息，没听到的一律填空字符串，不要猜测、不要编造。
2. 账号字段只填口述里出现的数字原样（通常是尾号 4 位，如 "8842"），严禁自行补全成完整账号，严禁编造账号。
3. 金额转成阿拉伯数字字符串，保留两位小数，例如 "32000.00"；口述"三万二"也要转成 "32000.00"。
4. amount_cn 只填口述里明确说出的中文大写金额，没说就填空字符串。
5. purpose 用口述里的原意，去掉"嗯""那个"这类口语词，不要扩写。
6. urgent 只填 "是" 或 "否"，没说就填空字符串。
7. 如果给了"上一轮已确认的字段"，本轮口述没有提到的字段保持原值，不要清空、不要改写。
8. 口述里出现"改成""不是…是…""记错了""更正"这类明确纠正时，以纠正后的信息为准，覆盖原值。
9. 不要输出任何解释、注释或多余文字，只输出 JSON。"""

USER_TEMPLATE = """付款方（当前业务客户）：
户名：{payer_name}
账号：{payer_account}
开户行：{payer_bank}

{known_block}柜员口述：
「{text}」

请输出这张单据的 JSON。"""


def known_block(doc: dict | None) -> str:
    """把上一轮已确认的字段写成提示块，多轮追问时喂回模型。

    没有这一段，模型每一轮都是"第一次见"，会把柜员补充的信息当全新口述，
    容易把已经确认的户名、尾号覆盖成空。

    刻意不喂 amount_cn：大写是从金额派生出来的，金额一改它就必须重算，
    把旧大写喂回去只会让模型抄一个错值，再被后处理纠正成一条吓人的告警。
    """
    if not doc:
        return ""
    lines = [f"{cn}：{doc[k]}" for k, cn, _ in FIELDS if doc.get(k) and k != "amount_cn"]
    if not lines:
        return ""
    return "上一轮已确认的字段（口述没有明确纠正就不要改，也不要清空）：\n" + "\n".join(lines) + "\n\n"


# ---------------------------------------------------------------- 金额处理

_CN_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_CN_BIG = ["", "万", "亿", "万亿"]
_CN_UNIT = ["仟", "佰", "拾", ""]


def _four_cn(n: int) -> str:
    """0-9999 的中文大写。"""
    s = ""
    pending_zero = False
    for i, unit in enumerate(_CN_UNIT):
        d = (n // (10 ** (3 - i))) % 10
        if d == 0:
            if s:
                pending_zero = True
        else:
            if pending_zero:
                s += "零"
                pending_zero = False
            s += _CN_DIGITS[d] + unit
    return s


def _int_cn(n: int) -> str:
    if n == 0:
        return "零"
    groups = []
    while n > 0:
        groups.append(n % 10000)
        n //= 10000
    out = ""
    for idx in range(len(groups) - 1, -1, -1):
        g = groups[idx]
        if g == 0:
            if out and not out.endswith("零"):
                out += "零"
            continue
        seg = _four_cn(g)
        # 非最高位组、且该组千位为 0 时，需要补一个"零"，例如 100200 -> 壹拾万零贰佰
        if out and g < 1000 and not out.endswith("零"):
            out += "零"
        out += seg + _CN_BIG[idx]
    return out.rstrip("零") or "零"


def to_cn_amount(value: Decimal) -> str:
    """数字金额转银行大写，如 32000 -> 叁万贰仟元整。"""
    if value < 0:
        return ""
    cents = int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    yuan, rest = divmod(cents, 100)
    jiao, fen = divmod(rest, 10)
    if cents == 0:
        return "零元整"
    head = _int_cn(yuan) + "元"
    if jiao == 0 and fen == 0:
        return head + "整"
    body = ""
    if jiao:
        body += _CN_DIGITS[jiao] + "角"
    elif yuan:
        body += "零"
    if fen:
        body += _CN_DIGITS[fen] + "分"
    return head + body


def parse_amount(raw: str) -> Decimal | None:
    """把模型输出或口述里的金额解析成 Decimal，失败返回 None。

    模型正常会直接给 "32000.00"；这里保留"万/元"单位兜底，
    避免模型偶尔输出 "3.2万" 时整条链路失败。
    """
    if not raw:
        return None
    s = str(raw).strip().replace(",", "").replace("，", "")
    s = s.replace("人民币", "").replace("RMB", "").replace("￥", "").replace("¥", "")
    s = s.replace("元整", "").replace("元", "")
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(万|千)?", s)
    if not m:
        return None
    try:
        val = Decimal(m.group(1))
    except InvalidOperation:
        return None
    if m.group(2) == "万":
        val *= 10000
    elif m.group(2) == "千":
        val *= 1000
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_str(value: Decimal | None) -> str:
    return "" if value is None else f"{value:.2f}"


# ---------------------------------------------------------------- 尾号抽取
# 卡号/尾号是这个作品里最贵的字段：错一位就是错款。所以不交给模型"听"，
# 用确定性正则从原文抽，模型只负责语义字段（户名、金额、用途、加急）。
_TAIL_AFTER_WORD = re.compile(r"(?:尾号|卡号|账号)[^0-9]{0,8}(\d{4,19})")
_TAIL_BEFORE_CARD = re.compile(r"(\d{4,19})\s*那?张卡")

# 柜面改单的口头标志。多轮拼接后原文里会有两个尾号，
# 认了纠正词才敢用后一个，否则改卡永远改不动。
_CORRECTION = re.compile(r"改成|改为|更正|纠正|不是|记错|说错|应该是|应当是|重新说")


def extract_tail(text: str) -> str:
    """从口述原文里抽收款账号/尾号；抽不到返回空串。

    只认两种明确说法："尾号/卡号/账号 后面跟数字"和"数字 + 那张卡"。
    不去猜孤立的四位数字，因为那可能是金额或者日期，猜错就是错款。
    出现纠正词（改成/记错/不是…）时以最后一次说法为准。
    """
    t = str(text or "")
    cands: list[tuple[int, str]] = [
        (m.start(), m.group(1)) for m in _TAIL_AFTER_WORD.finditer(t)
    ]
    cands += [(m.start(), m.group(1)) for m in _TAIL_BEFORE_CARD.finditer(t)]
    if not cands:
        return ""
    cands.sort()
    if _CORRECTION.search(t):
        return cands[-1][1]
    return cands[0][1]


def same_account(a: str, b: str) -> bool:
    """判断两个账号/尾号是否指向同一张卡：相等，或一个包含在另一个的尾部。"""
    a, b = str(a or ""), str(b or "")
    if not a or not b:
        return False
    return a == b or a.endswith(b) or b.endswith(a)


# ---------------------------------------------------------------- 后处理管线


def postprocess(doc: dict, account_book) -> dict:
    """把模型输出变成可交付的单据：补全账号、算大写、查错、给追问。

    account_book 需提供 resolve(query) 与 per_transfer_limit。
    """
    doc = {k: (doc.get(k) or "").strip() for k, _, _ in FIELDS}
    issues: list[dict] = []
    missing: list[str] = []
    question = ""
    blocked_reason = ""

    # 1) 金额
    raw_amount = doc.get("amount", "")
    value = parse_amount(raw_amount)
    if raw_amount and value is None:
        issues.append({"level": "error", "field": "amount", "message": f"金额「{raw_amount}」无法识别，请确认"})
    elif value is not None:
        if value <= 0:
            issues.append({"level": "error", "field": "amount", "message": "金额必须大于 0"})
        elif value > account_book.per_transfer_limit:
            issues.append({
                "level": "error", "field": "amount",
                "message": f"金额 {value:,.2f} 元超过单笔限额 {account_book.per_transfer_limit:,.0f} 元，需走大额审批",
            })
        doc["amount"] = money_str(value)
        expected_cn = to_cn_amount(value)
        if not doc.get("amount_cn"):
            doc["amount_cn"] = expected_cn
        elif doc["amount_cn"].replace(" ", "") != expected_cn:
            issues.append({
                "level": "warn", "field": "amount_cn",
                "message": f"大写与小写不一致，已按小写 {doc['amount']} 元改回「{expected_cn}」",
            })
            doc["amount_cn"] = expected_cn

    # 2) 收款账号：只信听见的数字，靠本地账户表补全
    raw_payee = doc.get("payee_account", "")
    if raw_payee:
        hits = account_book.resolve(raw_payee, doc.get("payee_name", ""))
        if len(hits) == 1:
            acct = hits[0]
            doc["payee_account"] = acct["account"]
            # 账户状态先于一切：冻结/久悬的卡，户名对不对都不重要，
            # 钱转过去会被收款行退回，客户的钱卡在中间。这是"不能办"，不是"填错了"。
            st = acct.get("status", "normal")
            if st != "normal":
                issues.append({
                    "level": "error", "field": "payee_account",
                    "message": f"{acct['name']}（{acct['bank']} 尾号 {acct['account'][-4:]}）账户状态为"
                               f"{STATUS_LABEL.get(st, st)}，不能入账",
                })
                blocked_reason = (f"{acct['name']}这张卡（{acct['bank']} 尾号 {acct['account'][-4:]}）"
                                  f"状态是{STATUS_LABEL.get(st, st)}，现在转过去会被收款行退回。"
                                  f"可以换{acct['name']}名下另一张卡，或让对方先到开户行处理。")
            if doc.get("payee_name") and doc["payee_name"] != acct["name"]:
                # 卡是真的、人也在，但卡不归这个人：这一单不能落号，
                # 否则就是照着口述户名把钱打给另一个人。
                doc["payee_account"] = ""
                issues.append({
                    "level": "error", "field": "payee_name",
                    "message": f"户名「{doc['payee_name']}」与账号归属「{acct['name']}」不一致",
                })
            elif not doc.get("payee_name"):
                doc["payee_name"] = acct["name"]
                issues.append({
                    "level": "warn", "field": "payee_name",
                    "message": f"口述未报户名，已按账号归属补为「{acct['name']}」",
                })
        elif len(hits) > 1:
            doc["payee_account"] = ""  # 有歧义就不落号，交给人选
            cands = "、".join(f"{h['bank']} {h['name']}（{h['account'][-4:]}）" for h in hits)
            question = f"尾号 {raw_payee} 对应 {len(hits)} 个账户：{cands}，请确认是哪一笔。"
            missing.append("payee_account")
        else:
            # 带户名查不到，先分清两种情况：卡根本不存在，还是卡存在但户主是别人。
            # 后者是最容易出事的一类——照着口述户名落单就是打给错的人，
            # 所以保留"这张卡是谁的"这个事实，交给决策层去问，而不是笼统报查不到。
            others = account_book.resolve(raw_payee) if doc.get("payee_name") else []
            doc["payee_account"] = ""
            if others:
                issues.append({
                    "level": "error", "field": "payee_name",
                    "message": f"尾号 {raw_payee} 属于「{others[0]['name']}」"
                               f"（{others[0]['bank']}），与口述户名「{doc['payee_name']}」不一致",
                })
            else:
                issues.append({
                    "level": "error", "field": "payee_account",
                    "message": f"账户表里没有尾号 {raw_payee} 的账户，请核对或改用完整账号",
                })
            missing.append("payee_account")

    # 3) 付款人：口述一般不报，用当前业务客户兜底
    #    两个字段各自独立兜底：模型有时只填了账号漏了户名（或反之），
    #    绑在一起判断会让另一个字段白白缺失，最后多问一句废话。
    ctx = account_book.payer_context
    if ctx:
        need_payer = not doc.get("payer_account") or not doc.get("payer_name")
        if not doc.get("payer_account"):
            doc["payer_account"] = ctx["account"]
        if not doc.get("payer_name"):
            doc["payer_name"] = ctx["name"]
        if need_payer:
            issues.append({"level": "warn", "field": "payer_account",
                           "message": "付款方取当前业务客户，请柜员核对"})

    # 4) 必填缺失
    for key in REQUIRED:
        if not doc.get(key) and key not in missing:
            missing.append(key)

    # 账户状态异常优先级最高：这时候再问"还缺什么字段"是答非所问，
    # 客户要的是"这笔为什么办不了、还能怎么办"。
    if blocked_reason:
        question = blocked_reason
    elif not question and missing:
        first = missing[0]
        question = f"还缺「{LABEL[first]}」，请补充。"

    # 5) 加急字段归一
    if doc.get("urgent") in ("是", "true", "True", "1", "加急"):
        doc["urgent"] = "是"
    elif doc.get("urgent") in ("否", "false", "False", "0", "不加急", ""):
        doc["urgent"] = "否"

    ok = not any(i["level"] == "error" for i in issues) and not missing
    return {
        "document": doc,
        "issues": issues,
        "missing": missing,
        "question": question,
        "ready": ok,
    }
