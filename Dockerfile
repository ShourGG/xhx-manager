# syntax=docker/dockerfile:1
#
# XHX Manager —— 单容器：FastAPI 后端 + 静态前端 + 进程内小浣熊账号池。
# 没有任何外部上游进程；数据（SQLite、管理员账号）都在 /app/data。
#
#   docker build -t xhx-manager .
#   docker build --build-arg NPM_REGISTRY=https://registry.npmmirror.com \
#                --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple -t xhx-manager .

# ── 1) 前端：Next.js 静态导出 ─────────────────────────────────────────
FROM node:20-alpine AS web
WORKDIR /src
ARG NPM_REGISTRY=""
# 子路径部署（反代挂在 /xhx 之类前缀下）时传入，须与运行时的 WB_BASE_PATH 一致
ARG BASE_PATH=""
ENV NEXT_PUBLIC_BASE_PATH=$BASE_PATH \
    NEXT_TELEMETRY_DISABLED=1
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund ${NPM_REGISTRY:+--registry=$NPM_REGISTRY}
COPY web/ ./
RUN rm -rf out .next \
    && NEXT_OUTPUT_EXPORT=1 npx --no-install next build \
    && test -f out/index.html

# ── 2) 运行时 ─────────────────────────────────────────────────────────
FROM python:3.12-alpine
ARG PIP_INDEX_URL=""
ARG GIT_SHA=""
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    WB_MANAGER_HOST=0.0.0.0 \
    WB_MANAGER_PORT=7864 \
    WB_DATA_DIR=/app/data \
    WB_STATIC_DIR=/app/web/out \
    XHX_GIT_SHA=$GIT_SHA
RUN apk add --no-cache curl ca-certificates tzdata
WORKDIR /app
COPY server/requirements.txt /app/server/requirements.txt
RUN apk add --no-cache --virtual .build-deps build-base libffi-dev openssl-dev \
    && pip install --no-cache-dir ${PIP_INDEX_URL:+--index-url $PIP_INDEX_URL} -r /app/server/requirements.txt \
    && apk del .build-deps
COPY server /app/server
COPY --from=web /src/out /app/web/out
RUN addgroup -g 10001 app \
    && adduser -D -u 10001 -G app -h /app -s /bin/sh app \
    && mkdir -p /app/data \
    && chown -R app:app /app
USER app
EXPOSE 7864
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:7864/api/healthz || exit 1
CMD ["python", "-m", "uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "7864", "--timeout-keep-alive", "75", "--timeout-graceful-shutdown", "20"]
