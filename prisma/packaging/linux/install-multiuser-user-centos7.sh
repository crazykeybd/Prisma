#!/usr/bin/env bash
set -euo pipefail
umask 022

PRISMA_HOME=${PRISMA_HOME:-$HOME/prisma}
CONF_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/prisma
HOST=0.0.0.0
PORT=18443
SERVER_NAME=""
ADMIN_USER=admin
ADMIN_PASSWORD=""
SESSION_HOURS=12
TLS_CERT=""
TLS_KEY=""
MODE=auto
START_NOW=1

INSTALL_CONF="$CONF_DIR/install.conf"
if [ -f "$INSTALL_CONF" ]; then
  # shellcheck disable=SC1090
  . "$INSTALL_CONF"
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PKG_DIR=$SCRIPT_DIR

usage() {
  cat <<'EOF'
Prisma CentOS 7.9 普通用户安装器（无需 root）

所有文件安装在当前用户目录，不创建系统用户、不修改系统服务，
也不修改 firewalld。默认使用 18443 端口。

用法：
  ./install-multiuser-user-centos7.sh [选项]

常用选项：
  --package-dir DIR       解压后的离线包目录（默认：脚本所在目录）
  --home DIR              安装目录（默认：$HOME/prisma）
  --server-name NAME      访问域名或 IP（默认：hostname -f）
  --host 0.0.0.0|127.0.0.1
                          监听地址（默认 0.0.0.0；仅 SSH 隧道时用 127.0.0.1）
  --port PORT             HTTPS 端口（默认 18443，必须为 1024 或更高）
  --admin-user NAME       初始管理员用户名（默认 admin）
  --admin-password PASS   初始管理员密码；不填则自动生成
  --session-hours HOURS   登录有效期（默认 12）
  --tls-cert FILE         自定义证书；不填则自动生成自签名证书
  --tls-key FILE          自定义私钥
  --mode auto|systemd|nohup
                          启动方式（默认 auto；systemd 指用户级服务）
  --no-start              只安装并生成脚本，不立即启动
  -h, --help              显示本帮助

示例：
  ./install-multiuser-user-centos7.sh --server-name 192.168.10.20
  ./install-multiuser-user-centos7.sh --host 127.0.0.1 --server-name localhost
EOF
}

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

die() {
  echo "错误：$*" >&2
  exit 1
}

warn() {
  echo "警告：$*" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --package-dir)
      [ "$#" -ge 2 ] || die "--package-dir 缺少参数"
      PKG_DIR=$2
      shift 2
      ;;
    --home)
      [ "$#" -ge 2 ] || die "--home 缺少参数"
      PRISMA_HOME=$2
      shift 2
      ;;
    --server-name)
      [ "$#" -ge 2 ] || die "--server-name 缺少参数"
      SERVER_NAME=$2
      shift 2
      ;;
    --host)
      [ "$#" -ge 2 ] || die "--host 缺少参数"
      HOST=$2
      shift 2
      ;;
    --port)
      [ "$#" -ge 2 ] || die "--port 缺少参数"
      PORT=$2
      shift 2
      ;;
    --admin-user)
      [ "$#" -ge 2 ] || die "--admin-user 缺少参数"
      ADMIN_USER=$2
      shift 2
      ;;
    --admin-password)
      [ "$#" -ge 2 ] || die "--admin-password 缺少参数"
      ADMIN_PASSWORD=$2
      shift 2
      ;;
    --session-hours)
      [ "$#" -ge 2 ] || die "--session-hours 缺少参数"
      SESSION_HOURS=$2
      shift 2
      ;;
    --tls-cert)
      [ "$#" -ge 2 ] || die "--tls-cert 缺少参数"
      TLS_CERT=$2
      shift 2
      ;;
    --tls-key)
      [ "$#" -ge 2 ] || die "--tls-key 缺少参数"
      TLS_KEY=$2
      shift 2
      ;;
    --mode)
      [ "$#" -ge 2 ] || die "--mode 缺少参数"
      MODE=$2
      shift 2
      ;;
    --no-start)
      START_NOW=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知参数：$1（使用 --help 查看用法）"
      ;;
  esac
done

[ "$(id -u)" -ne 0 ] || \
  die "请用普通账号运行，不要使用 root 或 sudo；所有文件只安装在当前用户目录"
[ "$(uname -s)" = "Linux" ] || die "本脚本只能在 Linux 上运行"
[ "$(uname -m)" = "x86_64" ] || die "仅支持 x86_64"
command -v tar >/dev/null 2>&1 || die "系统缺少 tar"

case "$MODE" in
  auto|systemd|nohup) ;;
  *) die "--mode 只能是 auto、systemd 或 nohup" ;;
esac
case "$HOST" in
  0.0.0.0|127.0.0.1) ;;
  *) die "--host 只能是 0.0.0.0 或 127.0.0.1" ;;
esac

[[ "$PORT" =~ ^[0-9]+$ ]] || die "--port 必须是数字"
[ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] || \
  die "普通用户不能绑定 1024 以下端口，请使用 18443 或其他高位端口"
[[ "$SESSION_HOURS" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "--session-hours 必须是数字"
printf '%s' "$ADMIN_USER" | grep -Eq '^[A-Za-z0-9_.-]{3,32}$' || \
  die "--admin-user 只能包含字母、数字、点、下划线和连字符，长度 3-32"

if [ -n "$ADMIN_PASSWORD" ]; then
  [ "${#ADMIN_PASSWORD}" -ge 8 ] || die "管理员密码至少 8 位"
  printf '%s' "$ADMIN_PASSWORD" | grep -Eq '^[A-Za-z0-9._@%+=-]+$' || \
    die "管理员密码只能包含字母、数字和 . _ @ % + = -"
fi

case "$PRISMA_HOME$CONF_DIR" in
  *[[:space:]]*|*\|*) die "安装路径不能包含空格或竖线：$PRISMA_HOME / $CONF_DIR" ;;
esac
[ "$PRISMA_HOME" != "/" ] && [ "$PRISMA_HOME" != "$HOME" ] || \
  die "安装目录不能是 / 或用户主目录本身"

PKG_DIR=$(CDPATH= cd -- "$PKG_DIR" && pwd) || die "安装包目录不存在：$PKG_DIR"
[ -x "$PKG_DIR/python-runtime/bin/python3" ] || \
  die "缺少 python-runtime/bin/python3；请使用新的 Linux 离线安装包"
[ -f "$PKG_DIR/resources/app/api/server.py" ] || \
  die "缺少 resources/app/api/server.py；安装包不完整"
[ -f "$PKG_DIR/resources/app/api/multiuser.py" ] || \
  die "安装包不包含多用户模块，请重新构建或使用新版离线包"
[ -f "$PKG_DIR/resources/app/ui/login.html" ] || \
  die "安装包不包含登录页面，请重新构建或使用新版离线包"
[ -f "$PKG_DIR/resources/app/ui/admin.html" ] || \
  die "安装包不包含管理页面，请重新构建或使用新版离线包"
[ -f "$PKG_DIR/prisma-multiuser-user.service" ] || \
  die "缺少 prisma-multiuser-user.service"

PKG_PYTHON="$PKG_DIR/python-runtime/bin/python3"
"$PKG_PYTHON" -s -c 'import sys; print(sys.version.split()[0])' >/dev/null 2>&1 || \
  die "内置 Python 运行时无法启动，请确认目标是 CentOS 7.9 x86_64"

if [ -z "$SERVER_NAME" ]; then
  SERVER_NAME=$(hostname -f 2>/dev/null || true)
  if [ -z "$SERVER_NAME" ]; then
    SERVER_NAME=$(hostname 2>/dev/null || true)
  fi
fi
[ -n "$SERVER_NAME" ] || die "无法确定服务器名，请使用 --server-name 指定"
SERVER_NAME=${SERVER_NAME%.}
printf '%s' "$SERVER_NAME" | grep -Eq '^[A-Za-z0-9._-]+$' || \
  die "--server-name 只能包含字母、数字、点、下划线和连字符"

SERVER_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || true)

mkdir -p "$PRISMA_HOME"
PRISMA_HOME=$(CDPATH= cd -- "$PRISMA_HOME" && pwd)
APP_DIR="$PRISMA_HOME/server"
DATA_DIR="$PRISMA_HOME/data"
BIN_DIR="$PRISMA_HOME/bin"
RUN_DIR="$PRISMA_HOME/run"
LOG_DIR="$PRISMA_HOME/log"
mkdir -p "$APP_DIR" "$DATA_DIR" "$CONF_DIR" "$BIN_DIR" "$RUN_DIR" "$LOG_DIR"
chmod 700 "$PRISMA_HOME" "$DATA_DIR" "$CONF_DIR" "$BIN_DIR" "$RUN_DIR" "$LOG_DIR"

if [ -x "$BIN_DIR/prisma-stop" ]; then
  "$BIN_DIR/prisma-stop" >/dev/null 2>&1 || true
fi
if command -v systemctl >/dev/null 2>&1; then
  systemctl --user stop prisma.service >/dev/null 2>&1 || true
fi

log "复制程序文件到 $APP_DIR"
EXCLUDES=(
  --exclude='resources/app/projects'
  --exclude='resources/app/projects/*'
  --exclude='resources/app/data'
  --exclude='resources/app/data/*'
  --exclude='resources/app/config'
  --exclude='resources/app/config/*'
  --exclude='resources/app/log'
  --exclude='resources/app/log/*'
  --exclude='resources/app/inputs'
  --exclude='resources/app/inputs/*'
  --exclude='resources/app/test_cases'
  --exclude='resources/app/test_cases/*'
  --exclude='resources/app/exports'
  --exclude='resources/app/exports/*'
  --exclude='resources/app/software-library'
  --exclude='resources/app/software-library/*'
  --exclude='resources/app/skills'
  --exclude='resources/app/skills/*'
)
tar -C "$PKG_DIR" "${EXCLUDES[@]}" -cf - python-runtime resources/app \
  | tar -C "$APP_DIR" -xf -
chmod 755 "$APP_DIR/python-runtime/bin/python3" \
  "$APP_DIR/python-runtime/bin/python3.8"

log "把可变数据放到 $DATA_DIR"
for name in projects data config log inputs test_cases exports software-library skills; do
  source_path="$APP_DIR/resources/app/$name"
  seed_path="$PKG_DIR/resources/app/$name"
  data_path="$DATA_DIR/$name"
  mkdir -p "$data_path"
  if [ -d "$seed_path" ] && [ -z "$(ls -A "$data_path" 2>/dev/null || true)" ]; then
    cp -a "$seed_path/." "$data_path/"
  fi
  if [ -L "$source_path" ] || [ -f "$source_path" ]; then
    rm -f "$source_path"
  elif [ -d "$source_path" ]; then
    rm -rf "$source_path"
  else
    rm -f "$source_path"
  fi
  ln -s "$data_path" "$source_path"
done
chmod -R u+rwX,go-rwx "$DATA_DIR"

FIRST_RUN=0
if [ ! -f "$DATA_DIR/prisma_users.db" ]; then
  FIRST_RUN=1
fi

if [ -z "$ADMIN_PASSWORD" ] && [ ! -f "$CONF_DIR/prisma.env" ]; then
  ADMIN_PASSWORD=$("$PKG_PYTHON" -s - <<'PY'
import secrets
import string

alphabet = string.ascii_letters + string.digits
print("".join(secrets.choice(alphabet) for _ in range(20)))
PY
)
fi

if [ -n "$ADMIN_PASSWORD" ]; then
  (
    umask 077
    printf "PRISMA_ADMIN_PASSWORD='%s'\n" "$ADMIN_PASSWORD" > "$CONF_DIR/prisma.env"
  )
  chmod 600 "$CONF_DIR/prisma.env"
else
  [ -f "$CONF_DIR/prisma.env" ] || die "无法创建管理员密码文件"
fi

mkdir -p "$CONF_DIR/tls"
chmod 700 "$CONF_DIR/tls"
if [ -n "$TLS_CERT" ] || [ -n "$TLS_KEY" ]; then
  [ -n "$TLS_CERT" ] && [ -n "$TLS_KEY" ] || \
    die "--tls-cert 与 --tls-key 必须同时提供"
  if [ -f "$TLS_CERT" ] && [ -f "$TLS_KEY" ]; then
    cp "$TLS_CERT" "$CONF_DIR/tls/prisma.crt"
    cp "$TLS_KEY" "$CONF_DIR/tls/prisma.key"
    chmod 644 "$CONF_DIR/tls/prisma.crt"
    chmod 600 "$CONF_DIR/tls/prisma.key"
  elif [ -f "$CONF_DIR/tls/prisma.crt" ] && [ -f "$CONF_DIR/tls/prisma.key" ]; then
    log "自定义证书源文件不存在，沿用已安装证书"
  else
    die "证书或私钥文件不存在：$TLS_CERT / $TLS_KEY"
  fi
elif [ ! -f "$CONF_DIR/tls/prisma.crt" ] || [ ! -f "$CONF_DIR/tls/prisma.key" ]; then
  command -v openssl >/dev/null 2>&1 || die "系统缺少 openssl，无法生成自签名证书"
  log "生成自签名 HTTPS 证书（CN=$SERVER_NAME）"
  if printf '%s' "$SERVER_NAME" | grep -Eq '^[0-9.]+$'; then
    ALT_NAMES="DNS.1 = localhost
IP.1 = 127.0.0.1
IP.2 = $SERVER_NAME"
  else
    ALT_NAMES="DNS.1 = localhost
DNS.2 = $SERVER_NAME
IP.1 = 127.0.0.1"
  fi
  if [ -n "$SERVER_IP" ] && [ "$SERVER_IP" != "$SERVER_NAME" ]; then
    ALT_NAMES="$ALT_NAMES
IP.3 = $SERVER_IP"
  fi
  (
    umask 077
    cat > "$CONF_DIR/tls/openssl.cnf" <<EOF
[req]
prompt = no
distinguished_name = dn
x509_extensions = v3
[dn]
CN = $SERVER_NAME
O = Prisma
[v3]
subjectAltName = @alt_names
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
[alt_names]
$ALT_NAMES
EOF
  )
  if ! openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 3650 \
    -keyout "$CONF_DIR/tls/prisma.key" \
    -out "$CONF_DIR/tls/prisma.crt" \
    -config "$CONF_DIR/tls/openssl.cnf" >/dev/null 2>&1; then
    rm -f "$CONF_DIR/tls/openssl.cnf"
    die "生成自签名证书失败"
  fi
  rm -f "$CONF_DIR/tls/openssl.cnf"
fi
chmod 644 "$CONF_DIR/tls/prisma.crt"
chmod 600 "$CONF_DIR/tls/prisma.key"

TLS_ARGS="--tls-cert $CONF_DIR/tls/prisma.crt --tls-key $CONF_DIR/tls/prisma.key"
ORIGIN="https://$SERVER_NAME:$PORT"

write_script() {
  destination=$1
  shift
  cat > "$destination"
  chmod 700 "$destination"
}

write_script "$BIN_DIR/prisma-start" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
APP_DIR="@APP_DIR@"
DATA_DIR="@DATA_DIR@"
CONF_DIR="@CONF_DIR@"
RUN_DIR="@RUN_DIR@"
LOG_DIR="@LOG_DIR@"
PYTHON="@PYTHON@"
HOST="@HOST@"
PORT="@PORT@"
SESSION_HOURS="@SESSION_HOURS@"
TLS_ARGS="@TLS_ARGS@"
ORIGIN="@ORIGIN@"
PID_FILE="$RUN_DIR/prisma.pid"

mkdir -p "$RUN_DIR" "$LOG_DIR"
if [ -f "$PID_FILE" ]; then
  PID=$(cat "$PID_FILE" 2>/dev/null || true)
  if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    echo "Prisma 已在运行，PID $PID"
    exit 0
  fi
  rm -f "$PID_FILE"
fi
if [ -f "$CONF_DIR/prisma.env" ]; then
  set -a
  . "$CONF_DIR/prisma.env"
  set +a
fi
export PYTHONHOME="$APP_DIR/python-runtime"
export PYTHONPATH="$APP_DIR/resources/app"
export PYTHONNOUSERSITE=1
export PYTHONUTF8=1
umask 0027
cd "$APP_DIR/resources/app"
nohup "$PYTHON" -s -m api.server \
  --host "$HOST" --port "$PORT" --multiuser \
  --db "$DATA_DIR/prisma_users.db" --admin-user "@ADMIN_USER@" \
  --session-hours "$SESSION_HOURS" \
  --cookie-secure $TLS_ARGS --allowed-origin "$ORIGIN" \
  >> "$LOG_DIR/server.log" 2>&1 < /dev/null &
PID=$!
echo "$PID" > "$PID_FILE"
sleep 1
if ! kill -0 "$PID" 2>/dev/null; then
  echo "启动失败，最近日志：" >&2
  tail -n 50 "$LOG_DIR/server.log" >&2 || true
  rm -f "$PID_FILE"
  exit 1
fi
echo "Prisma 已启动，PID $PID"
echo "访问：$ORIGIN/"
echo "日志：$LOG_DIR/server.log"
EOF

write_script "$BIN_DIR/prisma-stop" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
RUN_DIR="@RUN_DIR@"
PID_FILE="$RUN_DIR/prisma.pid"
if [ ! -f "$PID_FILE" ]; then
  echo "Prisma 未运行"
  exit 0
fi
PID=$(cat "$PID_FILE" 2>/dev/null || true)
if [ -z "$PID" ] || ! kill -0 "$PID" 2>/dev/null; then
  echo "进程不存在，清理 PID 文件"
  rm -f "$PID_FILE"
  exit 0
fi
if command -v ps >/dev/null 2>&1 && ! ps -p "$PID" -o args= | grep -q 'api.server'; then
  echo "PID $PID 不是 Prisma 进程，拒绝结束" >&2
  rm -f "$PID_FILE"
  exit 1
fi
kill "$PID" 2>/dev/null || true
for _ in $(seq 1 20); do
  if ! kill -0 "$PID" 2>/dev/null; then
    break
  fi
  sleep 0.5
done
if kill -0 "$PID" 2>/dev/null; then
  kill -9 "$PID" 2>/dev/null || true
fi
rm -f "$PID_FILE"
echo "Prisma 已停止"
EOF

write_script "$BIN_DIR/prisma-status" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
RUN_DIR="@RUN_DIR@"
PID_FILE="$RUN_DIR/prisma.pid"
PORT="@PORT@"
PYTHON="@PYTHON@"
if [ ! -f "$PID_FILE" ]; then
  echo "Prisma 未运行"
  exit 1
fi
PID=$(cat "$PID_FILE" 2>/dev/null || true)
if [ -z "$PID" ] || ! kill -0 "$PID" 2>/dev/null; then
  echo "Prisma 未运行（PID 文件已过期）"
  exit 1
fi
echo "Prisma 运行中，PID $PID"
"$PYTHON" -s - "$PORT" <<'PY'
import json
import ssl
import sys
import urllib.request

port = sys.argv[1]
url = f"https://127.0.0.1:{port}/api/auth/health"
context = ssl._create_unverified_context()
with urllib.request.urlopen(url, context=context, timeout=3) as response:
    print(json.loads(response.read().decode("utf-8")))
PY
EOF

write_script "$BIN_DIR/prisma-logs" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
LOG_DIR="@LOG_DIR@"
tail -n 200 -f "$LOG_DIR/server.log"
EOF

write_script "$BIN_DIR/prisma-restart" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
BIN_DIR="@BIN_DIR@"
"$BIN_DIR/prisma-stop" || true
sleep 1
exec "$BIN_DIR/prisma-start"
EOF

for script in prisma-start prisma-stop prisma-status prisma-logs prisma-restart; do
  sed -i \
    -e "s|@APP_DIR@|$APP_DIR|g" \
    -e "s|@DATA_DIR@|$DATA_DIR|g" \
    -e "s|@CONF_DIR@|$CONF_DIR|g" \
    -e "s|@RUN_DIR@|$RUN_DIR|g" \
    -e "s|@LOG_DIR@|$LOG_DIR|g" \
    -e "s|@BIN_DIR@|$BIN_DIR|g" \
    -e "s|@PYTHON@|$APP_DIR/python-runtime/bin/python3|g" \
    -e "s|@HOST@|$HOST|g" \
    -e "s|@PORT@|$PORT|g" \
    -e "s|@SESSION_HOURS@|$SESSION_HOURS|g" \
    -e "s|@ADMIN_USER@|$ADMIN_USER|g" \
    -e "s|@TLS_ARGS@|$TLS_ARGS|g" \
    -e "s|@ORIGIN@|$ORIGIN|g" \
    "$BIN_DIR/$script"
done

if [ "$MODE" = "auto" ]; then
  if command -v systemctl >/dev/null 2>&1 && \
      systemctl --user show-environment >/dev/null 2>&1; then
    MODE=systemd
  else
    MODE=nohup
  fi
fi

USER_UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
USER_UNIT="$USER_UNIT_DIR/prisma.service"

if [ "$MODE" = "systemd" ]; then
  log "安装 systemd 用户服务"
  mkdir -p "$USER_UNIT_DIR"
  sed \
    -e "s|@APP_DIR@|$APP_DIR|g" \
    -e "s|@DATA_DIR@|$DATA_DIR|g" \
    -e "s|@CONF_DIR@|$CONF_DIR|g" \
    -e "s|@PYTHON@|$APP_DIR/python-runtime/bin/python3|g" \
    -e "s|@HOST@|$HOST|g" \
    -e "s|@PORT@|$PORT|g" \
    -e "s|@SESSION_HOURS@|$SESSION_HOURS|g" \
    -e "s|@ADMIN_USER@|$ADMIN_USER|g" \
    -e "s|@TLS_ARGS@|$TLS_ARGS|g" \
    -e "s|@ORIGIN@|$ORIGIN|g" \
    "$PKG_DIR/prisma-multiuser-user.service" > "$USER_UNIT"
  chmod 644 "$USER_UNIT"
  if ! systemctl --user daemon-reload; then
    warn "systemd 用户服务不可用，改用 nohup"
    MODE=nohup
  elif [ "$START_NOW" = "1" ] && ! systemctl --user enable prisma.service; then
    warn "无法启用 systemd 用户服务，改用 nohup"
    MODE=nohup
  elif [ "$START_NOW" = "1" ] && ! systemctl --user restart prisma.service; then
    warn "systemd 用户服务启动失败，改用 nohup"
    systemctl --user disable prisma.service >/dev/null 2>&1 || true
    MODE=nohup
  fi
  if [ "$MODE" = "systemd" ] && [ "$START_NOW" = "1" ]; then
    LINGER=$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null | cut -d= -f2 || true)
    if [ "$LINGER" != "yes" ]; then
      loginctl enable-linger "$(id -un)" >/dev/null 2>&1 || true
      LINGER=$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null | cut -d= -f2 || true)
      if [ "$LINGER" != "yes" ]; then
        warn "退出登录后用户服务可能停止。请让管理员执行：sudo loginctl enable-linger $(id -un)，或改用 --mode nohup"
      fi
    fi
  fi
fi

if [ "$MODE" = "nohup" ]; then
  if command -v systemctl >/dev/null 2>&1 && \
      systemctl --user cat prisma.service >/dev/null 2>&1; then
    systemctl --user stop prisma.service >/dev/null 2>&1 || true
    systemctl --user disable prisma.service >/dev/null 2>&1 || true
  fi
  rm -f "$USER_UNIT"
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  if [ "$START_NOW" = "1" ]; then
    "$BIN_DIR/prisma-start"
  fi
fi

cat > "$INSTALL_CONF" <<EOF
PRISMA_HOME='$PRISMA_HOME'
MODE='$MODE'
HOST='$HOST'
PORT='$PORT'
SERVER_NAME='$SERVER_NAME'
ADMIN_USER='$ADMIN_USER'
SESSION_HOURS='$SESSION_HOURS'
TLS_CERT='$TLS_CERT'
TLS_KEY='$TLS_KEY'
EOF
chmod 600 "$INSTALL_CONF"

if [ "$START_NOW" = "1" ]; then
  log "等待服务就绪"
  READY=0
  for _ in $(seq 1 30); do
    if "$APP_DIR/python-runtime/bin/python3" -s - "$PORT" <<'PY' >/dev/null 2>&1
import ssl
import sys
import urllib.request

port = sys.argv[1]
url = f"https://127.0.0.1:{port}/api/auth/health"
context = ssl._create_unverified_context()
with urllib.request.urlopen(url, context=context, timeout=2) as response:
    if response.status != 200:
        raise SystemExit(1)
PY
    then
      READY=1
      break
    fi
    sleep 1
  done
  if [ "$READY" != "1" ]; then
    echo "服务未能在 30 秒内启动。" >&2
    if [ "$MODE" = "systemd" ]; then
      systemctl --user status prisma.service --no-pager || true
      journalctl --user -u prisma.service -n 80 --no-pager || true
    else
      tail -n 80 "$LOG_DIR/server.log" || true
    fi
    die "请根据上面的日志排查"
  fi
fi

echo
echo "============================================================"
echo " Prisma 集中式多用户服务（普通用户模式）"
echo "============================================================"
echo " 访问地址 : $ORIGIN/"
echo " 管理员   : $ADMIN_USER"
if [ "$FIRST_RUN" = "1" ]; then
  echo " 初始密码 : $(sed -n "s/^PRISMA_ADMIN_PASSWORD='\\(.*\\)'$/\\1/p" "$CONF_DIR/prisma.env")"
  echo "            （仅在首次安装时显示，登录后请立即修改）"
else
  echo " 管理员密码未修改；如需重置，请登录后在“用户与权限”页面操作。"
fi
echo " 程序目录 : $APP_DIR"
echo " 数据目录 : $DATA_DIR"
echo " 配置目录 : $CONF_DIR"
echo " 启动方式 : $MODE"
if [ "$MODE" = "systemd" ]; then
  echo " 服务管理 : systemctl --user status|restart|stop prisma"
  echo " 服务日志 : journalctl --user -u prisma -f"
else
  echo " 启动脚本 : $BIN_DIR/prisma-start"
  echo " 停止脚本 : $BIN_DIR/prisma-stop"
  echo " 状态脚本 : $BIN_DIR/prisma-status"
  echo " 日志脚本 : $BIN_DIR/prisma-logs"
fi
echo "============================================================"
echo
if [ "$HOST" = "127.0.0.1" ]; then
  echo "当前只监听 127.0.0.1，其他电脑需要通过 SSH 隧道访问："
  echo "  ssh -L $PORT:127.0.0.1:$PORT $(id -un)@$SERVER_NAME"
  echo "  然后在本机打开 https://localhost:$PORT/"
else
  echo "如果局域网用户打不开，请联系管理员在防火墙放行 TCP $PORT；"
  echo "也可以改用 SSH 隧道，无需修改防火墙："
  echo "  ssh -L $PORT:127.0.0.1:$PORT $(id -un)@$SERVER_NAME"
  echo "  然后在本机打开 https://localhost:$PORT/"
fi
echo
echo "提示：只需要当前这一个普通账号运行服务；其他同事用浏览器登录，"
echo "     不需要服务器账号，也不需要 root 权限。"
