#!/usr/bin/env bash
# 构建方向二提交镜像：强制要求 BASE_IMAGE 带 sha256 digest。
#
# 为什么卡这一步：赛事要求 FROM 写 digest，用浮动 tag 构建出来的镜像无法复现，
# 评审核对不上就会直接扣分。与其赛期现场手抖，不如让脚本在本地就拦住。
set -euo pipefail

usage() {
  cat <<'EOF'
用法：
  BASE_IMAGE="registry/repo:tag@sha256:xxxx" ./scripts/docker_build.sh [镜像名]

例：
  BASE_IMAGE="registry.example/amd-sglang:1.0@sha256:abc123..." ./scripts/docker_build.sh dict2slip:sub
EOF
}

if [[ $# -gt 0 && ( "$1" == "-h" || "$1" == "--help" ) ]]; then
  usage; exit 0
fi

BASE_IMAGE="${BASE_IMAGE:-}"
TAG="${1:-dict2slip:sub}"

if [[ -z "${BASE_IMAGE}" ]]; then
  echo "✗ 没有设置 BASE_IMAGE。请先用开赛教学里给的统一镜像地址（必须带 @sha256:）。" >&2
  usage; exit 2
fi

if [[ "${BASE_IMAGE}" != *"@sha256:"* ]]; then
  echo "✗ BASE_IMAGE 缺少 digest：${BASE_IMAGE}" >&2
  echo "  正确形式：registry/repo:tag@sha256:<64 位十六进制>" >&2
  exit 3
fi

echo "→ 基础镜像：${BASE_IMAGE}"
echo "→ 目标镜像：${TAG}"

docker build \
  --build-arg BASE_IMAGE="${BASE_IMAGE}" \
  -t "${TAG}" \
  .

echo
echo "✓ 构建完成"
echo "  起服务：docker run --gpus all -p 8000:8000 -p 30000:30000 -v /path/to/models:/models ${TAG}"
echo "  自检：  curl -s localhost:8000/api/health | head -c 300"
echo "  记录：  docker image inspect ${TAG} --format '{{index .RepoDigests 0}}'"
