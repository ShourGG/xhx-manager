#!/usr/bin/env bash
# XHX Manager 原生部署（systemd）：装到 /opt/xhx-manager，以 xhx 用户运行。
#
#   sudo bash deploy/install.sh
#
# 需要 python3 (>=3.11)；前端产物 web/out 不存在时还需要 node (>=20) 现场构建。
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/xhx-manager}"
APP_USER="${APP_USER:-xhx}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "请用 root 运行（sudo bash deploy/install.sh）" >&2; exit 1; }
command -v python3 >/dev/null || { echo "缺少 python3" >&2; exit 1; }

if [ ! -f "$SRC_DIR/web/out/index.html" ]; then
  command -v npm >/dev/null || { echo "web/out 不存在且没有 npm，无法构建前端" >&2; exit 1; }
  echo "构建前端…"
  (cd "$SRC_DIR/web" && npm ci --no-audit --no-fund && NEXT_OUTPUT_EXPORT=1 npx --no-install next build)
fi

id "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR/data" "$APP_DIR/web"
rm -rf "$APP_DIR/server" "$APP_DIR/web/out"
cp -r "$SRC_DIR/server" "$APP_DIR/server"
cp -r "$SRC_DIR/web/out" "$APP_DIR/web/out"
[ -f "$APP_DIR/.env" ] || cp "$SRC_DIR/.env.example" "$APP_DIR/.env"

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip >/dev/null
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/server/requirements.txt"

chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"

# systemd 不支持 ${VAR:-默认}：没写监听地址时补上默认值
grep -q '^WB_MANAGER_HOST=' "$APP_DIR/.env" || echo 'WB_MANAGER_HOST=127.0.0.1' >> "$APP_DIR/.env"
grep -q '^WB_MANAGER_PORT=' "$APP_DIR/.env" || echo 'WB_MANAGER_PORT=7864' >> "$APP_DIR/.env"

sed "s#/opt/xhx-manager#$APP_DIR#g; s#^User=.*#User=$APP_USER#; s#^Group=.*#Group=$APP_USER#" \
  "$SRC_DIR/deploy/xhx-manager.service" > /etc/systemd/system/xhx-manager.service
systemctl daemon-reload
systemctl enable --now xhx-manager

echo
echo "已启动：systemctl status xhx-manager"
echo "初始管理员密码：cat $APP_DIR/data/initial-admin-password.txt（改过密码后自动删除）"
