"""蓝图：这套 Agent 的架构，只在这里定义一次。

为什么要有这个文件：
- 编排代码只管"怎么走"，架构最容易散落在 README、PPT、口播三个地方，各说一套；
- 这里把 层 / 阶段 / 岗位 / 创新点 都定成数据，运行时拿 trace 对一遍，
  就能说出"这一单走了哪几层、哪几个创新点真的发生了"，而不是靠人回忆；
- 界面直接渲染这份数据，文档从它导出——架构图不会再和代码走偏。

一句话概括这套架构：
    一次委托进来，先在接入层变成一次会话；
    理解层把口语补成指令（确定性，不调模型）；
    判定层逐项查证，任何一项不过就升级为"要人定"；
    执行层出单与复核；
    任务层把"一批"拆成十一笔逐笔定性；
    横向的协同层（会诊）与记忆层（旧账）贯穿始终——它们不属于某一步，
    而是让"八个岗位"和"这个柜口的历史"参与每一次判定。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 五层 + 两条横线
LAYERS = [
    {
        "id": "io", "name": "接入与对话", "order": 1, "en": "I/O",
        "duty": "一个入口、一种信封：任何一句话都以同一份结果返回（正文 + 事件 + 结构化结果）。",
        "why": "普通系统每个功能一个接口，前端各拼一套；这里前端只画，不编故事。",
    },
    {
        "id": "understand", "name": "理解与改写", "order": 2, "en": "Understand",
        "duty": "判断这句话是填单/改单/作废/查询/办一批，把口语补成指令，抽出字段，核出账号尾号。",
        "why": "改写不调模型：'八千零五'被听成 8500 这类错，靠提示词叮嘱压不住，只能确定性先算。",
    },
    {
        "id": "judge", "name": "判定与决策", "order": 3, "en": "Judge",
        "duty": "查账户、查状态、校金额、查限额，任何一项不过就升级成'要人定'，并给出可选项。",
        "why": "普通系统把校验失败当报错，人得自己想办法；这里把'办不了'当结论，连替代路径一起给。",
    },
    {
        "id": "act", "name": "执行与产物", "order": 4, "en": "Act",
        "duty": "制单、复核查出处、拆单、批量出单；产物永远是'能落单/待你定/不予办理'三者之一。",
        "why": "复核只认柜员原话，不认我们自己的改写句——改写是加工，不能当证据。",
    },
    {
        "id": "task", "name": "任务编排", "order": 5, "en": "Task",
        "duty": "把'结一批'翻台账、逐笔定成六类、分组摆出、只对能办的批量出单，其余挂起。",
        "why": "批量出单时卡号不经对话框：人只确认办哪几笔，出单按台账 id 回取真号。",
    },
]

CROSS = [
    {
        "id": "collab", "name": "协同（会诊）", "en": "Deliberate",
        "duty": "八个岗位各自发言，分歧摆到明面，陪办官按规则裁定；裁不了就交人。",
        "why": "串行流水线各岗只看上一手输出，没有独立意见——那不是多智能体，是加了日志的函数。",
    },
    {
        "id": "memory", "name": "记忆（旧账）", "en": "Remember",
        "duty": "跨会话记住这个柜口付过什么：同人同额、近 30 天多笔合计、历史纠纷。",
        "why": "重复付款和拆单，单张单据上永远看不见；柜员也记不住上个月的事。",
    },
]

# ---------------------------------------------------------------- 阶段（与 trace 的 stage 一一对应）
STAGES = {
    # 理解层
    "route":         ("understand", "router",   "意图识别"),
    "rewrite":       ("understand", "rewriter", "口语改写"),
    "perceive":      ("understand", "scribe",   "听写字段"),
    "extract_tail":  ("understand", "scribe",   "核出尾号"),
    # 判定层
    "resolve_account": ("judge", "ledger", "查账户"),
    "account_state":   ("judge", "guard",  "查状态"),
    "normalize_amount": ("judge", "clerk", "校金额"),
    "amount_guard":    ("judge", "rewriter", "纠金额"),
    "limit_check":     ("judge", "guard",  "查限额"),
    "decide":          ("judge", "guard",  "要不要交人"),
    # 执行层
    "compose":      ("act", "clerk",   "制单"),
    "review":       ("act", "auditor", "复核"),
    "dispatch":     ("act", "host",    "分派"),
    "split":        ("act", "clerk",   "拆单"),
    "emit_batch":   ("act", "clerk",   "批量出单"),
    "review_batch": ("act", "auditor", "批量抽查"),
    # 任务层
    "task_route":    ("task", "router", "识别办一批"),
    "ledger_list":   ("task", "ledger", "翻台账"),
    "ledger_lookup": ("task", "ledger", "逐笔验卡"),
    "ledger_reread": ("task", "ledger", "按 id 回核"),
    "task_plan":     ("task", "host",   "分组定性"),
    # 横向
    "consult": ("collab", "host",   "会诊"),
    "memory":  ("memory", "ledger", "翻旧账"),
}

# 一单"完整走过"的证据链（用于自检：缺了哪一环就是漏了）
CORE_CHAIN = ["route", "rewrite", "perceive", "resolve_account", "compose", "review", "consult"]

# ---------------------------------------------------------------- 创新点（每条都能现场点开看）
INNOVATIONS = [
    {
        "id": "refuse",
        "name": "敢说不能办",
        "claim": "拒办是一等结论，不是异常分支：冻结/久悬/超限/户名不符，都写成'为什么不能办 + 该怎么办'。",
        "vs_system": "普通系统只会报'校验失败'，剩下的人自己想。",
        "demo": "给顾长风打五千，尾号 3334，货款",
        "stages": ["account_state", "decide"],
    },
    {
        "id": "consult",
        "name": "会诊式协同",
        "claim": "八个岗位独立发言，分歧摆到明面，由陪办官按规则裁定；裁不了就写'交人定'，不装懂。",
        "vs_system": "函数链只有一个结论，没有分歧，也没有'我裁不了'这个状态。",
        "demo": "转三万给尾号 8842 那张，货款",
        "stages": ["consult"],
    },
    {
        "id": "memory",
        "name": "跨会话记忆",
        "claim": "记住这个柜口付过什么：同人同额提示重复付款，近 30 天多笔合计提示拆单。只提示，不当裁判。",
        "vs_system": "无状态的系统永远只会看这一句话。",
        "demo": "转三万二给王建国，尾号 8842，货款",
        "stages": ["memory"],
    },
    {
        "id": "task",
        "name": "一句话结一批",
        "claim": "把'结一批'翻台账逐笔定性成六类，只对能办的批量出单，其余挂起；卡号不经对话框。",
        "vs_system": "普通系统要么逐笔手填，要么一把梭全办——两种都会出事。",
        "demo": "把本月到期的货款都结了",
        "stages": ["task_plan", "emit_batch"],
    },
    {
        "id": "rewrite",
        "name": "确定性改写",
        "claim": "口语→指令零模型调用，每条改写留痕；金额按中文规则先算唯一答案，再覆盖模型结果。",
        "vs_system": "'八千零五'这类金额，模型听错一次就是错款，系统连错在哪都说不清。",
        "demo": "给陈美玲汇八千零五，尾号 2233，备用金",
        "stages": ["rewrite", "amount_guard"],
    },
]


# ---------------------------------------------------------------- 运行时自检
def validate(trace: list, out: dict) -> dict:
    """这一单实际走了哪些层、命中了哪几个创新点。只描述事实，不打分。"""
    seen = [s.get("stage") for s in (trace or []) if s.get("stage")]
    seen_set = set(seen)

    layers_hit = []
    for ly in LAYERS:
        if any(STAGES.get(x, ("",))[0] == ly["id"] for x in seen_set):
            layers_hit.append({"id": ly["id"], "name": ly["name"], "order": ly["order"]})
    for cr in CROSS:
        if any(STAGES.get(x, ("",))[0] == cr["id"] for x in seen_set):
            layers_hit.append({"id": cr["id"], "name": cr["name"], "order": 9})

    hit = []
    decision = (out or {}).get("decision") or ""
    kind = (out or {}).get("kind") or ""
    for inv in INNOVATIONS:
        ok = False
        if inv["id"] == "refuse":
            ok = decision in ("blocked", "over_limit", "conflict", "ambiguous")
        elif inv["id"] == "consult":
            ok = "consult" in seen_set and ((out or {}).get("consult") or {}).get("spoke", 0) >= 3
        elif inv["id"] == "memory":
            ok = bool((out or {}).get("memory"))
        elif inv["id"] == "task":
            ok = kind in ("task", "task_done", "task_hold")
        elif inv["id"] == "rewrite":
            ok = "amount_guard" in seen_set or "rewrite" in seen_set
        if ok:
            hit.append(inv["id"])

    missing = [s for s in CORE_CHAIN if s not in seen_set]
    # 任务层和"办不了"的路径本来就不需要走单笔那一串，缺环不算错
    excused = kind in ("task", "task_done", "task_hold") or decision == "blocked"
    return {
        "steps": len(seen),
        "layers_hit": layers_hit,
        "innovations_hit": hit,
        "missing": [] if excused else missing,
        "ok": True if excused else not missing,
    }


def public() -> dict:
    """给界面用的完整架构（不含任何运行时数据）。"""
    return {"layers": LAYERS, "cross": CROSS, "innovations": INNOVATIONS,
            "stages": [{"stage": k, "layer": v[0], "agent": v[1], "title": v[2]}
                       for k, v in STAGES.items()]}
