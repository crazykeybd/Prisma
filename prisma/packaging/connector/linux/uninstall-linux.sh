#!/bin/sh
set -eu

DESTINATION="${PRISMA_CONNECTOR_HOME:-$HOME/.local/share/PrismaConnector}"
APPLICATIONS_DIR="$HOME/.local/share/applications"
BIN_DIR="$HOME/.local/bin"

case "$DESTINATION" in
  "$HOME"/*) ;;
  *)
    echo "拒绝删除用户目录之外的路径：$DESTINATION" >&2
    exit 2
    ;;
esac
case "$DESTINATION" in
  *"/../"*|*"/..")
    echo "拒绝删除包含上级目录跳转的路径：$DESTINATION" >&2
    exit 2
    ;;
esac
if [ "$DESTINATION" = "$HOME" ]; then
  echo "拒绝删除用户主目录。" >&2
  exit 2
fi

rm -f "$APPLICATIONS_DIR/prisma-connector.desktop"
if [ -L "$BIN_DIR/prisma-connector" ]; then
  rm -f "$BIN_DIR/prisma-connector"
fi
if [ -d "$DESTINATION" ]; then
  rm -rf "$DESTINATION"
fi

echo "Prisma 连接器已卸载。用户连接配置仍保留在个人配置目录，可手动删除。"
