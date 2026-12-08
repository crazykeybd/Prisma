# Prisma 集中式多用户服务：CentOS 7.9 部署手册

本文把 Prisma 从“单机桌面版”部署为“集中式多用户服务”：

- 所有用户通过浏览器访问同一台 CentOS 7.9 服务器。
- 项目、剧本、输入卡、结果、日志和账号集中保存。
- 多人可以同时查看同一个项目；修改按项目串行写入，并用修订号检测冲突。
- 测试任务在服务器上统一排队执行，避免多个求解器争抢 CPU 和许可证。

桌面版行为不变。多用户能力只在后端以 `--multiuser` 启动时生效。

> 如果服务器账号没有 `root` 权限、也不能使用 `sudo`，请不要使用本文的系统级安装方式，
> 改用离线包中的 `install-multiuser-user-centos7.sh`，并参考
> `docs/集中式多用户-CentOS7.9-普通用户安装.md`。

## 1. 先回答：能不能多人同时操作、同时读取

可以，但要区分“读取”和“写入”：

| 场景 | 行为 |
| --- | --- |
| 多人同时打开同一项目、查看剧本/输入卡/结果/报告 | 可以，完全并发 |
| 多人同时修改不同项目 | 可以，不同项目互不阻塞 |
| 多人同时修改同一项目 | 服务器按项目串行写入，不会写出半个文件 |
| 两个人基于同一旧版本保存 | 后提交者收到 `409 revision_conflict`，提示刷新后再保存，不会静默覆盖 |
| 多人同时点击“运行测试” | 全服务器串行，同一时间只运行一个测试任务 |
| 多人同时编辑同一个 Excel 单元格并实时合并 | 不支持，不是 Google Docs 式协同 |

因此当前实现适合“共享项目 + 分工编辑 + 冲突提示”的集中式使用方式。
如果后续确实需要单元格级实时协同，需要引入 OT/CRDT 或在线表格引擎，属于另一套改造。

## 2. 部署架构

默认采用“单进程后端 + 内置 HTTPS”，不依赖 Nginx：

```text
浏览器
  │  https://服务器:18443
  ▼
Prisma 后端（systemd，用户 prisma）
  ├─ 页面与 API
  ├─ 账号库 /var/lib/prisma/prisma_users.db
  └─ 项目文件 /var/lib/prisma/projects/<项目>/
```

也可以改用 Nginx 在 443 终止 TLS：

```text
浏览器 ── https://域名:443 ── Nginx ── http://127.0.0.1:18080 ── Prisma 后端
```

无论哪种方式，都只启动一个 Prisma API 进程。不要用多个进程或多个容器同时挂载同一批项目目录。

## 3. 服务器要求

- CentOS 7.9 x86_64（7.9.2009 验证通过）。
- 建议至少 2 核 CPU、4 GB 内存；实际取决于求解器和同时运行的任务数。
- 磁盘空间按项目、输入卡、报告和软件库体积预留。
- 服务器可以完全离线；服务端模式不需要 X11、不需要 Electron 图形库。
- 安装包自带 Python 3.8 运行时和 Python 依赖，不需要系统 Python，也不需要 `pip install`。

检查系统：

```bash
cat /etc/centos-release
uname -m
getenforce
systemctl --version | head -n 1
df -h /opt /var
```

## 4. 校验并解压离线包

把以下文件上传到服务器同一目录：

```text
Prisma-Linux-x64-0.1.0-offline.tar.gz
Prisma-Linux-x64-0.1.0-offline.tar.gz.sha256
```

校验：

```bash
sha256sum -c Prisma-Linux-x64-0.1.0-offline.tar.gz.sha256
```

输出应包含：

```text
Prisma-Linux-x64-0.1.0-offline.tar.gz: OK
```

解压到 `/opt`：

```bash
sudo tar -xzf Prisma-Linux-x64-0.1.0-offline.tar.gz -C /opt
cd /opt/Prisma-Linux-x64-0.1.0-offline
```

不要解压到挂载了 `noexec` 的 `/tmp`，否则内置 Python 无法执行。

## 5. 一键安装（推荐：内置 HTTPS）

```bash
cd /opt/Prisma-Linux-x64-0.1.0-offline
sudo ./install-multiuser-centos7.sh --server-name prisma.example.com
```

如果服务器没有域名，也可以直接使用内网 IP：

```bash
sudo ./install-multiuser-centos7.sh --server-name 192.168.10.20
```

安装器会完成：

1. 创建系统用户 `prisma`（不可登录）。
2. 把程序和内置 Python 3.8 复制到 `/opt/prisma`。
3. 创建 `/var/lib/prisma`，把项目、账号、日志、软件库等可变数据放到这里。
4. 生成自签名 HTTPS 证书到 `/etc/prisma/tls`。
5. 创建 `/etc/prisma/prisma.env`，保存首次管理员密码（权限 `600`）。
6. 安装并启动 `prisma.service`。
7. 开放 firewalld 端口（默认 `18443/tcp`）。
8. 等待健康检查通过，并打印访问地址和初始密码。
9. 安装卸载入口 `/usr/local/sbin/prisma-uninstall-multiuser`。

默认访问地址：

```text
https://prisma.example.com:18443/
```

自签名证书首次访问会出现浏览器警告，确认地址无误后继续即可。
生产环境建议换成公司 CA 或正式证书，见第 9 节。

### 常用安装参数

```bash
sudo ./install-multiuser-centos7.sh \
  --server-name prisma.example.com \
  --port 18443 \
  --admin-user admin \
  --session-hours 12
```

| 参数 | 说明 |
| --- | --- |
| `--mode direct` | 默认，后端直接提供 HTTPS |
| `--mode nginx` | 后端只监听 `127.0.0.1:18080`，由 Nginx 提供 443 |
| `--server-name NAME` | 访问域名或 IP，影响证书和同源校验 |
| `--port PORT` | direct 模式对外 HTTPS 端口，默认 `18443`，必须大于 1024 |
| `--backend-port PORT` | nginx 模式后端端口，默认 `18080` |
| `--admin-user NAME` | 初始管理员用户名，默认 `admin` |
| `--admin-password PASS` | 指定初始密码；不填则自动生成 |
| `--session-hours HOURS` | 登录有效期，默认 12 小时 |
| `--tls-cert FILE` / `--tls-key FILE` | 使用自定义证书 |
| `--no-firewall` | 不修改 firewalld |

管理员密码只允许字母、数字和 `. _ @ % + = -`，至少 8 位。
账号库已存在时，`--admin-password` 不会修改现有管理员密码；请在登录后的
“用户与权限”页面重置。

安装参数会保存在 `/etc/prisma/install.conf`，升级时再次执行安装器会自动沿用；
命令行参数仍然优先。

## 6. 首次登录

安装器最后会输出：

```text
访问地址 : https://prisma.example.com:18443/
管理员   : admin
初始密码 : xxxxxxxxxxxxxxxxxxxx
```

如果密码没有抄下来，可以在服务器上查看：

```bash
sudo cat /etc/prisma/prisma.env
```

登录后请立即在右上角修改密码。然后：

1. 进入“用户与权限”（`/admin`）创建普通用户。
2. 新建项目，创建者自动成为 `owner`。
3. 在管理员页面把其他用户加入项目，设置 `editor` 或 `viewer`。
4. 普通用户登录后只能看到自己参与的项目。

角色权限：

| 角色 | 查看 | 编辑 | 运行测试 | 管理成员 | 删除项目 |
| --- | --- | --- | --- | --- | --- |
| `viewer` | 是 | 否 | 否 | 否 | 否 |
| `editor` | 是 | 是 | 是 | 否 | 否 |
| `owner` | 是 | 是 | 是 | 是 | 是 |
| 系统管理员 | 全部项目 | 全部项目 | 全部项目 | 全部项目 | 全部项目 |

## 7. 目录与数据

```text
/opt/prisma                         程序文件（升级时覆盖）
/opt/prisma/python-runtime          内置 Python 3.8
/opt/prisma/resources/app           应用代码和页面
/var/lib/prisma/prisma_users.db     账号、会话、成员关系、审计
/var/lib/prisma/projects            所有项目
/var/lib/prisma/software-library    共享软件库
/var/lib/prisma/{data,config,log,inputs,test_cases,exports,skills}
/etc/prisma/prisma.env              首次管理员密码（600）
/etc/prisma/install.conf            安装参数（600）
/etc/prisma/tls                     HTTPS 证书
/var/backups/prisma                 建议的备份目录
```

`/opt/prisma/resources/app` 下的可变目录都是指向 `/var/lib/prisma` 的符号链接。
升级程序时不会覆盖项目数据。

## 8. systemd 运维

```bash
sudo systemctl status prisma
sudo systemctl restart prisma
sudo systemctl stop prisma
sudo journalctl -u prisma -f
sudo journalctl -u prisma -n 200 --no-pager
```

查看端口：

```bash
sudo ss -lntp | grep -E '18443|18080'
```

健康检查：

```bash
curl -k https://127.0.0.1:18443/api/auth/health
```

正常返回示例：

```json
{"ok": true, "multiuser": true, "server_time": "..."}
```

## 9. 证书与 Nginx 443

### 9.1 替换为正式证书（direct 模式）

```bash
sudo install -m 644 /path/to/fullchain.pem /etc/prisma/tls/prisma.crt
sudo install -m 640 /path/to/privkey.pem /etc/prisma/tls/prisma.key
sudo chown root:prisma /etc/prisma/tls/prisma.key
sudo systemctl restart prisma
```

证书的 SAN 必须包含用户实际访问的域名或 IP，否则浏览器会继续报警。
如果更换了 `--server-name`，自签名证书不会自动覆盖新名称；请先删除旧证书再执行安装器：

```bash
sudo rm -rf /etc/prisma/tls
sudo ./install-multiuser-centos7.sh --server-name 新域名或IP
```

### 9.2 使用 Nginx 监听 443

先安装 Nginx。在线环境：

```bash
sudo yum install -y epel-release
sudo yum install -y nginx
```

完全离线环境需要提前准备 Nginx 及其依赖的 RPM，然后：

```bash
sudo yum -y --disablerepo='*' localinstall ./nginx-*.rpm
```

再执行：

```bash
cd /opt/Prisma-Linux-x64-0.1.0-offline
sudo ./install-multiuser-centos7.sh --mode nginx --server-name prisma.example.com
```

安装器会：

- 让后端只监听 `127.0.0.1:18080`。
- 写入 `/etc/nginx/conf.d/prisma.conf`。
- 保留 `Host` 头，配置 80 跳转 443、1 GB 上传上限和 1 小时代理超时。
- 在 SELinux 强制模式下设置 `httpd_can_network_connect`。
- 检查 `nginx -t` 并启动 Nginx。

配置文件在 `/etc/nginx/conf.d/prisma.conf`，修改后执行：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

重新执行安装器会覆盖这个文件；做过定制的话请先备份。

注意：

- `proxy_set_header Host $host;` 必须保留，否则登录的同源校验会失败。
- 只开放 443（以及可选的 80），不要对公网开放 18080。
- 如果出现 502，先检查后端：

```bash
curl http://127.0.0.1:18080/api/auth/health
sudo getsebool httpd_can_network_connect
```

## 10. 防火墙与 SELinux

firewalld（direct 模式）：

```bash
sudo firewall-cmd --permanent --add-port=18443/tcp
sudo firewall-cmd --reload
```

Nginx 模式：

```bash
sudo firewall-cmd --permanent --add-service=http
sudo firewall-cmd --permanent --add-service=https
sudo firewall-cmd --reload
```

检查：

```bash
sudo firewall-cmd --list-all
```

本安装方式使用 systemd 的默认服务域，通常不需要额外 SELinux 策略。
如果修改了目录位置并遇到 `Permission denied`：

```bash
sudo chown -R prisma:prisma /var/lib/prisma
sudo restorecon -Rv /opt/prisma /var/lib/prisma
```

## 11. 备份与恢复

必须备份两类数据：

- 账号与权限：`/var/lib/prisma/prisma_users.db`
- 项目内容：`/var/lib/prisma/projects`

建议同时备份 `config`、`skills` 和 `software-library`。

### 11.1 在线备份

不要直接 `cp` 正在写入的 SQLite 文件。使用 SQLite 备份 API：

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP=/var/backups/prisma/$STAMP
sudo mkdir -p "$BACKUP"
sudo /opt/prisma/python-runtime/bin/python3 - \
  /var/lib/prisma/prisma_users.db \
  "$BACKUP/prisma_users.db" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1])
target = sqlite3.connect(sys.argv[2])
with target:
    source.backup(target)
source.close()
target.close()
PY
sudo tar -czf "$BACKUP/projects.tar.gz" -C /var/lib/prisma projects config skills
sudo tar -czf "$BACKUP/software-library.tar.gz" -C /var/lib/prisma software-library
sudo chown -R root:root "$BACKUP"
sudo chmod -R 600 "$BACKUP"
echo "备份完成：$BACKUP"
```

建议把备份目录同步到另一台机器或 NAS。

### 11.2 恢复

```bash
sudo systemctl stop prisma
sudo cp /var/backups/prisma/<时间>/prisma_users.db /var/lib/prisma/prisma_users.db
sudo tar -xzf /var/backups/prisma/<时间>/projects.tar.gz -C /var/lib/prisma
sudo chown -R prisma:prisma /var/lib/prisma
sudo systemctl start prisma
```

恢复前先备份当前数据，避免覆盖后无法回退。

## 12. 升级

1. 先按第 11 节备份。
2. 上传并校验新的离线包。
3. 解压到新目录。
4. 用与首次安装相同的参数再执行一次安装器：

```bash
sudo tar -xzf Prisma-Linux-x64-<新版本>-offline.tar.gz -C /opt
cd /opt/Prisma-Linux-x64-<新版本>-offline
sudo ./install-multiuser-centos7.sh
```

由于 `/etc/prisma/install.conf` 会保存上次参数，通常不需要重复输入。
安装器只覆盖 `/opt/prisma` 程序文件，`/var/lib/prisma` 中的数据保留。

升级后检查：

```bash
sudo systemctl status prisma
sudo journalctl -u prisma -n 100 --no-pager
```

## 13. 卸载

保留数据，只删除程序：

```bash
sudo /usr/local/sbin/prisma-uninstall-multiuser
```

彻底删除程序、账号库、项目和证书：

```bash
sudo /usr/local/sbin/prisma-uninstall-multiuser --purge
```

`--purge` 不可恢复，执行前务必备份。
也可以直接运行离线包目录中的 `uninstall-multiuser-centos7.sh`。

## 14. 故障排查

### 服务启动失败

```bash
sudo systemctl status prisma
sudo journalctl -u prisma -n 200 --no-pager
sudo cat /etc/prisma/prisma.env
```

常见原因：

- 端口被占用：`sudo ss -lntp | grep 18443`
- 数据目录权限错误：`sudo chown -R prisma:prisma /var/lib/prisma`
- 证书路径错误或私钥权限过严
- 内置 Python 无法执行：安装包解压在 `noexec` 分区

检查 Python 运行时：

```bash
/opt/prisma/python-runtime/bin/python3 -V
ldd /opt/prisma/python-runtime/bin/python3.8 | grep "not found"
```

### 打开页面一直跳回登录

- 确认使用的是 `https://`，不是 `http://`。
- 确认访问地址与证书中的域名/IP 一致。
- 不要混用 IP 和域名登录；Cookie 和同源校验按主机名判断。
- 浏览器开发者工具中检查 `prisma_session` Cookie 是否带 `Secure`。

### 登录返回 403 或“跨站请求已被拒绝”

- Nginx 必须保留 `proxy_set_header Host $host;`。
- 如果前端和 API 不同源，启动参数增加 `--allowed-origin https://实际来源`。

### 保存时返回 409

这是正常的并发保护：其他用户已经修改了同一项目。
刷新页面，确认对方改动后再保存。

### 运行测试提示服务器已有任务

测试任务按全服务器串行执行。等待当前任务结束，或到管理员页面确认运行状态。

### Nginx 502

```bash
curl http://127.0.0.1:18080/api/auth/health
sudo getsebool httpd_can_network_connect
sudo setsebool -P httpd_can_network_connect 1
sudo nginx -t
sudo tail -n 100 /var/log/nginx/error.log
```

### 求解器无法执行

```bash
file /var/lib/prisma/software-library/<软件>/<程序>
chmod 755 /var/lib/prisma/software-library/<软件>/<程序>
ldd /var/lib/prisma/software-library/<软件>/<程序> | grep "not found"
```

求解器需要的私有动态库、物性文件和输入模板应一起导入软件库。

## 15. 安全建议

- 只通过 HTTPS 访问，不要长期使用明文 HTTP。
- 不要对公网开放 `18080`。
- 首次登录后立即修改管理员密码。
- 普通用户只分配需要的项目角色，离开项目后及时移除成员。
- 定期备份 `/var/lib/prisma`，并验证备份可恢复。
- 只运行一个 Prisma API 进程；多实例会破坏写入串行化和任务排队。
- `/opt/prisma` 和 `/var/lib/prisma` 只允许 root 与 `prisma` 用户访问。
- 求解器以 `prisma` 系统用户运行，建议在独立测试服务器上部署，不要与核心业务混跑。
