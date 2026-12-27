"""任务层：一句话撤下一批，逐笔过判断，把能办的和要人拿主意的分开放。

为什么单笔填得再准也还是"表单"：
- 表单的输入是人整理好的。真实柜面不是——柜员说"这个月的货款都结了吧"，
  桌上一叠台账没人先分类。会不会自己去找这批、会不会逐笔验、验出问题
  是照办还是停下，这三件事才区分"系统"和"代办的人"。
- 台账一定是脏的：已付过的、卡号抄错的、户名和卡对不上的、对方账户冻结的。
  这些不是异常，是日常。所以本层不做"批量通过"，只做"批量甄别"：
  干净的归一堆一次办完，脏的逐条给理由、给下一步。

本层不写回业务系统，只读台账、只出凭证，避免演示时误改数据。
"""

from __future__ import annotations

import time
from decimal import Decimal

from . import fields, team

# 台账每一笔最终落在六种处置之一。顺序即优先级：打错人 > 转不出去 > 超限 > 能办
NOT_FOUND = "not_found"      # 台账上的卡号在账户表里查不到（多半抄错）
MISMATCH = "mismatch"        # 卡是真的，但不是台账写的那个人
BLOCKED = "blocked"          # 对方账户冻结/久悬，转过去会被退回
OVER_LIMIT = "over_limit"    # 超单笔限额
PAID = "paid"                # 台账记着已付，再办就是重复付款
READY = "ready"              # 干净，可直接办

GROUPS = [
    (READY, "我直接办", "这些字段齐、状态正常、没超限，一次出完"),
    (BLOCKED, "办不了 · 账户状态异常", "转过去会被收款行退回，得对方先处理"),
    (OVER_LIMIT, "超单笔限额 · 等你定", "可以拆成两笔走大额审批，也可以改额"),
    (MISMATCH, "户名与卡对不上 · 等你定", "照办就是打给错的人，必须你定"),
    (NOT_FOUND, "查无此卡 · 等你定", "台账上的卡号在账户表里找不到，核对后再报"),
    (PAID, "已付过 · 已跳过", "台账有付款记录，再办就是重复付款"),
]
_LABEL = {k: t for k, t, _ in GROUPS}


def _mask(no: str) -> str:
    s = str(no or "")
    if len(s) < 9:
        return s
    return s[:4] + " **** " + s[-4:]


def _money(v) -> str:
    try:
        return f"{Decimal(str(v or '0')):,.2f}"
    except Exception:  # noqa: BLE001
        return str(v or "")


def _step(trace: list, stage: str, tool: str, args: dict, result, ms: int,
          note: str = "", agent: str = "", via: str = "") -> None:
    trace.append({"step": len(trace) + 1, "stage": stage, "tool": tool, "args": args,
                  "result": result, "note": note, "ms": ms, "agent": agent, "via": via})


def _call(rt, tool_name: str, **kwargs) -> tuple[dict, str]:
    """走工具桥；返回 (结果, 通道)。通道写进 trace，降级不能假装还走 MCP。"""
    out = rt.bridge.call(tool_name, **kwargs)
    return out, rt.bridge.source


def classify(rt, item: dict, trace: list) -> dict:
    """给台账里的一笔定性。这就是普通系统不做的那一步。"""
    acc = str(item.get("payee_account") or "")
    name = str(item.get("payee_name") or "")
    amount = str(item.get("amount") or "0")
    t0 = time.time()

    hit, via = _call(rt, "lookup_account", query=acc)
    _step(trace, "ledger_lookup", "lookup_account",
          {"query": _mask(acc), "name": name},
          {"count": hit.get("count"), "unique": (hit.get("unique") or {}).get("name")},
          int((time.time() - t0) * 1000), agent="ledger", via=via,
          note=f"{item.get('id')} 查卡：命中 {hit.get('count', 0)} 条")

    row = {
        "id": item.get("id"), "due": item.get("due"),
        "payee_name": name, "account_masked": _mask(acc),
        "amount": _money(amount), "amount_raw": amount,
        "purpose": item.get("purpose") or "", "status": item.get("status") or "open",
        "bank": "", "verdict": "", "verdict_label": "", "reason": "",
        "options": [],
    }

    # 0) 台账已记付款：这一条最容易被"照单全付"的系统踩中，所以排在最前
    if row["status"] == "paid":
        row["verdict"] = PAID
        row["reason"] = (f"台账记 {item.get('paid_at') or '已'} 已付"
                         + (f"，凭证 {item['voucher_no']}" if item.get("voucher_no") else "")
                         + "。再办一次就是重复付款。")
        return row

    # 1) 卡查不到
    if not hit.get("count"):
        row["verdict"] = NOT_FOUND
        row["reason"] = f"卡号 {_mask(acc)} 在账户表里查不到，八成是抄错了。核对后重报。"
        row["options"] = [{"label": f"{item.get('id')} 先跳过", "apply": {}}]
        return row

    uniq = hit.get("unique") or {}
    if not uniq:
        names = "、".join(c.get("name", "") for c in (hit.get("candidates") or [])[:3])
        row["verdict"] = MISMATCH
        row["reason"] = f"这个卡号对应多个户主（{names}），台账没写清，不能猜。"
        return row

    row["bank"] = uniq.get("bank") or ""
    tail = acc[-4:]

    # 2) 户名与卡对不上：照办就是打给错的人
    if uniq.get("name") and uniq["name"] != name:
        row["verdict"] = MISMATCH
        row["reason"] = (f"台账写「{name}」，但尾号 {tail} 这张{row['bank']}卡是「{uniq['name']}」的。"
                         f"是台账抄错了，还是要改收款人？")
        row["options"] = [
            {"label": f"改转给{uniq['name']}", "apply": {"payee_name": uniq["name"]}},
            {"label": f"{item.get('id')} 先挂起", "apply": {}},
        ]
        return row

    # 3) 账户状态
    t1 = time.time()
    st, via2 = _call(rt, "account_status", query=acc)
    _step(trace, "account_state", "account_status", {"query": _mask(acc)},
          {"status": st.get("status"), "blocking": st.get("blocking")},
          int((time.time() - t1) * 1000), agent="guard", via=via2,
          note=f"{item.get('id')} 状态：{st.get('status') or '未知'}")
    if st.get("blocking"):
        label = fields.STATUS_LABEL.get(st.get("status"), st.get("status"))
        row["verdict"] = BLOCKED
        row["reason"] = (f"{name}这张卡（{row['bank']} 尾号 {tail}）{label}，"
                         f"现在转过去会被收款行退回。让对方先去开户行处理。")
        row["options"] = [{"label": f"{item.get('id')} 先跳过", "apply": {}}]
        return row

    # 4) 限额
    t2 = time.time()
    lim, via3 = _call(rt, "check_limit", amount=amount)
    _step(trace, "limit_check", "check_limit", {"amount": _money(amount)},
          {"within_limit": lim.get("within_limit"), "split": lim.get("split")},
          int((time.time() - t2) * 1000), agent="guard", via=via3,
          note=f"{item.get('id')} 限额：{'未超' if lim.get('within_limit') else '超限'}")
    if not lim.get("within_limit"):
        split = lim.get("split") or []
        row["verdict"] = OVER_LIMIT
        row["reason"] = (f"{_money(amount)} 超过单笔限额 {_money(lim.get('limit'))}，"
                         + ("可拆成 " + " + ".join(_money(x) for x in split) + " 两笔。" if split else "只能改额。"))
        row["options"] = ([{"label": f"{item.get('id')} 拆两笔", "apply": {"split": split}}]
                          if split else [])
        return row

    row["verdict"] = READY
    row["reason"] = f"户名、卡号、状态都过，{_money(amount)} 可一次办完。"
    return row


def run(rt, text: str, period: str = "") -> dict:
    """一次委托的完整编排：翻台账 → 逐笔验 → 分组 → 交人定。"""
    started = time.time()
    trace: list[dict] = []

    _step(trace, "task_route", "intent_route", {"text": text[:60]},
          {"kind": "task"}, 0, agent="router",
          note="识别为「办一批」而不是「办一笔」")

    t0 = time.time()
    led, via = _call(rt, "list_payables", period=period or "", status="")
    _step(trace, "ledger_list", "list_payables", {"period": period or "全部", "status": "全部"},
          {"count": led.get("count"), "total": led.get("total")},
          int((time.time() - t0) * 1000), agent="ledger", via=via,
          note=f"台账 {led.get('count', 0)} 笔，合计 {_money(led.get('total'))}")

    items = led.get("items") or []
    rows = [classify(rt, it, trace) for it in items]

    sections, counts = [], {}
    for key, label, hint in GROUPS:
        part = [r for r in rows if r["verdict"] == key]
        counts[key] = len(part)
        if part:
            sections.append({"key": key, "label": label, "hint": hint,
                             "amount": _money(sum(Decimal(r["amount_raw"] or "0") for r in part)),
                             "items": part})

    ready_rows = [r for r in rows if r["verdict"] == READY]
    amount_ready = sum(Decimal(r["amount_raw"] or "0") for r in ready_rows)
    amount_all = Decimal(str(led.get("total") or "0"))

    _step(trace, "task_plan", "group_verdicts",
          {"rows": len(rows)}, {"counts": counts},
          int((time.time() - started) * 1000), agent="host",
          note="分组：" + "、".join(f"{_LABEL[k]} {v}" for k, v in counts.items() if v))

    period_label = led.get("period") or "全部"
    title = f"{period_label} 应付 {len(rows)} 笔"
    plan = {
        "task_title": title,
        "period": period_label,
        "total": len(rows),
        "amount_all": _money(amount_all),
        "amount_ready": _money(amount_ready),
        "counts": counts,
        "sections": sections,
        "ready_items": ready_rows,
    }

    options = []
    if ready_rows:
        options.append({
            "label": f"先办这 {len(ready_rows)} 笔（¥{_money(amount_ready)}）",
            "apply": {"run_ready": True},
        })
    dirty = [r for r in rows if r["verdict"] not in (READY, PAID)]
    if dirty:
        options.append({
            "label": f"先把这 {len(dirty)} 笔挂起，我去核",
            "apply": {"hold_dirty": True},
        })
    if len(options) == 1:
        options.append({"label": "全部暂停，我再看看", "apply": {"hold_all": True}})

    return {
        "kind": "task",
        "task_title": title,
        "plan": plan,
        "options": options,
        "answer": _reply(plan),
        "trace": trace,
        "mode": "mock" if getattr(rt.brain, "mock", True) else "model",
        "agent": "dict2slip-task/0.1",
        "latency_ms": int((time.time() - started) * 1000),
        "team": team.AGENTS,
        "skills_used": [s.as_public() for s in rt.skills.match(text, kind="")],
        "rewrite": {"before": text, "after": text, "applied": [], "uncertain": []},
        "mcp": {"source": rt.bridge.source, "tools": [t.get("name") for t in rt.bridge.tools],
                "error": rt.bridge.error},
    }


def _reply(plan: dict) -> str:
    c = plan["counts"]
    bits = [f"{plan['task_title']}，合计 ¥{plan['amount_all']}。我逐笔过了一遍："]
    if c.get(READY):
        bits.append(f"{c[READY]} 笔能直接办（¥{plan['amount_ready']}）")
    blocked = c.get(BLOCKED, 0) + c.get(OVER_LIMIT, 0) + c.get(MISMATCH, 0) + c.get(NOT_FOUND, 0)
    if blocked:
        bits.append(f"{blocked} 笔要你拿主意")
    if c.get(PAID):
        bits.append(f"{c[PAID]} 笔台账记着已付、我没碰")
    text = "，".join(bits) + "。"
    if blocked:
        text += "为什么不能办、该怎么办，都写在下面每一条里了。"
    return text


def period_of(text: str) -> str:
    """从委托里读出账期：说"本月"就只看当月，没提就是全部。"""
    import re
    import time as _t
    if re.search(r"本月|这个月|这月|当月", text or ""):
        return _t.strftime("%Y-%m")
    return ""


def hold(rt, label: str = "") -> dict:
    """人选择先挂起：台账一个字没动，把话说清楚，别让人以为办过了。"""
    return {
        "kind": "task_hold",
        "done_count": 0,
        "amount_total": "0.00",
        "documents": [],
        "answer": (f"{('按「' + label + '」') if label else ''}这批我一笔都没动，台账原样在。"
                   f"你核完回来说一声，我接着办——挂起不是办完，我不会替你算它办过了。"),
        "trace": [],
        "agent": "dict2slip-task/0.1",
        "latency_ms": 0,
        "team": team.AGENTS,
        "skills_used": [],
        "rewrite": {"before": "", "after": "", "applied": [], "uncertain": []},
        "mcp": {"source": rt.bridge.source, "tools": [t.get("name") for t in rt.bridge.tools],
                "error": rt.bridge.error},
    }


def execute_ready(rt, ids: list[str]) -> dict:
    """人点头之后：把干净的那批一次出完，并逐张报号。

    只认 id，不回读前端传来的卡号——完整账号只留在台账里，
    别让它在对话框里来回传一趟。
    """
    started = time.time()
    trace: list[dict] = []

    led, via = _call(rt, "list_payables", period="", status="")
    by_id = {str(x.get("id")): x for x in (led.get("items") or [])}
    picked = [by_id[i] for i in ids if i in by_id]
    _step(trace, "ledger_reread", "list_payables", {"ids": len(ids)},
          {"matched": len(picked)}, 0, agent="ledger", via=via,
          note=f"按 id 回台账核对 {len(picked)} 笔，卡号不经对话框")

    docs = []
    total = Decimal("0")
    for it in picked:
        t0 = time.time()
        doc = {
            "payee_name": it.get("payee_name"),
            "payee_account": it.get("payee_account"),
            "amount": it.get("amount"),
            "purpose": it.get("purpose"),
            "urgent": "否",
        }
        built, via2 = _call(rt, "emit_voucher", doc=doc)
        _step(trace, "emit_batch", "emit_voucher",
              {"payee": it.get("payee_name"), "amount": _money(it.get("amount"))},
              {"ready": built.get("ready"), "issues": len(built.get("issues") or [])},
              int((time.time() - t0) * 1000), agent="clerk", via=via2,
              note=f"{it.get('id')} 出单：{it.get('payee_name')} ¥{_money(it.get('amount'))}")
        docs.append({"id": it.get("id"), "document": built.get("document") or {},
                     "ready": built.get("ready")})
        total += Decimal(str(it.get("amount") or "0"))

    all_ok = all(d.get("ready") for d in docs)
    _step(trace, "review_batch", "spot_check", {"n": len(docs)}, {"passed": all_ok},
          int((time.time() - started) * 1000), agent="auditor",
          note=f"复核 {len(docs)} 张，" + ("全部通过" if all_ok else "有单据未通过"))

    return {
        "kind": "task_done",
        "done_count": len(docs),
        "amount_total": _money(total),
        "documents": docs,
        "answer": (f"办完了：{len(docs)} 笔，合计 ¥{_money(total)}，单据号在上面对应着。"
                   f"其余几笔仍挂起——你核完再叫我，我不自己动。"),
        "trace": trace,
        "agent": "dict2slip-task/0.1",
        "latency_ms": int((time.time() - started) * 1000),
        "team": team.AGENTS,
        "skills_used": [],
        "rewrite": {"before": "", "after": "", "applied": [], "uncertain": []},
        "mcp": {"source": rt.bridge.source, "tools": [t.get("name") for t in rt.bridge.tools],
                "error": rt.bridge.error},
    }
