#!/bin/sh
set -eu

APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if ! command -v ldd >/dev/null 2>&1; then
  echo "系统缺少 ldd，无法检查运行库。" >&2
  exit 2
fi

MISSING=$(ldd "$APP_DIR/electron" 2>/dev/null | grep "not found" || true)
if [ -n "$MISSING" ]; then
  echo "以下 Electron 运行库缺失：" >&2
  echo "$MISSING" >&2
  exit 2
fi

echo "Electron 运行库检查通过。"
