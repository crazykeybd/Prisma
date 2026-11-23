# Prisma 离线安装包

新电脑首次从源码准备环境、编译和打包的完整步骤见
[`../BUILD-FROM-SOURCE.md`](../BUILD-FROM-SOURCE.md)。

Windows 构建命令：

```powershell
.\prisma\packaging\build_installer.ps1
```

CentOS 7.9 完全离线安装包构建命令：

```powershell
.\prisma\packaging\build_linux_prebuilt.ps1
```

构建脚本会准备已验证的 glibc 2.17 预编译运行时，并从 CentOS 7.9
Vault 仓库下载应用需要的桌面运行库 RPM。构建机需要联网，最终安装包在
目标机上完全离线安装。

归档校验会检查符号链接、可执行权限、ELF 符号版本、RPM 清单、每个 RPM
的 SHA256，并拒绝 `glibc`、kernel 和 systemd 基础包。仍需要在实际
CentOS 7.9 图形桌面完成最终启动验收。

输出文件：

```text
dist\Prisma-Setup-<version>-x64.exe
dist\Prisma-Setup-<version>-x64.exe.sha256
dist\Prisma-Linux-x64-<version>-offline.tar.gz
dist\Prisma-Linux-x64-<version>-offline.tar.gz.sha256
dist\Prisma-CentOS7.9-离线安装手册.md
```

安装包包含 Python 3.14 运行时、`openpyxl`、`PyYAML`、Prisma 桌面程序、
软件库资源和 Microsoft Edge WebView2 离线安装程序。安装和运行过程不需要
联网，也不需要目标电脑预装 Python 或执行 `pip install`。

安装位置为当前用户的 `%LOCALAPPDATA%\Programs\Prisma`，因此普通用户即可
创建项目、导入软件和写入日志。升级安装会保留用户的 `projects`、`data`、
`inputs` 和 `software-library` 内容；卸载时这些用户数据同样会保留。

Linux 包使用 Python 3.8 和 Electron 17，并限制在 CentOS 7 的 glibc 2.17
兼容基线内。图形运行库 RPM、CentOS 签名公钥和 SHA256 清单均包含在归档
的 `rpms/` 目录中。目标机不需要联网，也不会升级 `glibc`、kernel 或
systemd。安装步骤见
[`LINUX-INSTALL.md`](LINUX-INSTALL.md)。
