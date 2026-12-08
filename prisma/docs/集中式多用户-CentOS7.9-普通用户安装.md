# Prisma 集中式多用户服务：CentOS 7.9 普通用户安装手册

本手册适用于只有普通 Linux 账号、没有 `root` 权限、也不能使用 `sudo` 的服务器。

安装后的 Prisma 仍然是“集中式多用户服务”：

- 所有同事通过浏览器访问同一台服务器上的同一个 Prisma 服务。
- 多人可以同时查看同一个项目的剧本、输入卡、结果和报告。
- 不同项目可以同时修改；同一项目按顺序写入，不会产生半个文件。
- 两人基于同一旧版本保存时，后提交者会收到冲突提示，不会静默覆盖对方内容。
- 测试任务在全服务器范围内排队执行，同一时间只运行一个测试任务。

> 这不是 Google Docs 式的单元格级实时协同。当前模式是“共享项目、分工编辑、保存时检测冲突”。

## 1. 为什么不需要 root

普通用户安装器只使用当前账号自己的目录和进程：

- 不创建系统用户或用户组。
- 不写入 `/opt`、`/etc`、`/var/lib`。
- 不安装系统级 `systemd` 服务。
- 不修改 `firewalld` 或 SELinux。
- 不需要 Nginx，Prisma 后端直接提供 HTTPS。
- 使用 `18443` 等高号端口，普通用户可以绑定。

只有当前这一个 Linux 账号需要运行服务。其他同事只需要浏览器登录 Prisma，
不需要服务器 Linux 账号，更不需要 `root`。

## 2. 服务器要求

- CentOS 7.9 x86_64。
- 系统自带 `tar` 和 `openssl`。
- 安装包自带 Python 3.8 和全部 Python 依赖，不需要系统 Python，也不需要 `pip install`。
- 建议至少 2 核 CPU、4 GB 内存，磁盘空间按项目资料体积预留。

> 安装包内的 RELAP5/NUSOL 示例程序是 Windows `.exe`，不能在 Linux 服务器上直接执行。
> 项目管理、读取、编辑和报告功能不受影响；如需在服务器上真实运行求解器，
> 请在“软件库”中导入对应的 Linux x86_64 原生程序，并确认文件具有执行权限。

检查：

```bash
cat /etc/centos-release
uname -m
command -v tar
command -v openssl
```

## 3. 上传并校验离线包

把下面两个文件上传到普通账号的家目录，例如 `~/prisma-install`：

```text
Prisma-Linux-x64-0.1.0-offline.tar.gz
Prisma-Linux-x64-0.1.0-offline.tar.gz.sha256
```

校验：

```bash
cd ~/prisma-install
sha256sum -c Prisma-Linux-x64-0.1.0-offline.tar.gz.sha256
```

输出应包含：

```text
Prisma-Linux-x64-0.1.0-offline.tar.gz: OK
```

解压：

```bash
tar -xzf Prisma-Linux-x64-0.1.0-offline.tar.gz
cd Prisma-Linux-x64-0.1.0-offline
```

不要解压到挂载了 `noexec` 的 `/tmp`，否则内置 Python 无法执行。

## 4. 安装

### 4.1 局域网可以直接访问服务器端口

```bash
./install-multiuser-user-centos7.sh --server-name 192.168.10.20
```

把 `192.168.10.20` 换成服务器的内网 IP 或域名。默认监听 `0.0.0.0:18443`。

### 4.2 没有防火墙权限，使用 Prisma 连接器

如果服务器防火墙没有开放 `18443`，让服务只监听本机：

```bash
./install-multiuser-user-centos7.sh \
  --host 127.0.0.1 \
  --server-name localhost
```

推荐给同事分发 Prisma 连接器。它会在 Windows/Linux 桌面端自动完成 SSH 隧道、
服务检查和界面打开。连接器使用教程随分发包提供：

```text
Prisma-连接器-Windows使用教程.md
Prisma-连接器-Linux使用教程.md
```

如果暂时不安装连接器，也可以手动建立隧道：

```bash
ssh -N -L 18443:127.0.0.1:18443 你的账号@服务器IP
```

保持这个 SSH 窗口不要关闭，然后用浏览器打开：

```text
https://localhost:18443/
```

这种方式完全不需要服务器防火墙权限。

### 4.3 常用安装选项

```text
--home DIR              安装目录，默认 $HOME/prisma
--server-name NAME      浏览器访问使用的 IP 或域名
--host 0.0.0.0|127.0.0.1
--port PORT             HTTPS 端口，默认 18443
--admin-user NAME       初始管理员账号，默认 admin
--admin-password PASS   初始管理员密码；不填则自动生成
--mode auto|systemd|nohup
--no-start              只安装，不立即启动
```

查看完整帮助：

```bash
./install-multiuser-user-centos7.sh --help
```

## 5. 首次登录

安装成功后，终端会打印：

```text
访问地址 : https://服务器:18443/
管理员   : admin
初始密码 : 自动生成的密码
```

初始密码也保存在：

```text
$HOME/.config/prisma/prisma.env
```

该文件权限为 `600`。首次登录后请立即在“用户与权限”页面修改密码。

浏览器首次打开自签名 HTTPS 证书时会出现安全提示。确认地址无误后，
选择“高级”并继续访问即可。若单位有正式证书，可使用：

```bash
./install-multiuser-user-centos7.sh \
  --server-name prisma.example.com \
  --tls-cert /path/to/fullchain.pem \
  --tls-key /path/to/private.key
```

## 6. 安装位置

默认全部位于当前用户目录：

```text
~/prisma/server                     程序与内置 Python
~/prisma/data                       项目、账号库、日志、输入卡、导出结果
~/prisma/data/prisma_users.db       多用户账号数据库
~/prisma/bin/prisma-start           启动
~/prisma/bin/prisma-stop            停止
~/prisma/bin/prisma-status          状态与健康检查
~/prisma/bin/prisma-logs            查看实时日志
~/prisma/bin/prisma-restart         重启
~/.config/prisma/prisma.env         管理员初始密码等环境变量
~/.config/prisma/tls                自签名证书
```

备份时至少备份 `~/prisma/data` 和 `~/.config/prisma`。

## 7. 日常管理

安装器会自动选择 `systemd --user` 或普通后台进程 `nohup`。
安装结束会显示实际使用的模式。

### 7.1 systemd 用户服务模式

```bash
systemctl --user status prisma
systemctl --user restart prisma
systemctl --user stop prisma
systemctl --user start prisma
journalctl --user -u prisma -f
```

该模式不需要 root。但 CentOS 7.9 上的 `systemd --user` 依赖用户会话，
部分服务器会限制用户级服务。安装器检测失败时会自动退回 `nohup`。

如需退出 SSH 后继续运行，可尝试：

```bash
loginctl enable-linger "$(id -un)"
```

如果该命令被管理员策略拒绝，不影响安装，改用 `nohup` 模式即可。

### 7.2 nohup 后台进程模式

```bash
~/prisma/bin/prisma-start
~/prisma/bin/prisma-stop
~/prisma/bin/prisma-status
~/prisma/bin/prisma-logs
~/prisma/bin/prisma-restart
```

服务器重启后不会自动恢复时，登录账号后执行一次 `prisma-start` 即可。
也可以在当前用户 crontab 中增加：

```cron
@reboot $HOME/prisma/bin/prisma-start
```

编辑 crontab：

```bash
crontab -e
```

该操作不需要 root。若服务器禁止普通用户使用 crontab，请联系管理员，
或每次重启后手动执行 `prisma-start`。

## 8. 升级

升级不会覆盖现有项目数据：

1. 备份 `~/prisma/data` 和 `~/.config/prisma`。
2. 停止服务：`~/prisma/bin/prisma-stop`。
3. 解压新版离线包。
4. 用新版包重新执行安装脚本，保持相同的 `--home`、端口和 `--server-name`。
5. 安装器会保留已有数据，并重新生成启动脚本和用户级服务。

示例：

```bash
cd ~/prisma-install/Prisma-Linux-x64-0.1.0-offline
./install-multiuser-user-centos7.sh --server-name 192.168.10.20
```

如果以前使用了 `--host 127.0.0.1` 或自定义端口，升级时继续使用相同参数。

## 9. 常见问题

### 端口被占用

查看端口：

```bash
ss -lntp | grep 18443
```

换一个端口重新安装：

```bash
./install-multiuser-user-centos7.sh --port 18444 --server-name 192.168.10.20
```

### 本机能启动，其他电脑打不开

优先检查是否被防火墙拦截。普通用户无法修改系统防火墙时，使用第 4.2 节的
Prisma 连接器方案，不需要开放服务器端口。

### 日志在哪里

- `nohup` 模式：`~/prisma/log/server.log`
- `systemd` 用户服务：`journalctl --user -u prisma -n 100 --no-pager`

### 如何确认服务正常

```bash
~/prisma/bin/prisma-status
```

健康检查地址为：

```text
https://127.0.0.1:18443/api/auth/health
```

## 10. 使用方式

安装完成后，把访问地址发给同事：

```text
https://服务器IP:18443/
```

同事只需要：

1. 用浏览器打开地址。
2. 使用管理员分配的 Prisma 账号登录。
3. 在“项目成员”中加入需要协作的账号。

不需要给同事创建 Linux 账号，也不需要 root 权限。
