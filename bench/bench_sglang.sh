#!/usr/bin/env bash
# 方向二：用 SGLang 自带的 bench_serving 量推理性能（吞吐 / TTFT / TPOT）。
#
# 设计原则：所有变量都从环境变量来，参数在命令里显式写出。
# 评审现场要复现同一组数字，靠的是"参数没变"，不是"我记得当时是这样跑的"。
#
# 用法：
#   MODEL_NAME=qwen4-35b ./bench/bench_sglang.sh
#   NUM_PROMPTS=200 RANDOM_INPUT=512 RANDOM_OUTPUT=128 REQUEST_RATE=8 ./bench/bench_sglang.sh
#   TAG=awq_int4 ./bench/bench_sglang.sh          # 给结果打标签，便于 bf16 / int4 对比
set -euo pipefail

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-30000}"
MODEL_NAME="${MODEL_NAME:-qwen4-35b}"
NUM_PROMPTS="${NUM_PROMPTS:-200}"
RANDOM_INPUT="${RANDOM_INPUT:-200}"
RANDOM_OUTPUT="${RANDOM_OUTPUT:-100}"
REQUEST_RATE="${REQUEST_RATE:-inf}"
TAG="${TAG:-run}"
SHARE_GPT="${SHARE_GPT:-none}"

OUTDIR="$(cd "$(dirname "$0")" && pwd)/results"
mkdir -p "${OUTDIR}"
TS="$(date +%m%d_%H%M%S)"
OUTFILE="${OUTDIR}/sglang_${TAG}_${TS}.json"

echo "→ 目标服务 ${HOST}:${PORT}  模型 ${MODEL_NAME}"
echo "→ 参数：prompts=${NUM_PROMPTS} input=${RANDOM_INPUT} output=${RANDOM_OUTPUT} rate=${REQUEST_RATE}"

# 先探活，避免对着没起来的服务白跑一轮
python3 - <<'PY'
import sys, urllib.request
try:
    urllib.request.urlopen("http://127.0.0.1:30000/health", timeout=5)
    print("→ 推理服务健康检查通过")
except Exception as exc:
    sys.exit(f"✗ 推理服务不可用：{exc}（先确认 sglang.launch_server 已起来）")
PY

# 参数以镜像内 `python3 -m sglang.bench_serving --help` 为准，这里用的是通用集合
python3 -m sglang.bench_serving \
  --backend sglang \
  --host "${HOST}" \
  --port "${PORT}" \
  --model "${MODEL_NAME}" \
  --dataset-name random \
  --random-input-len "${RANDOM_INPUT}" \
  --random-output-len "${RANDOM_OUTPUT}" \
  --num-prompts "${NUM_PROMPTS}" \
  --request-rate "${REQUEST_RATE}" \
  --share-gpt "${SHARE_GPT}" \
  --output-file "${OUTFILE}"

echo
echo "✓ 原始结果：${OUTFILE}"
python3 "$(dirname "$0")/parse_bench.py" "${OUTFILE}" "${TAG}"
