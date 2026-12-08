# Prisma CentOS 7.9 离线安装手册

## 1. 适用范围

本安装包适用于：

- 操作系统：CentOS 7.9 x86_64（推荐 7.9.2009）
- 图形环境：X11 图形桌面，或可用的 X11 转发/VNC 会话
- 安装账号：具有 `sudo` 权限的普通桌面用户
- 网络环境：目标机可以完全离线，不需要访问任何软件源

安装包已经包含 Prisma、Python 3.8 运行时、Electron 以及应用所需的
CentOS 7 图形运行库 RPM。目标机不需要预装 Python，不需要执行
`pip install`，也不需要配置 CentOS Vault 或其他在线仓库。

发布文件：

```text
Prisma-Linux-x64-0.1.0-offline.tar.gz
Prisma-Linux-x64-0.1.0-offline.tar.gz.sha256
Prisma-CentOS7.9-离线安装手册.md
```

不要使用 `root` 账号启动 Prisma 图形界面。安装器只会在安装系统 RPM 时
通过 `sudo` 临时取得管理员权限。

## 2. 安装前检查

在目标机终端执行：

```bash
cat /etc/centos-release
uname -m
df -h "$HOME"
```

应确认：

1. 系统为 CentOS 7.9。
2. 架构为 `x86_64`。
3. `$HOME` 至少有约 2 GB 可用空间。
4. 当前处于图形桌面会话，或已经准备好 X11 转发。

检查基础系统软件包：

```bash
rpm -q glibc systemd systemd-libs rpm yum
```

上述命令应能显示已安装版本。安装包不会替换 `glibc`、kernel、
systemd 或 systemd-libs，也不会执行系统大版本升级。

## 3. 校验安装包

将发布文件放在同一个目录，执行：

```bash
sha256sum -c Prisma-Linux-x64-0.1.0-offline.tar.gz.sha256
```

输出应包含：

```text
Prisma-Linux-x64-0.1.0-offline.tar.gz: OK
```

也可以人工查看完整校验值：

```bash
sha256sum Prisma-Linux-x64-0.1.0-offline.tar.gz
```

校验失败时不要解压或安装，应重新复制安装包。

## 4. 解压

```bash
tar -xzf Prisma-Linux-x64-0.1.0-offline.tar.gz
cd Prisma-Linux-x64-0.1.0-offline
```

目录内主要文件：

```text
install.sh              应用安装器
install-deps.sh         离线系统运行库安装器
rpms/                   随包 RPM、签名公钥和 SHA256 清单
electron/               Electron 运行时
python-runtime/         内置 Python 3.8
resources/app/          Prisma 应用文件
prisma                  启动脚本
uninstall.sh            卸载脚本
```

## 5. 安装

使用准备运行 Prisma 的普通桌面账号执行：

```bash
./install.sh
```

安装器会依次执行：

1. 检查安装包完整性。
2. 使用包内 `rpms/SHA256SUMS` 校验全部 RPM。
3. 导入包内 CentOS 7 RPM 签名公钥。
4. 执行以下离线安装命令，并禁用全部在线仓库：

```bash
sudo yum -y --disablerepo='*' localinstall ./rpms/*.rpm
```

5. 检查 Electron 动态库是否完整。
6. 将应用安装到当前用户目录。
7. 创建桌面菜单项和 `$HOME/.local/bin/prisma` 启动链接。

默认应用目录：

```text
$HOME/.local/share/Prisma
```

安装系统 RPM 时 `sudo` 会要求输入当前用户的密码。该过程不会联网。

### 安装到其他目录

```bash
./install.sh --prefix "$HOME/Applications/Prisma"
```

安装目录必须是绝对路径，并且由当前用户可写。不要先用 root 安装到
`/opt` 再换普通用户运行，否则项目、日志和软件库可能无法写入。

### 管理员预先安装系统运行库

如果管理员已经完成系统 RPM 安装，可以跳过系统依赖步骤：

```bash
./install.sh --skip-system-deps
```

也可以由管理员单独执行：

```bash
sudo ./install-deps.sh
```

## 6. 启动

从桌面菜单打开 Prisma，或执行：

```bash
prisma
```

如果 `$HOME/.local/bin` 不在 `PATH` 中：

```bash
"$HOME/.local/share/Prisma/prisma"
```

检查 Electron 动态库：

```bash
ldd "$HOME/.local/share/Prisma/electron" | grep "not found"
```

没有输出表示动态库完整。若出现 `not found`，回到解压后的安装包目录重新执行：

```bash
cd /path/to/Prisma-Linux-x64-0.1.0-offline
sudo ./install-deps.sh
```

安装包目录不能删除时，也可以保留解压目录，之后再次执行
`sudo ./install-deps.sh`。如果安装目录不是默认位置，请将检查命令中的
路径替换为实际目录。

## 7. 首次使用

1. 创建项目。
2. 在“软件库”中导入 Linux 原生 ELF 求解器。
3. 确认求解器文件具有执行权限。
4. 建议先使用 `runMode: simulate` 验证剧本、输入卡和结果表流程。
5. 再切换到 `runMode: real` 调用真实求解器。

安装包内附带的 RELAP5/NUSOL 示例程序可能是 Windows `.exe` 文件，
不能在 Linux 上直接执行。请导入对应软件的 Linux x86_64 原生版本：

```bash
file /path/to/solver
chmod 755 /path/to/solver
ldd /path/to/solver | grep "not found"
```

## 8. 升级

升级前备份用户数据：

```bash
cp -a "$HOME/.local/share/Prisma/resources/app" \
  "$HOME/Prisma-app-backup-$(date +%Y%m%d-%H%M%S)"
```

解压新版本离线包后，使用同一普通用户执行：

```bash
./install.sh
```

升级会更新程序文件，同时保留以下目录：

```text
resources/app/data
resources/app/inputs
resources/app/software-library
resources/app/projects
resources/app/test_cases
resources/app/exports
resources/app/skills
resources/app/log
resources/app/config
```

## 9. 卸载

保留用户数据：

```bash
cd "$HOME/.local/share/Prisma"
./uninstall.sh
```

用户数据会移动到：

```text
$HOME/Prisma-user-data-YYYYMMDD-HHMMSS
```

彻底删除程序文件和用户数据：

```bash
./uninstall.sh --purge
```

卸载器只删除 Prisma 自己的安装目录和启动链接，不删除系统 RPM。

## 10. 日志与故障排查

后端日志：

```text
$HOME/.local/share/Prisma/resources/app/log/backend.log
```

项目运行日志：

```text
$HOME/.local/share/Prisma/resources/app/projects/<项目>/log/prisma_run.log
```

### 无法打开窗口

1. 确认当前是普通用户的 X11 图形桌面。
2. 确认 `DISPLAY` 已设置：

```bash
echo "$DISPLAY"
```

3. 检查动态库：

```bash
ldd "$HOME/.local/share/Prisma/electron" | grep "not found"
```

4. 提高文件句柄上限后重试：

```bash
ulimit -n 4096
```

5. 查看终端输出和 `backend.log`。

### RPM 安装失败

安装器已使用 `--disablerepo='*'`，正常情况下不会因为无法联网而失败。
若出现依赖或文件冲突：

1. 确认目标机确为 CentOS 7.9 x86_64。
2. 确认没有混用其他发行版或第三方替换的 `glibc`、systemd 软件包。
3. 保存 `sudo yum ...` 的完整错误输出，并检查：

```bash
sudo yum history
rpm -qa | sort
```

不要在离线目标机上临时启用 CentOS 在线仓库。

### 求解器无法启动

```bash
file /path/to/solver
chmod 755 /path/to/solver
ldd /path/to/solver | grep "not found"
```

求解器需要的私有动态库、物性文件和输入文件应与求解器一起导入软件库。

## 11. 安全说明

- 安装包内的 RPM 来自 CentOS 7.9.2009 的 base、updates 和 extras 仓库。
- 每个 RPM 都经过仓库 SHA256 校验，安装前还会再次校验。
- 安装时禁用所有 yum 仓库，不访问互联网。
- 不打包、不升级 `glibc`、kernel、systemd、systemd-libs、bash 和 coreutils。
- 应用以普通用户运行；只有系统 RPM 安装步骤使用 root 权限。
