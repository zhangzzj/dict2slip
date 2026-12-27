#!/usr/bin/env bash
# 一言成单 Dict2Slip · 一键启动
#
#   MODE=mock  ./start.sh          # 无 GPU，规则替身，只用于界面/链路自测
#   MODE=model ./start.sh          # 比赛正式模式：拉起 SGLang + 应用
#
# 正式模式默认按 AMD 统一镜像里的 sglang 模块入口启动；若镜像暴露的是别的命令，
# 用 SGLANG_CMD 覆盖，见 README「模型服务」一节。
set -euo pipefail
cd "$(dirname "$0")"

MODE="${MODE:-model}"
MODEL_PATH="${MODEL_PATH:-/models/Qwen4-35B-AWQ}"
MODEL_NAME="${MODEL_NAME:-qwen4-35b}"
SGLANG_PORT="${SGLANG_PORT:-30000}"
APP_PORT="${APP_PORT:-8000}"
SGLANG_CMD="${SGLANG_CMD:-}"

export PYTHONUNBUFFERED=1
export PYTHONIOENCODING=utf-8

if [[ "$MODE" == "mock" ]]; then
  echo "[mock] 规则替身模式，端口 ${APP_PORT}（仅供开发自测，不可用于评审演示）"
  exec python3 -m d2s.server --mock --host 0.0.0.0 --port "$APP_PORT"
fi

if [[ -z "${SKIP_SGLANG:-}" ]]; then
  echo "[1/3] 拉起 SGLang（模型：${MODEL_PATH}）"
  if [[ -n "$SGLANG_CMD" ]]; then
    bash -c "$SGLANG_CMD" &
  else
    python3 -m sglang.launch_server \
      --model-path "$MODEL_PATH" \
      --host 127.0.0.1 --port "$SGLANG_PORT" \
      --quantization awq \
      --mem-fraction-static 0.85 \
      --chunked-prefill-size 4096 \
      --max-running-requests 32 \
      --trust-remote-code &
  fi
  SGLANG_PID=$!
  trap 'kill ${SGLANG_PID} 2>/dev/null || true' EXIT

  for i in $(seq 1 240); do
    if curl -sf "http://127.0.0.1:${SGLANG_PORT}/v1/models" >/dev/null 2>&1; then
      echo "      SGLang 就绪，用时 ${i}s"
      break
    fi
    sleep 1
    if [[ $i -eq 240 ]]; then
      echo "      SGLang 240s 未就绪，退出。检查：端口 ${SGLANG_PORT}、显存是否够、量化格式是否匹配"
      exit 1
    fi
  done
fi

echo "[2/3] 自检：跑一条口述"
python3 - <<'PY'
import os, sys
from d2s.accounts import AccountBook
from d2s.brain import Brain
from d2s.fields import postprocess

brain = Brain(f"http://127.0.0.1:{os.environ.get('SGLANG_PORT','30000')}",
              os.environ.get('MODEL_NAME','qwen4-35b'))
book = AccountBook()
out = postprocess(brain.extract("给王建国打三万二，尾号 8842 那张卡，用途货款")["raw"], book)
print("      收款人:", out["document"]["payee_name"], out["document"]["payee_account"])
print("      金额  :", out["document"]["amount"], out["document"]["amount_cn"])
if not out["document"]["amount"] or not out["document"]["payee_account"]:
    print("      自检未通过：关键字段为空", file=sys.stderr)
    sys.exit(1)
print("      自检通过")
PY

echo "[3/3] 启动应用 http://0.0.0.0:${APP_PORT}"
exec python3 -m d2s.server --host 0.0.0.0 --port "$APP_PORT" \
  --base-url "http://127.0.0.1:${SGLANG_PORT}" --model "$MODEL_NAME"
