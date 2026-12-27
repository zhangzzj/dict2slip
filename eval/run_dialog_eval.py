"""多轮对话评测：一单从"说不全"到"能落单/能改单"的完整回合。

和单轮评测的区别：这里考的不是抽取准确率，而是**状态是否被正确保留**——
上一轮确认的户名、尾号、金额，会不会在补充一句之后被冲掉；改单时新值有没有覆盖旧值。
"""

from __future__ import annotations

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


def check(case: dict, got: dict) -> list[str]:
    diffs = []
    exp = case["expect"]
    doc = got.get("document") or {}
    for key, want in exp.items():
        if key == "tail":
            if not doc.get("payee_account", "").endswith(want):
                diffs.append(f"尾号 期望{want} 实际{doc.get('payee_account') or '空'}")
        elif str(doc.get(key, "")) != str(want):
            diffs.append(f"{key} 期望{want} 实际{doc.get(key) or '空'}")
    if bool(got.get("ready")) != bool(case.get("ready")):
        diffs.append(f"落单 期望{case.get('ready')} 实际{got.get('ready')}")
    return diffs


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    mock = "--mock" in args
    base_url = "http://127.0.0.1:30000"
    model = "qwen4-35b"
    api_key = os.environ.get("D2S_API_KEY") or None
    no_thinking = "--no-thinking" in args
    for i, a in enumerate(args):
        if a == "--base-url" and i + 1 < len(args):
            base_url = args[i + 1]
        if a == "--model" and i + 1 < len(args):
            model = args[i + 1]
        if a == "--api-key" and i + 1 < len(args):
            api_key = args[i + 1]
    cases = json.loads((ROOT / "eval" / "dialog_cases.json").read_text(encoding="utf-8"))
    book = AccountBook()
    brain = Brain(base_url, model, mock=mock,
                  names=[a["name"] for a in book.accounts],
                  api_key=api_key, no_thinking=no_thinking)
    app = App(brain, book, persist_memory=False)

    rows = []
    passed = 0
    for case in cases:
        sid = app.sessions.new_id()
        got = None
        turns = []
        for text in case["turns"]:
            got = app.fill(text, sid=sid)
            turns.append({"text": text, "ready": got.get("ready"),
                          "question": got.get("question", "")})
        # 最后再追加一次"改单"轮（如果用例带 correction）
        if case.get("correction"):
            got = app.fill(case["correction"], sid=sid)
            turns.append({"text": case["correction"], "ready": got.get("ready"),
                          "question": got.get("question", "")})
        diffs = check(case, got or {})
        ok = not diffs
        passed += 1 if ok else 0
        rows.append({"id": case["id"], "ok": ok, "diffs": diffs, "turns": turns,
                     "document": (got or {}).get("document", {}),
                     "turn_count": (got or {}).get("turn", 0)})

    report = {
        "mode": "mock" if mock else "model",
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cases": len(rows), "case_pass": passed,
        "case_pass_rate": round(passed / len(rows) * 100, 1),
        "rows": rows,
    }
    out = ROOT / "results" / f"dialog_{report['mode']}_{time.strftime('%m%d_%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"多轮评测  模式 {report['mode']}  用例 {len(rows)}")
    print("-" * 72)
    for r in rows:
        flag = "PASS" if r["ok"] else "FAIL"
        print(f"[{flag}] {r['id']}  轮次 {r['turn_count']}  {'；'.join(r['diffs'])}")
        for t in r["turns"]:
            mark = "→" if t["ready"] else "…"
            print(f"       {mark} {t['text']}  {t['question']}")
    print("-" * 72)
    print(f"通过 {passed}/{len(rows)} = {report['case_pass_rate']}%")
    print(f"结果已写入 {out}")
    if mock:
        print("提醒：mock 模式验证的是状态机与追问逻辑，不是模型能力。")
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
