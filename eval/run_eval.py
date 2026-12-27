"""字段级评测：把 20 条口述跑一遍，按字段算准确率，输出可直接进文档的表。

用法：
    python eval/run_eval.py --mock                      # 开发期链路自测（数字不可当作模型成绩）
    python eval/run_eval.py --base-url http://127.0.0.1:30000 --model qwen4-35b   # 正式评测

只看三件事：字段准不准、整单能不能一次性落单、该拦的有没有拦住。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from d2s.accounts import AccountBook  # noqa: E402
from d2s.agent import AgentRuntime  # noqa: E402
from d2s.brain import Brain, ModelError  # noqa: E402
from d2s.fields import LABEL, postprocess  # noqa: E402

FIELDS_TO_SCORE = ["payee_name", "payee_account", "amount", "purpose", "urgent"]


def check(case: dict, got: dict) -> tuple[bool, list[str]]:
    doc = got.get("document") or {}
    exp = case["expect"]
    diffs = []
    for key, want in exp.items():
        if key == "tail":
            actual = doc.get("payee_account", "")
            if not actual.endswith(want):
                diffs.append(f"尾号 期望{want} 实际{actual or '空'}")
            continue
        actual = doc.get(key, "")
        if str(actual) != str(want):
            diffs.append(f"{LABEL.get(key, key)} 期望{want} 实际{actual or '空'}")
    ready_ok = bool(got.get("ready")) == bool(case.get("ready"))
    if not ready_ok:
        diffs.append(f"落单状态 期望{case.get('ready')} 实际{got.get('ready')}")
    return (not diffs), diffs


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--base-url", default="http://127.0.0.1:30000")
    ap.add_argument("--model", default="qwen4-35b")
    ap.add_argument("--api-key", default=os.environ.get("D2S_API_KEY") or None)
    ap.add_argument("--no-thinking", action="store_true")
    ap.add_argument("--cases", default=str(ROOT / "eval" / "cases.json"))
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args(argv)

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    book = AccountBook()
    brain = Brain(args.base_url, args.model, mock=args.mock,
                  names=[a["name"] for a in book.accounts],
                  api_key=args.api_key, no_thinking=args.no_thinking)
    runtime = AgentRuntime(brain, book)

    def run(case):
        started = time.time()
        try:
            got = runtime.fill(case["text"], book.payer_context)
        except ModelError as exc:
            got = {"document": {}, "ready": False, "issues": [], "missing": [], "question": str(exc)}
        ok, diffs = check(case, got)
        return {"case": case, "got": got, "ok": ok, "diffs": diffs,
                "ms": int((time.time() - started) * 1000)}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        rows = list(ex.map(run, cases))
    elapsed = int((time.time() - t0) * 1000)

    # 字段级统计
    stat = {}
    for key in FIELDS_TO_SCORE:
        total = sum(1 for r in rows if key in r["case"]["expect"] or (key == "payee_account" and "tail" in r["case"]["expect"]))
        if total == 0:
            continue
        hit = 0
        for r in rows:
            exp = r["case"]["expect"]
            if key == "payee_account":
                if "tail" not in exp:
                    continue
                if r["got"]["document"].get("payee_account", "").endswith(exp["tail"]):
                    hit += 1
            else:
                if key not in exp:
                    continue
                if str(r["got"]["document"].get(key, "")) == str(exp[key]):
                    hit += 1
        stat[key] = {"hit": hit, "total": total, "rate": round(hit / total * 100, 1)}

    passed = sum(1 for r in rows if r["ok"])
    report = {
        "mode": "mock" if args.mock else "model",
        "model": args.model,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_ms": elapsed,
        "cases": len(rows),
        "case_pass": passed,
        "case_pass_rate": round(passed / len(rows) * 100, 1),
        "field_accuracy": stat,
        "rows": [{
            "id": r["case"]["id"], "text": r["case"]["text"], "ok": r["ok"],
            "diffs": r["diffs"], "ms": r["ms"],
            "document": r["got"]["document"],
            "question": r["got"].get("question", ""),
        } for r in rows],
    }

    out_dir = ROOT / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"eval_{report['mode']}_{time.strftime('%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # 终端输出
    print(f"模式 {report['mode']}  模型 {report['model']}  用例 {len(rows)}  耗时 {elapsed} ms")
    print("-" * 72)
    for r in rows:
        flag = "PASS" if r["ok"] else "FAIL"
        head = f"[{flag}] {r['case']['id']} {r['ms']:>5}ms"
        print(head, "  " if r["ok"] else "  " + "；".join(r["diffs"]))
    print("-" * 72)
    print(f"整单通过 {passed}/{len(rows)} = {report['case_pass_rate']}%")
    for k, v in stat.items():
        print(f"  {LABEL.get(k, k):<8} {v['hit']}/{v['total']} = {v['rate']}%")
    print(f"\n结果已写入 {out}")
    if args.mock:
        print("提醒：这是规则替身的链路自测结果，不能当作模型能力或提交给评委的成绩。")


if __name__ == "__main__":
    main()
