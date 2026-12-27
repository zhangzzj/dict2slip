# 方向二提交用镜像：必须基于赛事统一镜像构建，并在 FROM 里写明 digest。
#
# 开赛后按《开赛教学》填入实际镜像与 digest，例如：
#   FROM registry.example/amd-sglang:1.x@sha256:xxxxxxxx...
#
# 现在留占位是为了让构建参数化的部分先跑通，不要用占位的空 digest 去提交。

ARG BASE_IMAGE=<赛事统一镜像>
FROM ${BASE_IMAGE}

LABEL org.opencontainers.image.title="dict2slip" \
      org.opencontainers.image.description="一言成单 · 口述转账填单 Agent（Build on SGLang 参赛作品）"

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    MODEL_PATH=/models/Qwen4-35B-AWQ \
    MODEL_NAME=qwen4-35b \
    SGLANG_PORT=30000 \
    APP_PORT=8000

WORKDIR /app
COPY d2s/ /app/d2s/
COPY data/ /app/data/
COPY static/ /app/static/
COPY eval/ /app/eval/
COPY start.sh /app/start.sh
RUN chmod +x /app/start.sh

EXPOSE 8000 30000

# bench_serving 打的是 30000 上的推理服务；应用在 8000。
# 评审用 Dockerfile 构建后跑 benchmark，所以入口保持与 start.sh 一致。
ENTRYPOINT ["/app/start.sh"]
