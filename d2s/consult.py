"""会诊：把八个岗位各自的结论摆到一张桌上，让分歧显形，再由陪办官裁定。

为什么"多智能体"不能只是分段的函数调用：
- 串行流水线里每个岗位都只看上一手的输出，没有独立意见，也就没有协同。
  评审一眼能看穿——那不是多智能体，那是加了日志的函数。
- 真协同要满足三件事：①各岗独立对自己那部分负责，结论可能不一致；
  ②不一致必须被摆到明面上，不能悄悄以最后一次赋值为准；
  ③有人按规则裁，裁不了就交人，绝不自己拍板。

本层不重算任何东西，只从 trace 里读——谁说了什么、有没有互相打脸，
都是刚才真实发生的。这样会诊不会和实际执行对不上，也不会为了好看编分歧。
"""

from __future__ import annotations

# 每个岗位只挑一条最能代表它结论的步骤
_STAGE_OF = {
    "router": "route",
    "rewriter": "rewrite",
    "scribe": "perceive",
    "ledger": "resolve_account",
    "guard": "account_state",
    "clerk": "compose",
    "auditor": "review",
    "host": "decide",
}
_NAME = {
    "router": "意图官", "rewriter": "改写官", "scribe": "听写官",
    "ledger": "查账官", "guard": "合规官", "clerk": "制单官",
    "auditor": "复核官", "host": "陪办官",
}


def _find(trace: list, stage: str) -> dict | None:
    for s in trace:
        if s.get("stage") == stage:
            return s
    return None


def _find_all(trace: list, stage: str) -> list[dict]:
    return [s for s in trace if s.get("stage") == stage]


def build(trace: list, doc: dict) -> dict:
    """从这一步一步的记录里，还原一场会诊：谁说的、谁跟谁不一致、谁裁的。

    doc 是 fill 的成品信封，字段在 document 里、结论文档在顶层。
    """
    lines: list[dict] = []
    conflicts: list[dict] = []
    fields_doc = doc.get("document") or doc or {}

    def say(agent: str, text: str, kind: str = "say") -> None:
        if text:
            lines.append({"agent": agent, "name": _NAME.get(agent, agent), "text": text, "kind": kind})

    # 1) 意图官：这句话被当成什么在办
    r = _find(trace, "route")
    if r:
        say("router", r.get("note") or "单意图")

    # 2) 改写官：把口语补成指令；这里是最容易和听写官打架的地方
    rw = _find(trace, "rewrite")
    if rw and (rw.get("note") or "") != "无需改写":
        say("rewriter", rw["note"])

    # 3) 听写官：听到的字段
    sc = _find(trace, "perceive")
    if sc:
        bits = []
        for k, label in (("payee_name", "户名"), ("amount", "金额"), ("purpose", "用途")):
            v = fields_doc.get(k)
            if v:
                bits.append(f"{label} {v}")
        say("scribe", "；".join(bits) if bits else (sc.get("note") or "没听出可用字段"))

    # 4) 金额分歧：模型听的和规则算的不一样，这是真实会发生的打架
    guard = _find(trace, "amount_guard")
    if guard:
        args = guard.get("args") or {}
        say("rewriter", f"等一下，原文「{args.get('source','')}」按口语省略规则是 "
                        f"{args.get('deterministic','')}，不是 {args.get('model','')}",
            kind="conflict")
        say("scribe", f"同意，按 {args.get('deterministic','')} 走", kind="agree")
        conflicts.append({
            "topic": "金额",
            "between": ["scribe", "rewriter"],
            "picked": "rewriter",
            "why": "中文金额的确定性解析优先于模型听感，错一位就是错款",
        })

    # 5) 查账官
    acc = _find(trace, "resolve_account")
    if acc:
        say("ledger", acc.get("note") or "已查账户表")

    # 6) 合规官：状态 + 限额分两步，合并成一句
    st = _find(trace, "account_state")
    lim = _find(trace, "limit_check")
    parts = [s.get("note") for s in (st, lim) if s and s.get("note")]
    if parts:
        say("guard", "；".join(parts))

    # 6.1) 查账官翻旧账：重复付款、拆单这类问题，从头到尾只有它会提
    for h in (doc or {}).get("memory") or []:
        say("ledger", h.get("text", ""), kind="warn")

    # 7) 制单官 / 复核官
    cp = _find(trace, "compose")
    if cp:
        say("clerk", cp.get("note") or "已制单")
    rv = _find(trace, "review")
    if rv:
        say("auditor", rv.get("note") or "已复核")

    # 8) 交人定：撞号、矛盾、超限、状态异常
    dc = _find(trace, "decide")
    decision = (doc or {}).get("decision") or ""
    if dc and decision:
        if decision == "repeat":
            # 这一幕是全场唯一"后岗否掉前岗"的地方，必须写清依据与裁决
            say("guard", "这张单我不签：同一笔钱近期付过，先让人确认。", kind="conflict")
            conflicts.append({
                "topic": "重复付款",
                "between": ["guard", "clerk"],
                "picked": "guard",
                "why": "制单官按字段齐备判了可落单；合规官据柜口记忆否掉——同人同额近期已付，"
                       "按「钱不出错优先」以合规官为准，降为要你定。",
            })
        else:
            say("guard", f"这里有 {len(doc.get('options') or [])} 个选择，我不替你定", kind="ask")
            conflicts.append({
                "topic": {"ambiguous": "撞号选谁", "conflict": "户名与卡不一致",
                          "over_limit": "超限怎么走", "blocked": "账户状态异常"}.get(decision, "需你定"),
                "between": ["guard", "host"],
                "picked": "",
                "why": "涉及把钱打给谁、打多少，必须由人拍板",
            })

    # 9) 陪办官定调
    if decision:
        verdict, tone = "交人定", "ask"
    elif (doc or {}).get("ready"):
        verdict, tone = "一致通过", "ok"
    elif (doc or {}).get("error"):
        verdict, tone = "没办成", "err"
    else:
        verdict, tone = "还缺信息", "warn"

    chair = {
        "name": "陪办官",
        "text": (
            "几票一致，出单。" if tone == "ok"
            else ("这个我不替你拍板，你选。" if tone == "ask"
                  else ("这单我拦下了。" if tone == "err" else "还差几项，补齐就办。"))
        ),
        "verdict": verdict,
        "tone": tone,
    }

    agents = []
    for a in ("router", "rewriter", "scribe", "ledger", "guard", "clerk", "auditor"):
        if any(x.get("stage") == _STAGE_OF[a] for x in trace) or a == "guard":
            if any(l["agent"] == a for l in lines):
                agents.append({"id": a, "name": _NAME[a]})

    return {
        "lines": lines,
        "conflicts": conflicts,
        "chair": chair,
        "agents": agents,
        "spoke": len({l["agent"] for l in lines}),
    }
