#!/bin/sh
set -eu

SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
VERSION="__APP_VERSION__"
DESTINATION="${PRISMA_INSTALL_DIR:-$HOME/.local/share/Prisma}"
SKIP_SYSTEM_DEPS=0

usage() {
  echo "Usage: ./install.sh [--prefix DIRECTORY] [--skip-system-deps]" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --prefix)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        usage
        exit 2
      fi
      DESTINATION=$2
      shift 2
      ;;
    --skip-system-deps)
      SKIP_SYSTEM_DEPS=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 2
      ;;
  esac
done

case "$DESTINATION" in
  /*) ;;
  *)
    echo "Install directory must be an absolute path: $DESTINATION" >&2
    exit 2
    ;;
esac

if [ "$DESTINATION" = "/" ] || [ "$DESTINATION" = "$HOME" ]; then
  echo "Refusing unsafe install directory: $DESTINATION" >&2
  exit 2
fi
if [ "$(id -u)" -eq 0 ]; then
  echo "Run this installer as the desktop user, not as root." >&2
  echo "The installer will use sudo only for the bundled system RPMs." >&2
  exit 2
fi
if [ "$(uname -s)" != "Linux" ] || [ "$(uname -m)" != "x86_64" ]; then
  echo "This package requires Linux x86_64." >&2
  exit 2
fi
if [ ! -x "$SOURCE_DIR/electron" ] || \
    [ ! -x "$SOURCE_DIR/python-runtime/bin/python3" ] || \
    [ ! -f "$SOURCE_DIR/install-deps.sh" ] || \
    [ ! -f "$SOURCE_DIR/rpms/manifest.json" ] || \
    [ ! -f "$SOURCE_DIR/rpms/SHA256SUMS" ] || \
    [ ! -f "$SOURCE_DIR/rpms/RPM-GPG-KEY-CentOS-7" ]; then
  echo "The installation package is incomplete." >&2
  exit 2
fi

if [ "$SKIP_SYSTEM_DEPS" -eq 0 ] && \
    [ "${PRISMA_SKIP_SYSTEM_DEPS:-0}" != "1" ]; then
  if ! command -v sudo >/dev/null 2>&1; then
    echo "sudo is required to install the bundled CentOS 7 RPMs." >&2
    echo "Ask an administrator to run: sudo ./install-deps.sh" >&2
    exit 2
  fi
  echo "Installing the bundled CentOS 7.9 desktop runtime RPMs..."
  sudo /bin/sh "$SOURCE_DIR/install-deps.sh"
else
  echo "Skipping bundled system RPM installation."
fi

if command -v ldd >/dev/null 2>&1; then
  missing_libraries=$(ldd "$SOURCE_DIR/electron" 2>/dev/null | grep "not found" || true)
  if [ -n "$missing_libraries" ]; then
    echo "Electron still has unresolved shared libraries:" >&2
    echo "$missing_libraries" >&2
    echo "Run ./install-deps.sh as root, or install the missing CentOS 7 RPMs." >&2
    exit 2
  fi
fi

PARENT_DIR=$(dirname -- "$DESTINATION")
mkdir -p "$PARENT_DIR"
STAGING="$PARENT_DIR/.Prisma-install-$$"
cleanup() {
  rm -rf "$STAGING"
}
trap cleanup EXIT HUP INT TERM

copy_payload() {
  destination=$1
  tar \
    --exclude="./rpms" \
    --exclude="./install-deps.sh" \
    -C "$SOURCE_DIR" -cf - . | tar -C "$destination" -xf -
}

if [ -d "$DESTINATION" ]; then
  # Program files are updated while user projects, reports, skills, imported
  # software, logs and custom configuration remain in place.
  mkdir -p "$STAGING"
  tar \
    --exclude="./rpms" \
    --exclude="./install-deps.sh" \
    --exclude="./resources/app/data" \
    --exclude="./resources/app/inputs" \
    --exclude="./resources/app/software-library" \
    --exclude="./resources/app/projects" \
    --exclude="./resources/app/test_cases" \
    --exclude="./resources/app/exports" \
    --exclude="./resources/app/skills" \
    --exclude="./resources/app/log" \
    --exclude="./resources/app/config" \
    -C "$SOURCE_DIR" -cf - . | tar -C "$STAGING" -xf -
  cp -a "$STAGING/." "$DESTINATION/"
else
  mkdir -p "$DESTINATION"
  copy_payload "$DESTINATION"
fi

mkdir -p \
  "$DESTINATION/resources/app/data" \
  "$DESTINATION/resources/app/inputs" \
  "$DESTINATION/resources/app/software-library" \
  "$DESTINATION/resources/app/projects" \
  "$DESTINATION/resources/app/test_cases" \
  "$DESTINATION/resources/app/exports" \
  "$DESTINATION/resources/app/skills" \
  "$DESTINATION/resources/app/log" \
  "$DESTINATION/resources/app/config"
chmod 755 "$DESTINATION/electron" "$DESTINATION/prisma" \
  "$DESTINATION/install.sh" "$DESTINATION/uninstall.sh"
printf '%s\n' "$VERSION" > "$DESTINATION/.prisma-version"

APPLICATIONS_DIR="$HOME/.local/share/applications"
BIN_DIR="$HOME/.local/bin"
mkdir -p "$APPLICATIONS_DIR" "$BIN_DIR"
cat > "$APPLICATIONS_DIR/prisma.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Prisma
Comment=Multi-software automated testing platform
Exec="$DESTINATION/prisma"
Icon=applications-engineering
Terminal=false
Categories=Development;Utility;
StartupNotify=true
EOF
chmod 644 "$APPLICATIONS_DIR/prisma.desktop"

if [ ! -e "$BIN_DIR/prisma" ] || [ -L "$BIN_DIR/prisma" ]; then
  ln -sfn "$DESTINATION/prisma" "$BIN_DIR/prisma"
fi

echo "Prisma $VERSION installed successfully."
echo "Install directory: $DESTINATION"
echo "Launch command: $DESTINATION/prisma"
if [ -x "$BIN_DIR/prisma" ]; then
  echo "PATH launcher: $BIN_DIR/prisma"
fi
