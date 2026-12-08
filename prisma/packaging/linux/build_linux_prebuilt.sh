#!/usr/bin/env bash
set -euo pipefail

APP_VERSION=${APP_VERSION:-0.1.0}

to_unix_path() {
  local value=$1
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -u "$value"
  else
    printf '%s\n' "$value"
  fi
}

SOURCE_ROOT=$(to_unix_path "${SOURCE_ROOT:-/workspace/prisma}")
DIST_ROOT=$(to_unix_path "${DIST_ROOT:-/workspace/dist}")
BUILD_ROOT=$(to_unix_path "${BUILD_ROOT:-$SOURCE_ROOT/build/linux-prebuilt}")
CACHE_ROOT=$(to_unix_path "${CACHE_ROOT:-$BUILD_ROOT/cache}")
WHEEL_DIR=$(to_unix_path "${WHEEL_DIR:-$BUILD_ROOT/wheels}")
PYTHON_ARCHIVE=$(to_unix_path "${PYTHON_ARCHIVE:?PYTHON_ARCHIVE is required}")
ELECTRON_ARCHIVE=$(to_unix_path "${ELECTRON_ARCHIVE:?ELECTRON_ARCHIVE is required}")
RPM_DIR=$(to_unix_path "${RPM_DIR:-$BUILD_ROOT/offline-rpms-runtime}")
RPM_CACHE_DIR=$(to_unix_path "${RPM_CACHE_DIR:-$BUILD_ROOT/offline-cache}")
SKIP_RPM_DOWNLOAD=${SKIP_RPM_DOWNLOAD:-0}

PACKAGE_NAME="Prisma-Linux-x64-$APP_VERSION-offline"
PACKAGE_ROOT="$BUILD_ROOT/package/$PACKAGE_NAME"
APP_ROOT="$PACKAGE_ROOT/resources/app"
PYTHON_RUNTIME="$PACKAGE_ROOT/python-runtime"
ARCHIVE="$DIST_ROOT/$PACKAGE_NAME.tar.gz"

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

[ "$(uname -m)" = "x86_64" ] || fail "This build requires an x86_64 host."
[ -f "$PYTHON_ARCHIVE" ] || fail "CPython archive is missing: $PYTHON_ARCHIVE"
[ -f "$ELECTRON_ARCHIVE" ] || fail "Electron archive is missing: $ELECTRON_ARCHIVE"
[ -d "$WHEEL_DIR" ] || fail "Wheel directory is missing: $WHEEL_DIR"
[ -f "$SOURCE_ROOT/api/server.py" ] || fail "Prisma source tree is incomplete."
[ -f "$SOURCE_ROOT/packaging/linux/fetch_offline_rpms.py" ] || \
  fail "Offline RPM fetch script is missing."

echo "Preparing the Linux package staging directory..."
rm -rf "$BUILD_ROOT/package"
mkdir -p "$PACKAGE_ROOT" "$APP_ROOT" "$PYTHON_RUNTIME" "$DIST_ROOT"

export MSYS=winsymlinks:nativestrict
tar -xzf "$PYTHON_ARCHIVE" -C "$PYTHON_RUNTIME" --strip-components=1
unzip -q "$ELECTRON_ARCHIVE" -d "$PACKAGE_ROOT"

copy_tree() {
  local source=$1
  local destination=$2
  [ -d "$source" ] || fail "Required application directory is missing: $source"
  mkdir -p "$destination"
  (
    cd "$source"
    tar \
      --exclude='__pycache__' \
      --exclude='*.pyc' \
      --exclude='*.pyo' \
      --exclude='prisma_users.db*' \
      --exclude='ai_connections.json' \
      -cf - .
  ) | tar -C "$destination" -xf -
}

echo "Copying Prisma application files..."
copy_tree "$SOURCE_ROOT/api" "$APP_ROOT/api"
copy_tree "$SOURCE_ROOT/ai" "$APP_ROOT/ai"
copy_tree "$SOURCE_ROOT/common" "$APP_ROOT/common"
copy_tree "$SOURCE_ROOT/gui" "$APP_ROOT/gui"
copy_tree "$SOURCE_ROOT/keywords" "$APP_ROOT/keywords"
copy_tree "$SOURCE_ROOT/run_prisma" "$APP_ROOT/run_prisma"
copy_tree "$SOURCE_ROOT/software" "$APP_ROOT/software"
copy_tree "$SOURCE_ROOT/config" "$APP_ROOT/config"
copy_tree "$SOURCE_ROOT/data" "$APP_ROOT/data"
copy_tree "$SOURCE_ROOT/inputs" "$APP_ROOT/inputs"
copy_tree "$SOURCE_ROOT/skills" "$APP_ROOT/skills"
copy_tree "$SOURCE_ROOT/software-library" "$APP_ROOT/software-library"
copy_tree "$SOURCE_ROOT/tauri-app/ui" "$APP_ROOT/ui"
copy_tree "$SOURCE_ROOT/docs" "$APP_ROOT/docs"

mkdir -p "$APP_ROOT/projects"
if [ -d "$SOURCE_ROOT/projects" ]; then
  (
    cd "$SOURCE_ROOT/projects"
    tar \
      --exclude='__pycache__' \
      --exclude='test_cases' \
      --exclude='exports' \
      --exclude='log' \
      --exclude='*.pyc' \
      --exclude='*.pyo' \
      -cf - .
  ) | tar -C "$APP_ROOT/projects" -xf -
fi

for name in project_store.py requirements.txt README.md; do
  [ -f "$SOURCE_ROOT/$name" ] || fail "Required application file is missing: $name"
  cp "$SOURCE_ROOT/$name" "$APP_ROOT/$name"
done
find "$SOURCE_ROOT" -maxdepth 1 -type f -name "*.md" \
  -exec cp {} "$APP_ROOT/" \;

cp "$SOURCE_ROOT/packaging/electron-linux/main.js" "$APP_ROOT/main.js"
cp "$SOURCE_ROOT/packaging/electron-linux/preload.js" "$APP_ROOT/preload.js"
sed "s/\"version\": \"[^\"]*\"/\"version\": \"$APP_VERSION\"/" \
  "$SOURCE_ROOT/packaging/electron-linux/package.json" > "$APP_ROOT/package.json"

sed \
  -e 's/\r$//' \
  -e "s/__APP_VERSION__/$APP_VERSION/g" \
  "$SOURCE_ROOT/packaging/electron-linux/install.sh" > "$PACKAGE_ROOT/install.sh"
sed 's/\r$//' "$SOURCE_ROOT/packaging/electron-linux/uninstall.sh" \
  > "$PACKAGE_ROOT/uninstall.sh"
sed 's/\r$//' "$SOURCE_ROOT/packaging/electron-linux/prisma" \
  > "$PACKAGE_ROOT/prisma"
sed 's/\r$//' "$SOURCE_ROOT/packaging/electron-linux/install-deps.sh" \
  > "$PACKAGE_ROOT/install-deps.sh"
cp "$SOURCE_ROOT/packaging/LINUX-INSTALL.md" "$PACKAGE_ROOT/LINUX-INSTALL.md"
sed 's/\r$//' "$SOURCE_ROOT/packaging/linux/install-multiuser-centos7.sh" \
  > "$PACKAGE_ROOT/install-multiuser-centos7.sh"
sed 's/\r$//' "$SOURCE_ROOT/packaging/linux/install-multiuser-user-centos7.sh" \
  > "$PACKAGE_ROOT/install-multiuser-user-centos7.sh"
sed 's/\r$//' "$SOURCE_ROOT/packaging/linux/uninstall-multiuser-centos7.sh" \
  > "$PACKAGE_ROOT/uninstall-multiuser-centos7.sh"
sed 's/\r$//' "$SOURCE_ROOT/packaging/linux/prisma-multiuser.service" \
  > "$PACKAGE_ROOT/prisma-multiuser.service"
sed 's/\r$//' "$SOURCE_ROOT/packaging/linux/prisma-multiuser-user.service" \
  > "$PACKAGE_ROOT/prisma-multiuser-user.service"
sed 's/\r$//' "$SOURCE_ROOT/packaging/linux/prisma-nginx.conf" \
  > "$PACKAGE_ROOT/prisma-nginx.conf"
cp "$SOURCE_ROOT/docs/集中式多用户-CentOS7.9部署.md" \
  "$PACKAGE_ROOT/MULTIUSER-CENTOS7.md"
cp "$SOURCE_ROOT/docs/集中式多用户-CentOS7.9-普通用户安装.md" \
  "$PACKAGE_ROOT/MULTIUSER-CENTOS7-USER.md"

echo "Installing Python dependencies from manylinux wheels..."
SITE_PACKAGES="$PYTHON_RUNTIME/lib/python3.8/site-packages"
mkdir -p "$SITE_PACKAGES"
wheel_count=0
for wheel in "$WHEEL_DIR"/*.whl; do
  [ -f "$wheel" ] || fail "No Python wheels were found in $WHEEL_DIR"
  unzip -q -o "$wheel" -d "$SITE_PACKAGES"
  wheel_count=$((wheel_count + 1))
done
[ "$wheel_count" -ge 3 ] || fail "Expected openpyxl, PyYAML and et-xmlfile wheels."

mkdir -p "$APP_ROOT/log" "$APP_ROOT/test_cases" "$APP_ROOT/exports"
find "$PACKAGE_ROOT" -type d -name "__pycache__" -prune -exec rm -rf {} +
find "$PACKAGE_ROOT" -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete

if [ "$SKIP_RPM_DOWNLOAD" != "1" ]; then
  echo "Resolving and downloading the CentOS 7.9 offline RPM runtime..."
  python "$SOURCE_ROOT/packaging/linux/fetch_offline_rpms.py" \
    --output-dir "$RPM_DIR" \
    --cache-dir "$RPM_CACHE_DIR" \
    --elf-root "$PACKAGE_ROOT"
else
  [ -f "$RPM_DIR/manifest.json" ] || \
    fail "Offline RPM manifest is missing: $RPM_DIR/manifest.json"
fi

[ -f "$RPM_DIR/manifest.json" ] || fail "Offline RPM manifest is missing."
[ -f "$RPM_DIR/SHA256SUMS" ] || fail "Offline RPM checksum list is missing."
[ -f "$RPM_DIR/RPM-GPG-KEY-CentOS-7" ] || fail "CentOS 7 RPM signing key is missing."
mkdir -p "$PACKAGE_ROOT/rpms"
cp -a "$RPM_DIR/." "$PACKAGE_ROOT/rpms/"

echo "Creating the CentOS 7.9 installation archive..."
python "$SOURCE_ROOT/packaging/linux/create_linux_archive.py" \
  --root "$BUILD_ROOT/package" \
  --archive "$ARCHIVE" \
  --top-level "$PACKAGE_NAME"

python "$SOURCE_ROOT/packaging/linux/validate_linux_bundle.py" \
  --archive "$ARCHIVE"

checksum=$(sha256sum "$ARCHIVE" | awk '{print $1}')
printf '%s  %s\n' "$checksum" "$(basename "$ARCHIVE")" > "$ARCHIVE.sha256"

echo ""
echo "Offline CentOS 7.9 package ready:"
echo "  $ARCHIVE"
echo "  SHA256: $checksum"
echo "  Offline RPMs: $(find "$PACKAGE_ROOT/rpms" -maxdepth 1 -type f -name '*.rpm' | wc -l)"
echo "  Target: CentOS 7.9 x86_64 (glibc 2.17, no network required)"
