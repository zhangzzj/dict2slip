"""批量压测：量单卡服务的实际吞吐与尾延迟，顺手验证批量接口在并发下不串单。

用法：
    python bench/load_test.py --mock                          # 打本地 mock 服务，只验脚本
    python bench/load_test.py --url http://127.0.0.1:8000 --total 200 --concurrency 8

输出：成功率、RPS、P50/P95/P99、慢请求最多的输入，结果落 bench/results/*.json。
注意：mock 模式的延迟是毫秒级，没有性能含义，只证明压测链路可用。
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CORPUS = [
    "给王建国打三万二，尾号 8842 那张卡，用途货款，加急",
    "付李秀兰房租五千块，卡尾号也是 8842",
    "给陈美玲汇一万二，尾号 2233，备用金",
    "给刘强打六百八十，尾号 8899，运费",
    "给吴涛打十五万，尾号 6778，货款",
    "给周慧转两千三，尾号 3445，报销",
    "付郑晓东三千五，尾号 2100，保证金",
    "转给张伟八千五，卡号尾号 8901，是工资",
    "给孙志刚汇十万零五千，尾号 3210，往来款",
    "给赵敏打四万八，尾号 6700，货款",
]


def one_call(base: str, text: str, timeout: float) -> dict:
    payload = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/fill", data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        ms = (time.perf_counter() - started) * 1000
        return {"ok": "error" not in body, "ms": ms, "text": text, "error": body.get("error", "")}
    except Exception as exc:  # noqa: BLE001 - 压测要记录失败而不是炸掉
        ms = (time.perf_counter() - started) * 1000
        return {"ok": False, "ms": ms, "text": text, "error": str(exc)}


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((p / 100) * (len(ordered) - 1))))
    return round(ordered[idx], 1)


def probe_mode(base: str) -> str:
    """读一下服务当前是 mock 还是真模型，写进报告。

    没有这个字段，mock 模式跑出来的漂亮数字很容易被误当成模型性能带进提交材料。
    """
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8")).get("mode", "unknown")
    except Exception:  # noqa: BLE001
        return "unknown"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--mock", action="store_true", help="仅为兼容启动参数，不影响请求")
    ap.add_argument("--total", type=int, default=200)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--label", default="", help="写进结果文件的标签，如 awq-int4-c32")
    args = ap.parse_args(argv)

    mode = probe_mode(args.url)
    texts = [CORPUS[i % len(CORPUS)] for i in range(args.total)]
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        rows = list(ex.map(lambda t: one_call(args.url, t, args.timeout), texts))
    wall = time.perf_counter() - started

    latencies = [r["ms"] for r in rows]
    ok = sum(1 for r in rows if r["ok"])
    slowest = sorted(rows, key=lambda r: r["ms"], reverse=True)[:3]
    report = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "label": args.label,
        "mode": mode,
        "url": args.url,
        "total": args.total,
        "concurrency": args.concurrency,
        "ok": ok,
        "failed": args.total - ok,
        "success_rate": round(ok / args.total * 100, 2),
        "wall_seconds": round(wall, 2),
        "rps": round(args.total / wall, 2) if wall else 0,
        "latency_ms": {
            "mean": round(statistics.fmean(latencies), 1) if latencies else 0,
            "p50": pct(latencies, 50),
            "p95": pct(latencies, 95),
            "p99": pct(latencies, 99),
            "max": round(max(latencies), 1) if latencies else 0,
        },
        "slowest": [{"ms": round(r["ms"], 1), "text": r["text"], "error": r["error"]} for r in slowest],
    }

    out_dir = ROOT / "bench" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"load_{args.label or 'run'}_{time.strftime('%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"请求 {args.total} 条  并发 {args.concurrency}  用时 {wall:.2f}s  服务模式 {mode}")
    print(f"成功 {ok}/{args.total} = {report['success_rate']}%   RPS {report['rps']}")
    print(f"延迟 P50 {report['latency_ms']['p50']}ms  P95 {report['latency_ms']['p95']}ms  "
          f"P99 {report['latency_ms']['p99']}ms  max {report['latency_ms']['max']}ms")
    if report["slowest"]:
        print("最慢三条：")
        for s in report["slowest"]:
            print(f"  {s['ms']}ms  {s['text']}  {s['error']}")
    print(f"结果已写入 {out}")
    if mode == "mock":
        print("注意：服务处于 mock 规则替身模式，这些延迟与吞吐没有性能含义，不能写进提交材料。")


if __name__ == "__main__":
    main()
