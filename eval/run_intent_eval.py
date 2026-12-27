"""意图与多轮编排评测：逐轮核对"这一句被理解成什么、这一单走到哪一步"。

和 run_eval.py 的分工：
- run_eval.py 只验"字段抽得对不对"（单轮 60 条）；
- 这里验"这一句话被理解成哪件事、该不该调模型、上下文还在不在"。

所以断言的是意图标签、是否追问、是否出单、附加意图有没有被执行，
而不是字段级 diff。两种模式（mock / 真模型）都能跑，路径完全一致。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from d2s.accounts import AccountBook  # noqa: E402
from d2s.brain import Brain  # noqa: E402
from d2s.server import App  # noqa: E402

CASES = ROOT / "eval" / "intent_cases.json"
OUT = ROOT / "results"


def check(result: dict, expect: dict, turn: int) -> list[str]:
    """核对一轮的期望；返回差异描述，空表示通过。"""
    bad: list[str] = []
    doc = result.get("document") or {}
    it = result.get("intent") or {}

    def add(msg: str) -> None:
        bad.append(f"第{turn}轮 {msg}")

    if "primary" in expect and it.get("primary_label") != expect["primary"]:
        add(f"主意图 期望{expect['primary']} 实际{it.get('primary_label')}")
    if "multi" in expect and bool(it.get("multi")) != expect["multi"]:
        add(f"多意图 期望{expect['multi']} 实际{it.get('multi')}")
    if "ready" in expect and bool(result.get("ready")) != expect["ready"]:
        add(f"可落单 期望{expect['ready']} 实际{result.get('ready')}")
    if "done" in expect and bool(result.get("done")) != expect["done"]:
        add(f"已结束 期望{expect['done']} 实际{result.get('done')}")
    if "cancelled" in expect and bool(result.get("cancelled")) != expect["cancelled"]:
        add(f"作废 期望{expect['cancelled']} 实际{result.get('cancelled')}")
    if "amount" in expect and doc.get("amount") != expect["amount"]:
        add(f"金额 期望{expect['amount']} 实际{doc.get('amount')}")
    if "purpose" in expect and doc.get("purpose") != expect["purpose"]:
        add(f"用途 期望{expect['purpose']} 实际{doc.get('purpose')}")
    if "urgent" in expect and doc.get("urgent") != expect["urgent"]:
        add(f"加急 期望{expect['urgent']} 实际{doc.get('urgent')}")
    if "tail" in expect:
        actual = (doc.get("payee_account") or "")[-4:]
        if actual != expect["tail"]:
            add(f"尾号 期望{expect['tail']} 实际{actual or '空'}")
    if "answer_has" in expect and expect["answer_has"] not in (result.get("answer") or ""):
        add(f"回答里缺「{expect['answer_has']}」，实际：{result.get('answer')}")
    if "question_has" in expect and expect["question_has"] not in (result.get("question") or ""):
        add(f"追问里缺「{expect['question_has']}」，实际：{result.get('question')}")
    if "issue_has" in expect:
        blob = "；".join(i.get("message", "") for i in (result.get("issues") or []))
        if expect["issue_has"] not in blob:
            add(f"告警里缺「{expect['issue_has']}」，实际：{blob[:80]}")
    if "extras" in expect:
        actual = [e.get("kind") for e in (result.get("extras") or [])]
        if actual != expect["extras"]:
            add(f"附加意图 期望{expect['extras']} 实际{actual}")
    return bad


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="意图与多轮编排评测")
    ap.add_argument("--mock", action="store_true", help="用规则替身跑（无需模型）")
    ap.add_argument("--base-url", default=os.environ.get("D2S_BASE_URL", "http://127.0.0.1:30000"))
    ap.add_argument("--model", default="qwen4-35b-a3b")
    ap.add_argument("--api-key", default=os.environ.get("D2S_API_KEY") or None)
    ap.add_argument("--no-thinking", action="store_true")
    ap.add_argument("--double-check", action="store_true", help="复核做独立重听（多一次模型调用）")
    ap.add_argument("--cases", default=str(CASES))
    args = ap.parse_args(argv)

    book = AccountBook()
    brain = Brain(args.base_url, args.model, mock=args.mock,
                  names=[a["name"] for a in book.accounts],
                  api_key=args.api_key, no_thinking=args.no_thinking)
    app = App(brain, book, double_check=args.double_check, persist_memory=False)

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    rows = []
    t_all = time.time()
    print(f"模式：{'MOCK（规则替身）' if args.mock else 'MODEL ' + args.model}  用例 {len(cases)} 条")
    print("-" * 72)

    for case in cases:
        sid = app.sessions.new_id()
        diffs: list[str] = []
        rounds = []
        for i, (text, expect) in enumerate(zip(case["turns"], case["expect"]), start=1):
            started = time.time()
            r = app.fill(text, sid=sid)
            ms = int((time.time() - started) * 1000)
            bad = check(r, expect, i)
            diffs += bad
            it = r.get("intent") or {}
            rounds.append({
                "turn": i,
                "text": text,
                "primary": it.get("primary_label"),
                "kinds": it.get("labels"),
                "ready": r.get("ready"),
                "done": r.get("done"),
                "answered": r.get("answered"),
                "ms": ms,
                "diffs": bad,
            })
            flag = "PASS" if not bad else "FAIL"
            label = it.get("primary_label") or "-"
            extra = ""
            if r.get("cancelled"):
                extra = " 作废"
            elif r.get("done"):
                extra = " 已出单"
            elif r.get("answered"):
                extra = " 已回答"
            elif r.get("question"):
                extra = " 追问"
            print(f"[{flag}] {case['id']}#{i} {ms:>5}ms {label}{extra}")
            for b in bad:
                print(f"        {b}")
        rows.append({"id": case["id"], "note": case.get("note", ""),
                     "ok": not diffs, "diffs": diffs, "rounds": rounds})

    total = len(rows)
    passed = sum(1 for r in rows if r["ok"])
    turns = sum(len(r["rounds"]) for r in rows)
    turn_ok = sum(1 for r in rows for x in r["rounds"] if not x["diffs"])
    elapsed = int((time.time() - t_all) * 1000)

    print("-" * 72)
    print(f"整单通过 {passed}/{total} = {passed / total * 100:.1f}%")
    print(f"逐轮通过 {turn_ok}/{turns} = {turn_ok / turns * 100:.1f}%")
    print(f"总耗时 {elapsed}ms")

    OUT.mkdir(exist_ok=True)
    stamp = time.strftime("%m%d_%H%M%S")
    tag = "mock" if args.mock else "model"
    path = OUT / f"intent_{tag}_{stamp}.json"
    path.write_text(json.dumps({
        "mode": tag,
        "model": "" if args.mock else args.model,
        "double_check": args.double_check,
        "total": total,
        "passed": passed,
        "turn_total": turns,
        "turn_passed": turn_ok,
        "elapsed_ms": elapsed,
        "rows": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果已写入 {path}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
