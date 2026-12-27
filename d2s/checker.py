"""复核：另一双眼睛看同一张单。

柜面转账的真实流程是"经办 + 复核"两道岗，复核这道岗不能是自己看自己。
所以这里刻意不复用填单侧的结论，只做两件事：

1. **出处核对**（必做，确定性、零成本）：单据上每个值都必须能在柜员原话里
   找到出处。找不到就是"无据"，哪怕模型说得再像也不能落单。这条抓的正是
   模型最爱犯的错——把没听到的东西补得像真的一样。
2. **独立重听**（可选，`--double-check`）：换一套更严格的提示词、要求逐字段
   引用原文，再抽一次；两边不一致就驳回。多一次模型调用，所以默认关。

为什么默认只跑出处核对：它零延迟、零依赖、不会误伤（能核才核，核不了就跳过），
而模型复核是两次同源调用，收益有限且成本明确。开关留给看重合规的场景。
"""

from __future__ import annotations

import re

from . import fields

# 原文里的数字与中文金额片段，用来给金额找出处
_AR_NUM = re.compile(r"\d+(?:\.\d+)?")
_CN_NUM = re.compile(r"[零〇一二两三四五六七八九十百千万亿点]+")


def _amount_grounded(amount: str, text: str) -> bool | None:
    """金额在原话里找得到出处吗？核不了返回 None（不参与判定）。"""
    value = fields.parse_amount(amount)
    if value is None:
        return None
    # 阿拉伯数字直接比
    for raw in _AR_NUM.findall(text):
        got = fields.parse_amount(raw)
        if got is not None and got == value:
            return True
    # 中文金额（"十五万""三万二""八千零五"）逐个解析比
    from .mock_llm import cn_to_int

    for span in _CN_NUM.findall(text):
        if len(span) < 2:
            continue
        try:
            if cn_to_int(span) == int(value):
                return True
        except Exception:  # noqa: BLE001 - 解析不了的中文片段直接跳过
            continue
    return False


def deterministic_check(document: dict, text: str, book, skip=()) -> dict:
    """出处核对 + 常识核对，全部确定性，不花一次模型调用。

    skip 用于拆单这类"金额是我们自己算出来的"场景：拆出的数字原话里当然没有，
    硬套出处核对只会制造假警报。
    """
    doc = document or {}
    text = text or ""
    skip = set(skip or ())
    findings: list[dict] = []
    checked: list[str] = []

    # 1) 金额出处
    amount = doc.get("amount") or ""
    if amount and "amount" not in skip:
        got = _amount_grounded(amount, text)
        if got is True:
            checked.append("amount")
        elif got is False:
            findings.append({
                "level": "error", "field": "amount",
                "message": f"金额 {amount} 元在原话里找不到出处，不能落单",
            })

    # 2) 尾号出处：补全后的 19 位号，末 4 位必须出现在原话里
    acct = doc.get("payee_account") or ""
    if len(acct) >= 4:
        tail = acct[-4:]
        if tail in text:
            checked.append("payee_account")
        else:
            findings.append({
                "level": "error", "field": "payee_account",
                "message": f"收款账号尾号 {tail} 在原话里找不到出处，不能落单",
            })

    # 3) 户名出处
    name = doc.get("payee_name") or ""
    if name:
        if name in text:
            checked.append("payee_name")
        else:
            findings.append({
                "level": "warn", "field": "payee_name",
                "message": f"收款人「{name}」不是原话里的原词，请核对",
            })

    # 4) 用途出处
    purpose = doc.get("purpose") or ""
    if purpose:
        if purpose in text:
            checked.append("purpose")
        else:
            findings.append({
                "level": "warn", "field": "purpose",
                "message": f"用途「{purpose}」不是原话里的原词，请核对",
            })

    # 5) 常识：自己转给自己
    if acct and acct == (doc.get("payer_account") or ""):
        findings.append({
            "level": "error", "field": "payee_account",
            "message": "收付款账号相同，疑似自己转给自己，请核对",
        })

    blocked = any(f["level"] == "error" for f in findings)
    return {
        "passed": not blocked,
        "findings": findings,
        "checked": checked,
        "blocked": blocked,
    }


# ------------------------------------------------------------------ 独立重听
RECHECK_SYSTEM = """你是银行柜面的复核员。你会看到柜员的一段口述，需要你独立抽取一次转账要素。
你和填单员是两个人，不要假设他抽得对，也不要为了跟他一致而改自己的判断。

规则：
1. 只填口述里逐字出现过的信息，没听到就填空字符串。
2. 每个非空字段都必须在 evidence 里给出原文片段（从口述里原样截取，不要改写）。
3. 账号只填口述里出现的数字原样，不要补全、不要编造。
4. 金额转成两位小数的阿拉伯数字字符串。
5. 只输出 JSON。"""

RECHECK_TEMPLATE = """柜员口述：
「{text}」

请输出 JSON，结构如下（字段名用下面这八个）：
{{"fields": {{"payer_name": "", "payer_account": "", "payee_name": "", "payee_account": "", "amount": "", "amount_cn": "", "purpose": "", "urgent": ""}}, "evidence": {{"字段名": "从口述里原样截取的片段"}}}}"""

RECHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "fields": {
            "type": "object",
            "properties": {k: {"type": "string"} for k, _, _ in fields.FIELDS},
            "required": [k for k, _, _ in fields.FIELDS],
            "additionalProperties": False,
        },
        "evidence": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "required": ["fields", "evidence"],
    "additionalProperties": False,
}


def model_recheck(brain, text: str) -> dict | None:
    """第二双眼睛：独立重听一次。

    复核失败不该让整单失败，但**也不能静默**——失败原因带回去，让人看得见
    "这次复核其实没跑成"，而不是看到一个假的"复核通过"。
    """
    if getattr(brain, "mock", False):
        return None
    try:
        got = brain.chat_json(
            system=RECHECK_SYSTEM,
            prompt=RECHECK_TEMPLATE.format(text=text),
            schema=RECHECK_SCHEMA,
            name="recheck",
        )
    except Exception as exc:  # noqa: BLE001 - 复核失败降级为"未重听"，但要留痕
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return got


def compare(document: dict, recheck: dict | None, skip=()) -> list[dict]:
    """把复核员的字段和填单员的字段逐项比，只报有意义的差异。"""
    if not recheck:
        return []
    skip = set(skip or ())
    other = (recheck.get("fields") or {})
    findings: list[dict] = []
    # 只比"贵"的字段：户名、账号、金额、用途。加急/大写交给确定性校验。
    for key, level in (("payee_account", "error"), ("amount", "error"),
                       ("payee_name", "warn"), ("purpose", "warn")):
        if key in skip:
            continue
        a = (document.get(key) or "").strip()
        b = (other.get(key) or "").strip()
        if not a or not b:
            continue
        if key == "payee_account":
            if not fields.same_account(a, b):
                findings.append({
                    "level": level, "field": key,
                    "message": f"复核员听到的账号尾号是 {b}，与填单的 {a[-4:]} 不一致",
                })
        elif key == "amount":
            va, vb = fields.parse_amount(a), fields.parse_amount(b)
            if va is not None and vb is not None and va != vb:
                findings.append({
                    "level": level, "field": key,
                    "message": f"复核员听到的金额是 {b}，与填单的 {a} 不一致",
                })
        elif a != b:
            findings.append({
                "level": level, "field": key,
                "message": f"复核员听到的{fields.LABEL.get(key, key)}是「{b}」，与填单的「{a}」不一致",
            })
    return findings


def review(document: dict, text: str, book, brain=None, double_check: bool = False,
           skip=()) -> dict:
    """一次完整复核：出处核对 → （可选）独立重听 → 汇总。"""
    base = deterministic_check(document, text, book, skip=skip)
    findings = list(base["findings"])

    recheck = model_recheck(brain, text) if (double_check and brain is not None) else None
    recheck_error = ""
    if recheck:
        if recheck.get("error"):
            recheck_error = recheck["error"]
            findings.append({
                "level": "warn", "field": "review",
                "message": f"独立重听没跑成（{recheck_error}），本次只做了出处核对",
            })
            recheck = None
        else:
            findings.extend(compare(document, recheck, skip=skip))

    blocked = any(f["level"] == "error" for f in findings)
    return {
        "passed": not blocked,
        "blocked": blocked,
        "findings": findings,
        "checked": base["checked"],
        "double_check": bool(recheck),
        "recheck_error": recheck_error,
        "recheck": (recheck or {}).get("fields") if recheck else None,
    }
