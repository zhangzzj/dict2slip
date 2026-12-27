"""意图路由与改写：先判断这句话在干什么，再决定要不要叫模型。

柜面口述不是每次都只讲"转账"这一件事：
- "给王建国打三万二，顺便查下他尾号多少" —— 一句话里两个意图；
- "算了不转了" —— 根本不该进填单管线；
- "改成八千五" —— 离开上下文就是半句话，得先补成"把金额改为八千五"。

这些判断全部用规则做，理由三条：
1. 断网 + 零依赖仍可跑，这是比赛的硬约束；
2. 每次判断都能写出理由，柜员看得懂、评审问得住；
3. 意图判断不该再花一次模型调用——省下的延迟直接体现在体感上。

模型只在规则判不出时才兜底（默认关）。因此 mock 模式与真模型模式走的是
同一条意图路径，两种模式的意图评测结果可以直接对比。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

FILL = "fill"
MODIFY = "modify"
QUERY = "query"
CANCEL = "cancel"
CONFIRM = "confirm"
UNSUPPORTED = "unsupported"
TASK = "task"

LABELS = {
    FILL: "填单",
    MODIFY: "改单",
    QUERY: "查账户",
    CANCEL: "作废本单",
    CONFIRM: "确认出单",
    UNSUPPORTED: "超出能力",
    TASK: "办一批",
}

# ------------------------------------------------------------------ 规则表
# 每条都对应柜面真实说法。宁可漏判（跟随上一段），不要误判：
# 误判会把一句填单话拆成"查账户"，直接毁掉可落单的那一单。
_RE_CANCEL = re.compile(
    r"算了|不转了|不打了|不汇了|不办了|不付了|作废|取消这?单|撤销|这单不算|重新开单|不要了|别转了")
_RE_QUERY_ASK = re.compile(
    r"查|看看|看一下|瞧一下|多少|几号|是啥|是什么|告诉我|核实|对不对|确认一下|哪张|哪家|报一下")
_RE_QUERY_OBJ = re.compile(
    r"尾号|卡号|账号|户名|哪张|哪家|开户行|哪个行|哪个账户")
_RE_UNSUPPORTED = re.compile(
    r"利率|汇率|挂失|开户|销户|理财|贷款|余额|流水|转账记录|冻结|征信|信用卡|开卡|手续费多少")
_RE_CONFIRM = re.compile(
    r"就这样|出单|确认出单|确认|可以了|没问题|定了|打印|行了|好了吧|提交吧")
_RE_MODIFY = re.compile(
    r"改成|改为|更正|记错|说错|应该是|换成|填错|重新说|重新报|不对|不是")
_RE_FILL_VERB = re.compile(r"打|转|付|汇|划|交|存|缴|给")

# "办一批"和"办一笔"是两件不同的事：前者要自己去翻台账，后者是手里已经有这一笔。
# 判据必须成对出现——只有范围词没有动作（"这个月的账"）不算委托，
# 只有动作没有范围（"都转给他"）是单笔的语气，不是批量。
# 另外带具体金额或卡号的一定不是批量委托：那种句子本身已经指明了这一笔。
_RE_TASK_SCOPE = re.compile(
    r"本月|这个月|这月|当月|到期|应付|清单|台账|这批|这些|那批|待办|未付|欠款|月结")
_RE_TASK_ACT = re.compile(
    r"结|清|办掉|办了|处理|过一遍|批量|挨个|统一|一起办|走一遍")
_RE_HAS_AMOUNT = re.compile(r"\d{3,}|[万千元块]")


def is_task(s: str) -> bool:
    """这句话是在委托"办一批"，还是在描述"办一笔"。"""
    if not s:
        return False
    return bool(_RE_TASK_SCOPE.search(s) and _RE_TASK_ACT.search(s)
                and not _RE_HAS_AMOUNT.search(s))

# 切段：标点 + 口语连接词。"然后""顺便"本身不承载字段，去掉更干净
_SPLIT = re.compile(r"[，,；;。！!？?\n]+|然后|顺便|另外|还有|再帮我|同时|再查|再看")

# 改写时用来判断"省略的是哪个字段"
_AMOUNT_HINT = re.compile(r"万|千|百|元|块|零|点|\d{5,}")
_ACCOUNT_HINT = re.compile(r"\d{4,19}")
_PURPOSE_WORDS = (
    "货款", "运费", "工资", "保证金", "备用金", "报销", "服务费",
    "往来款", "租金", "材料款", "尾款", "退款", "劳务费", "工程款", "其他",
)


@dataclass
class Intent:
    kind: str
    text: str
    rewritten: str = ""
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "label": LABELS.get(self.kind, self.kind),
            "text": self.text,
            "rewritten": self.rewritten or self.text,
            "notes": list(self.notes),
        }


# ------------------------------------------------------------------ 单段判定
def kind_of(seg: str) -> str:
    """判一段话是什么意图；判不出来返回空串，由调用方决定沿用前一段。"""
    s = (seg or "").strip()
    if not s:
        return ""
    if _RE_CANCEL.search(s):
        return CANCEL
    if is_task(s):
        return TASK
    # 查账户要"有查询词 + 有查询对象"同时成立：
    # 只写"尾号 6778"是在报账号，不是要查号，不能判成查账户。
    if _RE_QUERY_ASK.search(s) and _RE_QUERY_OBJ.search(s):
        return QUERY
    if _RE_UNSUPPORTED.search(s):
        return UNSUPPORTED
    if _RE_CONFIRM.search(s):
        return CONFIRM
    if _RE_MODIFY.search(s):
        return MODIFY
    if _RE_FILL_VERB.search(s):
        return FILL
    return ""


# ------------------------------------------------------------------ 改写
def rewrite(seg: str, kind: str, known: dict | None = None) -> tuple[str, list[str]]:
    """把一句省略过的口述补成自足指令；补不出来就原样交回，绝不瞎猜。

    只对改单段做改写：改单最容易省字段名（"改成八千五"）。猜错字段等于错款，
    所以看不出来就记一条 note，让下一轮追问，而不是硬塞一个假设。
    """
    if kind != MODIFY:
        return seg, []
    notes: list[str] = []
    s = (seg or "").strip()
    name = (known or {}).get("payee_name") or ""

    # 1) 代词指代：优先用上一轮已确认的收款人，而不是账户表里猜
    if name and re.search(r"他|她|对方|那个人", s):
        s = re.sub(r"他|她|对方|那个人", name, s)
        notes.append(f"「他」补成上一轮收款人「{name}」")

    # 2) 已经带了字段名，不用改写
    if re.search(r"金额|数额|钱数|数字|用途|附言|摘要|户名|名字|尾号|卡号|账号", s):
        return s, notes

    body = re.sub(r"^(改成|改为|更正一下|更正|换成|应该是|重新说|重新报)", "", s).strip("，,。 ")
    if not body:
        return s, notes

    # 3) 按内容推断被省略的字段名
    if _AMOUNT_HINT.search(body):
        notes.append("没说改哪个字段，按金额改写")
        return f"把金额改为{body}", notes
    if any(w in body for w in _PURPOSE_WORDS):
        notes.append("没说改哪个字段，按用途改写")
        return f"把用途改为{body}", notes
    if _ACCOUNT_HINT.search(body):
        # 4~19 位纯数字：可能是尾号也可能是金额，两个都改意味着错款，不猜
        notes.append("只报了一串数字，分不清是尾号还是金额，保留原话追问")
        return s, notes
    notes.append("看不出改的是哪个字段，保留原话追问")
    return s, notes


# ------------------------------------------------------------------ 路由
def route(text: str, known: dict | None = None) -> dict:
    """把一段口述切成若干意图，并给出主意图、填单文本、待执行的附加意图。"""
    raw = (text or "").strip()
    if not raw:
        return {
            "primary": FILL, "intents": [], "fill_text": "", "extras": [],
            "notes": [], "kinds": [], "labels": [],
        }

    segs = [s.strip() for s in _SPLIT.split(raw) if s and s.strip()]
    if not segs:
        segs = [raw]

    intents: list[Intent] = []
    prev = ""
    for seg in segs:
        k = kind_of(seg)
        if not k:
            # 碎片沿用前一段：「货款」「尾号 6778」都属于刚才那笔转账
            k = prev or FILL
        rw, notes = rewrite(seg, k, known or {})
        intents.append(Intent(kind=k, text=seg, rewritten=rw, notes=notes))
        prev = k

    kinds = [i.kind for i in intents]

    # 主意图优先级：改主意（作废）> 办一批 > 有填单内容 > 确认出单 > 纯查询 > 不支持
    if CANCEL in kinds:
        primary = CANCEL
    elif TASK in kinds:
        primary = TASK
    elif FILL in kinds or MODIFY in kinds:
        primary = FILL
    elif CONFIRM in kinds:
        primary = CONFIRM
    elif QUERY in kinds:
        primary = QUERY
    elif UNSUPPORTED in kinds:
        primary = UNSUPPORTED
    else:
        primary = FILL

    fill_intents = [i for i in intents if i.kind in (FILL, MODIFY)]
    if primary == FILL and fill_intents:
        # 全是原生填单段时保留原话，不重建：改写只该修省略句，不该动完整句子
        if all(i.kind == FILL and i.rewritten == i.text for i in fill_intents):
            fill_text = raw
        else:
            fill_text = "，".join(i.rewritten for i in fill_intents)
    else:
        fill_text = raw

    extras = [i.as_dict() for i in intents if i.kind in (QUERY, UNSUPPORTED)]
    notes = [n for i in intents for n in i.notes]

    return {
        "primary": primary,
        "primary_label": LABELS[primary],
        "intents": [i.as_dict() for i in intents],
        "kinds": kinds,
        "labels": [LABELS[k] for k in kinds],
        "fill_text": fill_text,
        "extras": extras,
        "notes": notes,
        "multi": len(set(kinds)) > 1,
    }


def query_target(seg: str) -> str:
    """从查账户那句话里取要查的号；没写号就返回空串（交给户名去匹配）。"""
    m = _ACCOUNT_HINT.search(seg or "")
    return m.group(0) if m else ""
