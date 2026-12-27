# 方向二提交用镜像：必须基于赛事统一镜像构建，并在 FROM 里写明 digest。
#
# 构建约束（硬性）：
#   1. BASE_IMAGE 必须带 @sha256:… digest，不允许用 :latest 或浮动 tag
#   2. 镜像内不得再联网安装任何东西——统一镜像里已有什么就用什么
#   3. 入口与 start.sh 一致，评审 docker run 之后 8000 端口就是应用，30000 是推理服务
#
# 开赛后按《开赛教学》填入实际镜像，例如：
#   docker build --build-arg BASE_IMAGE=registry.example/amd-sglang:1.x@sha256:xxxx -t dict2slip .
# 或用 scripts/docker_build.sh 自动校验 digest 是否写全。

ARG BASE_IMAGE=amd-sglang-requires-digest
FROM ${BASE_IMAGE}

LABEL org.opencontainers.image.title="dict2slip" \
      org.opencontainers.image.description="一言成单 · 口述转账填单 Agent（Build on SGLang 参赛作品）" \
      org.opencontainers.image.source="https://github.com/zhangzzj/dict2slip"

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    MODEL_PATH=/models/Qwen4-35B-AWQ \
    MODEL_NAME=qwen4-35b \
    SGLANG_PORT=30000 \
    APP_PORT=8000 \
    MODE=model

WORKDIR /app

# 只拷运行期需要的东西：评测脚本与压测脚本也带上，方便评审现场复现数字
COPY d2s/ /app/d2s/
COPY data/ /app/data/
COPY static/ /app/static/
COPY eval/ /app/eval/
COPY bench/ /app/bench/
COPY start.sh /app/start.sh
RUN chmod +x /app/start.sh

EXPOSE 8000 30000

# 健康检查盯应用而不是推理服务：应用起不来时，推理服务再健康也没有意义。
HEALTHCHECK --interval=30s --timeout=5s --start-period=240s --retries=3 \
  CMD python3 -c "import urllib.request as u,sys; sys.exit(0 if u.urlopen('http://127.0.0.1:8000/api/health',timeout=3).status==200 else 1)"

# bench_serving 打的是 30000 上的推理服务；应用在 8000。
ENTRYPOINT ["/app/start.sh"]
