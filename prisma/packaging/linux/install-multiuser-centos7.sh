#!/usr/bin/env bash
set -euo pipefail

APP_USER=${PRISMA_APP_USER:-prisma}
APP_GROUP=${PRISMA_APP_GROUP:-prisma}
APP_DIR=${PRISMA_APP_DIR:-/opt/prisma}
DATA_DIR=${PRISMA_DATA_DIR:-/var/lib/prisma}
CONF_DIR=${PRISMA_CONF_DIR:-/etc/prisma}
UNIT_FILE=/etc/systemd/system/prisma.service
SESSION_HOURS=${PRISMA_SESSION_HOURS:-12}

MODE=direct
PKG_DIR=""
SERVER_NAME=""
PUBLIC_PORT=18443
BACKEND_PORT=18080
ADMIN_USER=admin
ADMIN_PASSWORD=""
TLS_CERT=""
TLS_KEY=""
CONFIGURE_FIREWALL=1

INSTALL_CONF="$CONF_DIR/install.conf"
if [ -f "$INSTALL_CONF" ]; then
  # shellcheck disable=SC1090
  . "$INSTALL_CONF"
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PKG_DIR=$SCRIPT_DIR

usage() {
  cat <<'EOF'
Prisma CentOS 7.9 集中式多用户服务安装器

用法：
  sudo ./install-multiuser-centos7.sh [选项]

常用选项：
  --package-dir DIR       解压后的离线包目录（默认：脚本所在目录）
  --mode direct|nginx     direct=内置 HTTPS（默认，端口 18443）
                          nginx=后端仅监听 127.0.0.1，由 Nginx 提供 443
  --server-name NAME      访问域名或 IP（默认：hostname -f）
  --port PORT             direct 模式的 HTTPS 端口（默认 18443）
  --backend-port PORT     nginx 模式的后端端口（默认 18080）
  --admin-user NAME       初始管理员用户名（默认 admin）
  --admin-password PASS   初始管理员密码；不填则自动生成
  --session-hours HOURS   登录有效期（默认 12）
  --tls-cert FILE         自定义证书；不填则自动生成自签名证书
  --tls-key FILE          自定义私钥
  --no-firewall           不修改 firewalld
  -h, --help              显示本帮助

示例：
  sudo ./install-multiuser-centos7.sh --server-name prisma.example.com
  sudo ./install-multiuser-centos7.sh --mode nginx --server-name prisma.example.com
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
    --mode)
      [ "$#" -ge 2 ] || die "--mode 缺少参数"
      MODE=$2
      shift 2
      ;;
    --server-name)
      [ "$#" -ge 2 ] || die "--server-name 缺少参数"
      SERVER_NAME=$2
      shift 2
      ;;
    --port)
      [ "$#" -ge 2 ] || die "--port 缺少参数"
      PUBLIC_PORT=$2
      shift 2
      ;;
    --backend-port)
      [ "$#" -ge 2 ] || die "--backend-port 缺少参数"
      BACKEND_PORT=$2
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
    --no-firewall)
      CONFIGURE_FIREWALL=0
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

[ "$(id -u)" -eq 0 ] || die "请使用 root 或 sudo 运行本脚本"
[ "$(uname -s)" = "Linux" ] || die "本脚本只能在 Linux 上运行"
[ "$(uname -m)" = "x86_64" ] || die "仅支持 x86_64"
command -v systemctl >/dev/null 2>&1 || die "系统缺少 systemd"
command -v tar >/dev/null 2>&1 || die "系统缺少 tar"

case "$MODE" in
  direct|nginx) ;;
  *) die "--mode 只能是 direct 或 nginx" ;;
esac

[[ "$PUBLIC_PORT" =~ ^[0-9]+$ ]] || die "--port 必须是数字"
[[ "$BACKEND_PORT" =~ ^[0-9]+$ ]] || die "--backend-port 必须是数字"
[[ "$SESSION_HOURS" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "--session-hours 必须是数字"
[ "$PUBLIC_PORT" -ge 1 ] && [ "$PUBLIC_PORT" -le 65535 ] || \
  die "--port 必须在 1-65535 之间"
[ "$BACKEND_PORT" -ge 1 ] && [ "$BACKEND_PORT" -le 65535 ] || \
  die "--backend-port 必须在 1-65535 之间"
if [ "$MODE" = "direct" ] && [ "$PUBLIC_PORT" -lt 1024 ]; then
  die "direct 模式请使用 1024 以上的端口（默认 18443）；需要 443 请改用 --mode nginx"
fi
if [ "$MODE" = "nginx" ] && [ "$BACKEND_PORT" -lt 1024 ]; then
  die "nginx 模式的后端端口必须大于 1024（默认 18080）"
fi
printf '%s' "$ADMIN_USER" | grep -Eq '^[A-Za-z0-9_.-]{3,32}$' || \
  die "--admin-user 只能包含字母、数字、点、下划线和连字符，长度 3-32"

if [ -f /etc/redhat-release ]; then
  log "系统版本：$(cat /etc/redhat-release)"
  grep -q 'release 7' /etc/redhat-release || \
    warn "本脚本针对 CentOS/RHEL 7，当前版本可能不受支持"
fi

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
[ -f "$PKG_DIR/prisma-multiuser.service" ] || \
  die "缺少 prisma-multiuser.service"

PYTHON="$PKG_DIR/python-runtime/bin/python3"
"$PYTHON" -s -c 'import sys; print(sys.version.split()[0])' >/dev/null 2>&1 || \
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

if [ -n "$ADMIN_PASSWORD" ]; then
  [ "${#ADMIN_PASSWORD}" -ge 8 ] || die "管理员密码至少 8 位"
  printf '%s' "$ADMIN_PASSWORD" | grep -Eq '^[A-Za-z0-9._@%+=-]+$' || \
    die "管理员密码只能包含字母、数字和 . _ @ % + = -"
fi

if [ "$MODE" = "nginx" ]; then
  command -v nginx >/dev/null 2>&1 || \
    die "未安装 nginx。请先安装 nginx，或改用 --mode direct"
fi

if ! id -u "$APP_USER" >/dev/null 2>&1; then
  log "创建系统用户 $APP_USER"
  useradd --system --home-dir "$DATA_DIR" --shell /sbin/nologin "$APP_USER"
fi
APP_GROUP=$(id -gn "$APP_USER")

log "创建目录"
mkdir -p "$APP_DIR" "$DATA_DIR" "$CONF_DIR" /var/backups/prisma
chmod 750 "$DATA_DIR" "$CONF_DIR" /var/backups/prisma
chown root:"$APP_GROUP" "$CONF_DIR"

if systemctl is-active --quiet prisma 2>/dev/null; then
  log "停止正在运行的 prisma.service"
  systemctl stop prisma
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
mkdir -p /usr/local/sbin
install -m 755 "$PKG_DIR/uninstall-multiuser-centos7.sh" \
  /usr/local/sbin/prisma-uninstall-multiuser

log "把可变数据迁移到 $DATA_DIR"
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

chown -R "$APP_USER:$APP_GROUP" "$APP_DIR" "$DATA_DIR"
chmod 750 "$APP_DIR"

FIRST_RUN=0
if [ ! -f "$DATA_DIR/prisma_users.db" ]; then
  FIRST_RUN=1
fi

if [ -z "$ADMIN_PASSWORD" ] && [ ! -f "$CONF_DIR/prisma.env" ]; then
  ADMIN_PASSWORD=$("$PYTHON" -s - <<'PY'
import secrets
import string

alphabet = string.ascii_letters + string.digits
print("".join(secrets.choice(alphabet) for _ in range(20)))
PY
)
fi

if [ -n "$ADMIN_PASSWORD" ]; then
  umask 077
  printf "PRISMA_ADMIN_PASSWORD='%s'\n" "$ADMIN_PASSWORD" > "$CONF_DIR/prisma.env"
  chown root:root "$CONF_DIR/prisma.env"
  chmod 600 "$CONF_DIR/prisma.env"
else
  [ -f "$CONF_DIR/prisma.env" ] || die "无法创建管理员密码文件"
fi

TLS_ARGS=""
BIND_HOST=127.0.0.1
PORT=$BACKEND_PORT
if [ "$MODE" = "direct" ]; then
  BIND_HOST=0.0.0.0
  PORT=$PUBLIC_PORT
fi

mkdir -p "$CONF_DIR/tls"
chown root:"$APP_GROUP" "$CONF_DIR/tls"
chmod 750 "$CONF_DIR/tls"
if [ -n "$TLS_CERT" ] || [ -n "$TLS_KEY" ]; then
  [ -n "$TLS_CERT" ] && [ -n "$TLS_KEY" ] || \
    die "--tls-cert 与 --tls-key 必须同时提供"
  if [ -f "$TLS_CERT" ] && [ -f "$TLS_KEY" ]; then
    install -m 644 "$TLS_CERT" "$CONF_DIR/tls/prisma.crt"
    install -m 600 "$TLS_KEY" "$CONF_DIR/tls/prisma.key"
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
  if ! openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 3650 \
    -keyout "$CONF_DIR/tls/prisma.key" \
    -out "$CONF_DIR/tls/prisma.crt" \
    -config "$CONF_DIR/tls/openssl.cnf" >/dev/null 2>&1; then
    rm -f "$CONF_DIR/tls/openssl.cnf"
    die "生成自签名证书失败"
  fi
  rm -f "$CONF_DIR/tls/openssl.cnf"
fi
chown root:"$APP_GROUP" "$CONF_DIR/tls/prisma.key"
chmod 640 "$CONF_DIR/tls/prisma.key"
chmod 644 "$CONF_DIR/tls/prisma.crt"
if [ "$MODE" = "direct" ]; then
  TLS_ARGS="--tls-cert $CONF_DIR/tls/prisma.crt --tls-key $CONF_DIR/tls/prisma.key"
fi

if [ "$MODE" = "direct" ]; then
  if [ "$PUBLIC_PORT" = "443" ]; then
    ORIGIN="https://$SERVER_NAME"
  else
    ORIGIN="https://$SERVER_NAME:$PUBLIC_PORT"
  fi
else
  ORIGIN="https://$SERVER_NAME"
fi

umask 077
cat > "$INSTALL_CONF" <<EOF
MODE='$MODE'
SERVER_NAME='$SERVER_NAME'
PUBLIC_PORT='$PUBLIC_PORT'
BACKEND_PORT='$BACKEND_PORT'
ADMIN_USER='$ADMIN_USER'
SESSION_HOURS='$SESSION_HOURS'
CONFIGURE_FIREWALL='$CONFIGURE_FIREWALL'
TLS_CERT='$TLS_CERT'
TLS_KEY='$TLS_KEY'
EOF
chown root:root "$INSTALL_CONF"
chmod 600 "$INSTALL_CONF"

log "写入 systemd 服务"
sed \
  -e "s|@APP_USER@|$APP_USER|g" \
  -e "s|@APP_GROUP@|$APP_GROUP|g" \
  -e "s|@APP_DIR@|$APP_DIR|g" \
  -e "s|@DATA_DIR@|$DATA_DIR|g" \
  -e "s|@CONF_DIR@|$CONF_DIR|g" \
  -e "s|@PYTHON@|$APP_DIR/python-runtime/bin/python3|g" \
  -e "s|@BIND_HOST@|$BIND_HOST|g" \
  -e "s|@PORT@|$PORT|g" \
  -e "s|@SESSION_HOURS@|$SESSION_HOURS|g" \
  -e "s|@ADMIN_USER@|$ADMIN_USER|g" \
  -e "s|@TLS_ARGS@|$TLS_ARGS|g" \
  -e "s|@ORIGIN@|$ORIGIN|g" \
  "$PKG_DIR/prisma-multiuser.service" > "$UNIT_FILE"
chmod 644 "$UNIT_FILE"

systemctl daemon-reload
systemctl enable prisma >/dev/null
if ! systemctl restart prisma; then
  systemctl status prisma --no-pager || true
  journalctl -u prisma -n 80 --no-pager || true
  die "prisma.service 启动失败"
fi

log "等待服务就绪"
READY=0
for _ in $(seq 1 30); do
  if "$PYTHON" -s - "$MODE" "$PUBLIC_PORT" "$BACKEND_PORT" <<'PY' >/dev/null 2>&1
import ssl
import sys
import urllib.request

mode, public_port, backend_port = sys.argv[1], sys.argv[2], sys.argv[3]
if mode == "direct":
    url = f"https://127.0.0.1:{public_port}/api/auth/health"
    context = ssl._create_unverified_context()
else:
    url = f"http://127.0.0.1:{backend_port}/api/auth/health"
    context = None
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
  systemctl status prisma --no-pager || true
  journalctl -u prisma -n 80 --no-pager || true
  die "服务未能在 30 秒内启动，请根据上面的日志排查"
fi

if [ "$MODE" = "nginx" ]; then
  log "配置 Nginx 反向代理"
  NGINX_CONF=/etc/nginx/conf.d/prisma.conf
  mkdir -p /etc/nginx/conf.d
  sed \
    -e "s|@SERVER_NAME@|$SERVER_NAME|g" \
    -e "s|@TLS_CERT@|$CONF_DIR/tls/prisma.crt|g" \
    -e "s|@TLS_KEY@|$CONF_DIR/tls/prisma.key|g" \
    -e "s|@BACKEND_PORT@|$BACKEND_PORT|g" \
    "$PKG_DIR/prisma-nginx.conf" > "$NGINX_CONF"
  chmod 644 "$NGINX_CONF"
  if ! nginx -t; then
    rm -f "$NGINX_CONF"
    die "Nginx 配置检查失败，已移除 $NGINX_CONF"
  fi
  systemctl enable nginx >/dev/null
  systemctl restart nginx
fi

if command -v getenforce >/dev/null 2>&1 && [ "$(getenforce 2>/dev/null || true)" = "Enforcing" ]; then
  if [ "$MODE" = "nginx" ] && command -v setsebool >/dev/null 2>&1; then
    log "允许 Nginx 连接本地后端"
    setsebool -P httpd_can_network_connect 1 || \
      warn "设置 SELinux 布尔值失败，如出现 502 请手动执行 setsebool -P httpd_can_network_connect 1"
    systemctl restart nginx
  fi
fi

if [ "$CONFIGURE_FIREWALL" = "1" ] && command -v firewall-cmd >/dev/null 2>&1; then
  if firewall-cmd --state >/dev/null 2>&1; then
    log "更新 firewalld 规则"
    if [ "$MODE" = "direct" ]; then
      firewall-cmd --permanent --add-port="$PUBLIC_PORT/tcp" >/dev/null
    else
      firewall-cmd --permanent --add-service=http >/dev/null
      firewall-cmd --permanent --add-service=https >/dev/null
    fi
    firewall-cmd --reload >/dev/null
  else
    warn "firewalld 未运行，未修改防火墙规则"
  fi
fi

if [ "$MODE" = "direct" ]; then
  ACCESS_URL=$ORIGIN
else
  ACCESS_URL=$ORIGIN
fi

echo
echo "============================================================"
echo " Prisma 集中式多用户服务已启动"
echo "============================================================"
echo " 访问地址 : $ACCESS_URL/"
echo " 管理员   : $ADMIN_USER"
if [ "$FIRST_RUN" = "1" ]; then
  echo " 初始密码 : $(sed -n "s/^PRISMA_ADMIN_PASSWORD='\\(.*\\)'$/\\1/p" "$CONF_DIR/prisma.env")"
  echo "            （仅在首次安装时显示，登录后请立即修改）"
else
  echo " 管理员密码未修改；如需重置，请登录后在“用户与权限”页面操作。"
fi
echo " 程序目录 : $APP_DIR"
echo " 数据目录 : $DATA_DIR"
echo " 配置文件 : $CONF_DIR"
echo " 服务管理 : systemctl status prisma / journalctl -u prisma -f"
echo " 卸载入口 : /usr/local/sbin/prisma-uninstall-multiuser"
if [ "$MODE" = "nginx" ]; then
  echo " Nginx    : /etc/nginx/conf.d/prisma.conf（对外 443）"
fi
echo "============================================================"
echo
echo "首次登录后请："
echo "  1. 在右上角修改管理员密码。"
echo "  2. 在“用户与权限”中创建普通用户。"
echo "  3. 为项目添加 owner/editor/viewer 成员。"
