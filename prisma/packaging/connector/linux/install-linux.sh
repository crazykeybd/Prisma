#!/bin/sh
set -eu

SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DESTINATION="${PRISMA_CONNECTOR_HOME:-$HOME/.local/share/PrismaConnector}"
APPLICATIONS_DIR="$HOME/.local/share/applications"
BIN_DIR="$HOME/.local/bin"

if [ "$(uname -s)" != "Linux" ] || [ "$(uname -m)" != "x86_64" ]; then
  echo "此安装包适用于 Linux x86_64。" >&2
  exit 2
fi

if [ "$(id -u)" -eq 0 ]; then
  echo "请使用普通桌面用户运行本脚本，不需要 root 权限。" >&2
  exit 2
fi

case "$DESTINATION" in
  "$HOME"/*) ;;
  *)
    echo "安装目录必须位于当前用户主目录内：$DESTINATION" >&2
    exit 2
    ;;
esac
case "$DESTINATION" in
  *"/../"*|*"/..")
    echo "安装目录不能包含上级目录跳转：$DESTINATION" >&2
    exit 2
    ;;
esac
if [ "$DESTINATION" = "$HOME" ]; then
  echo "拒绝使用用户主目录作为安装目录。" >&2
  exit 2
fi

if [ ! -x "$SOURCE_DIR/electron" ] || [ ! -f "$SOURCE_DIR/resources/app/main.js" ]; then
  echo "安装包不完整：找不到 electron 或 resources/app/main.js" >&2
  exit 2
fi

if command -v ldd >/dev/null 2>&1; then
  MISSING=$(ldd "$SOURCE_DIR/electron" 2>/dev/null | grep "not found" || true)
  if [ -n "$MISSING" ]; then
    echo "系统缺少 Electron 运行库，无法启动：" >&2
    echo "$MISSING" >&2
    echo "" >&2
    echo "请在图形桌面环境中补齐 GTK 3、NSS、X11 等运行库；" >&2
    echo "如无权安装，请联系系统管理员。" >&2
    exit 2
  fi
fi

PARENT_DIR=$(dirname -- "$DESTINATION")
mkdir -p "$PARENT_DIR"
STAGING="$PARENT_DIR/.PrismaConnector-install-$$"
cleanup() {
  rm -rf "$STAGING"
}
trap cleanup EXIT HUP INT TERM

mkdir -p "$STAGING"
(
  cd "$SOURCE_DIR"
  tar --exclude="./install-linux.sh" -cf - .
) | tar -C "$STAGING" -xf -

if [ -d "$DESTINATION" ]; then
  rm -rf "$DESTINATION"
fi
mv "$STAGING" "$DESTINATION"
chmod 755 "$DESTINATION/electron" "$DESTINATION/prisma-connector" \
  "$DESTINATION/启动Prisma连接器.sh" "$DESTINATION/uninstall-linux.sh" \
  "$DESTINATION/check-deps.sh"

mkdir -p "$APPLICATIONS_DIR" "$BIN_DIR"
cat > "$APPLICATIONS_DIR/prisma-connector.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Prisma 连接器
Comment=通过 SSH 隧道连接 Prisma 多用户服务
Exec="$DESTINATION/prisma-connector"
Icon=$DESTINATION/resources/app/assets/icon.png
Terminal=false
Categories=Development;Utility;Network;
StartupNotify=true
TryExec=$DESTINATION/prisma-connector
EOF
chmod 644 "$APPLICATIONS_DIR/prisma-connector.desktop"

if [ ! -e "$BIN_DIR/prisma-connector" ] || [ -L "$BIN_DIR/prisma-connector" ]; then
  ln -sfn "$DESTINATION/prisma-connector" "$BIN_DIR/prisma-connector"
fi

echo "Prisma 连接器安装完成。"
echo "安装目录：$DESTINATION"
echo "启动命令：$DESTINATION/prisma-connector"
echo "应用菜单：Prisma 连接器"
if [ -x "$BIN_DIR/prisma-connector" ]; then
  echo "PATH 命令：$BIN_DIR/prisma-connector"
fi
