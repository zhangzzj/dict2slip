"""对话层：把一次编排的结果，翻成柜员能顺着读的一串话。

为什么不让前端自己拼文案：
- 同一份 trace，网页要按"谁做了什么"讲，评测要按"哪一步错了"查。
  两处各写一份，早晚对不上。这里做唯一出口，网页、日志、demo 字幕都读它。

事件序列是本作品"多智能体"最直观的证据：每一步都写着是哪个岗位干的、
工具从哪条路走的。前端只负责把它画出来，不负责编故事。
"""

from __future__ import annotations

from . import team

_TITLES = {
    "rewrite": "改写",
    "route": "听懂",
    "perceive": "听写",
    "extract_tail": "核号",
    "resolve_account": "查账",
    "account_state": "查状态",
    "normalize_amount": "核金额",
    "amount_guard": "纠金额",
    "limit_check": "查限额",
    "compose": "制单",
    "review": "复核",
    "decide": "要你定",
    "dispatch": "分派",
    "split": "拆单",
    # 任务层
    "task_route": "撤单",
    "ledger_list": "翻台账",
    "ledger_lookup": "验卡",
    "ledger_reread": "回核",
    "task_plan": "分组",
    "emit_batch": "批量出单",
    "review_batch": "抽查",
}


def build_events(r: dict) -> list[dict]:
    names = {a["id"]: a["name"] for a in team.AGENTS}
    out = []
    for s in r.get("trace") or []:
        aid = s.get("agent") or ""
        out.append({
            "step": s.get("step"),
            "agent": aid,
            "agent_name": names.get(aid, "调度台"),
            "title": _TITLES.get(s.get("stage"), s.get("stage") or ""),
            "text": s.get("note") or "",
            "ms": s.get("ms") or 0,
            "via": s.get("via") or "",
        })
    return out


def reply_text(r: dict) -> str:
    """这一轮该对柜员说的那句主话。

    优先级：出错 > 快路径结论 > 要人拿主意 > 出单 > 还缺信息。
    "要人拿主意"必须排在"还缺字段"前面，否则会出现单据缺字段、
    同时又有个更紧急的选择题，柜员只看见"请补充"。
    """
    if r.get("error"):
        return f"这单没办成：{r['error']}"

    answer = (r.get("answer") or "").strip()
    if answer:
        return answer

    decision = (r.get("decision") or "").strip()
    question = (r.get("question") or "").strip()
    if decision and question:
        return question

    doc = r.get("document") or {}
    if doc and r.get("ready"):
        name = doc.get("payee_name") or ""
        amount = doc.get("amount") or ""
        purpose = doc.get("purpose") or ""
        tail = f"，{purpose}" if purpose else ""
        return f"出单了：{name} ￥{amount}{tail}。复核已过，可以落单。"

    if question:
        return question
    return "还没听全这笔转账，请把收款人和金额再说一遍。"


def package(r: dict) -> dict:
    return {"reply": reply_text(r), "events": build_events(r), "result": r}
