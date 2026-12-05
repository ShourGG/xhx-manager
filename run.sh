#!/usr/bin/env bash
# 本机直接运行：首次会建虚拟环境、装依赖、构建前端，然后启动。
#   ./run.sh             # 启动（默认 127.0.0.1:7864）
#   ./run.sh --update    # 更新代码后重装依赖、重建前端再启动
set -euo pipefail
cd "$(dirname "$0")"
update=0
[ "${1:-}" = "--update" ] && update=1
if [ ! -d .venv ]; then python3 -m venv .venv; update=1; fi
[ "$update" = 1 ] && .venv/bin/pip install -q -r server/requirements.txt
if [ "$update" = 1 ] || [ ! -f web/out/index.html ]; then
  (cd web && npm ci --no-audit --no-fund && npm run build:export)
fi
[ -f .env ] || cp .env.example .env
exec .venv/bin/python -m server.serve --host "${WB_MANAGER_HOST:-127.0.0.1}" --port "${WB_MANAGER_PORT:-7864}" --env-file .env
