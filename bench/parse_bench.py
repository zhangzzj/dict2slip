#!/usr/bin/env python3
"""把 bench_serving 的 JSON 结果压成一张 markdown 表，直接贴进文档。

不同 SGLang 版本的字段名会变（ttft/itl/tpot 有的是 mean_、有的是 p99_），
所以这里做容错：认识的字段按固定顺序出，认不出的原样列在表尾，
绝不"猜一个数字填进去"。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

WANT = [
    ("completed", "完成请求数"),
    ("duration", "总耗时(s)"),
    ("request_throughput", "请求吞吐(req/s)"),
    ("output_throughput", "输出吞吐(tok/s)"),
    ("total_token_throughput", "总吞吐(tok/s)"),
    ("mean_ttft_ms", "TTFT 均值(ms)"),
    ("median_ttft_ms", "TTFT 中位(ms)"),
    ("p99_ttft_ms", "TTFT P99(ms)"),
    ("mean_tpot_ms", "TPOT 均值(ms)"),
    ("median_tpot_ms", "TPOT 中位(ms)"),
    ("p99_tpot_ms", "TPOT P99(ms)"),
    ("mean_itl_ms", "ITL 均值(ms)"),
    ("p99_itl_ms", "ITL P99(ms)"),
    ("mean_e2e_latency_ms", "端到端均值(ms)"),
    ("p99_e2e_latency_ms", "端到端 P99(ms)"),
]


def fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python bench/parse_bench.py bench/results/xxx.json [标签]")
        return 2
    path = Path(sys.argv[1])
    label = sys.argv[2] if len(sys.argv) > 2 else path.stem
    data = json.loads(path.read_text(encoding="utf-8"))

    print(f"\n### {label}\n")
    print("| 指标 | 数值 |")
    print("|---|---|")
    shown = set()
    for key, cn in WANT:
        if key in data:
            print(f"| {cn} | {fmt(data[key])} |")
            shown.add(key)
    extra = {k: v for k, v in data.items()
             if k not in shown and isinstance(v, (int, float, str))}
    if extra:
        print("\n其他字段：")
        for k, v in extra.items():
            print(f"- `{k}` = {fmt(v)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
