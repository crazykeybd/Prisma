#!/usr/bin/env bash
set -euo pipefail

APP_USER=${PRISMA_APP_USER:-prisma}
APP_DIR=${PRISMA_APP_DIR:-/opt/prisma}
DATA_DIR=${PRISMA_DATA_DIR:-/var/lib/prisma}
CONF_DIR=${PRISMA_CONF_DIR:-/etc/prisma}
PURGE=0

usage() {
  cat <<'EOF'
用法：sudo ./uninstall-multiuser-centos7.sh [--purge]

默认只删除 /opt/prisma 程序文件，保留：
  /var/lib/prisma   账号库、项目、日志和软件库
  /etc/prisma       管理员初始密码和证书

--purge 会同时删除上述数据目录和 prisma 系统用户，且不可恢复。
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "请使用 root 或 sudo 运行" >&2; exit 1; }

if systemctl cat prisma.service >/dev/null 2>&1; then
  systemctl stop prisma 2>/dev/null || true
  systemctl disable prisma 2>/dev/null || true
fi
rm -f /etc/systemd/system/prisma.service
systemctl daemon-reload

if [ -f /etc/nginx/conf.d/prisma.conf ]; then
  rm -f /etc/nginx/conf.d/prisma.conf
  if command -v nginx >/dev/null 2>&1; then
    nginx -t >/dev/null 2>&1 && systemctl reload nginx 2>/dev/null || true
  fi
fi

rm -rf "$APP_DIR"

if [ "$PURGE" = "1" ]; then
  rm -rf "$DATA_DIR" "$CONF_DIR"
  if id -u "$APP_USER" >/dev/null 2>&1; then
    userdel "$APP_USER" 2>/dev/null || true
  fi
  rm -f /usr/local/sbin/prisma-uninstall-multiuser
  echo "Prisma 程序、数据和系统用户已删除。"
else
  echo "Prisma 程序文件已删除。"
  echo "数据保留在：$DATA_DIR"
  echo "配置保留在：$CONF_DIR"
  echo "如需彻底删除，请执行：sudo $0 --purge"
fi
