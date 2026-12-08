#!/usr/bin/env python3
"""Validate the portable Prisma Connector packages."""

from __future__ import annotations

import argparse
import hashlib
import stat
import sys
import tarfile
import zipfile
from pathlib import Path


def fail(message: str) -> None:
    print("ERROR: " + message, file=sys.stderr)
    raise SystemExit(2)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_checksum(archive: Path) -> None:
    checksum_path = Path(str(archive) + ".sha256")
    if not checksum_path.is_file():
        fail("缺少校验文件: " + str(checksum_path))
    line = checksum_path.read_text(encoding="ascii").strip()
    expected, name = line.split(None, 1)
    if name.strip() != archive.name:
        fail("校验文件中的文件名不匹配: " + name)
    actual = sha256_file(archive)
    if actual.lower() != expected.lower():
        fail("SHA256 不匹配: " + str(archive))


def validate_windows(archive: Path) -> None:
    if not archive.is_file():
        fail("找不到 Windows 分发包: " + str(archive))
    top = "Prisma-Connector-Windows-x64-0.1.0"
    required = {
        top + "/PrismaConnector.exe",
        top + "/README-Windows.txt",
        top + "/resources/app/main.js",
        top + "/resources/app/preload.js",
        top + "/resources/app/package.json",
        top + "/resources/app/ui/index.html",
        top + "/resources/app/node_modules/ssh2/package.json",
    }
    with zipfile.ZipFile(str(archive), "r") as package:
        names = set(package.namelist())
        missing = sorted(required - names)
        if missing:
            fail("Windows 包缺少文件: " + ", ".join(missing))
        executable = package.read(top + "/PrismaConnector.exe")
        if not executable.startswith(b"MZ") or len(executable) < 100 * 1024 * 1024:
            fail("PrismaConnector.exe 不是有效的 64 位 Windows 客户端")
        if any("/node_modules/cpu-features/" in name for name in names):
            fail("Windows 包不应包含可选原生依赖 cpu-features")
    check_checksum(archive)
    print("Windows package OK: " + archive.name)


def validate_windows_installer(installer: Path) -> None:
    if not installer.is_file():
        fail("找不到 Windows 安装程序: " + str(installer))
    with installer.open("rb") as handle:
        if handle.read(2) != b"MZ":
            fail("Windows 安装程序不是有效的 PE 文件")
    if installer.stat().st_size < 50 * 1024 * 1024:
        fail("Windows 安装程序大小异常")
    check_checksum(installer)
    print("Windows installer OK: " + installer.name)


def validate_linux(archive: Path) -> None:
    if not archive.is_file():
        fail("找不到 Linux 分发包: " + str(archive))
    top = "Prisma-Connector-Linux-x64-0.1.0"
    required = {
        top + "/electron",
        top + "/prisma-connector",
        top + "/启动Prisma连接器.sh",
        top + "/install-linux.sh",
        top + "/uninstall-linux.sh",
        top + "/check-deps.sh",
        top + "/README-Linux.txt",
        top + "/resources/app/main.js",
        top + "/resources/app/preload.js",
        top + "/resources/app/package.json",
        top + "/resources/app/ui/index.html",
        top + "/resources/app/assets/icon.png",
        top + "/resources/app/node_modules/ssh2/package.json",
    }
    with tarfile.open(str(archive), "r:gz") as package:
        members = {member.name: member for member in package.getmembers()}
        missing = sorted(name for name in required if name not in members)
        if missing:
            fail("Linux 包缺少文件: " + ", ".join(missing))
        for name in (
            top + "/electron",
            top + "/prisma-connector",
            top + "/启动Prisma连接器.sh",
            top + "/install-linux.sh",
            top + "/uninstall-linux.sh",
            top + "/check-deps.sh",
        ):
            mode = members[name].mode
            if not mode & stat.S_IXUSR:
                fail("Linux 文件缺少执行权限: " + name)
        electron = package.extractfile(members[top + "/electron"])
        if electron is None:
            fail("无法读取 Linux electron 二进制")
        header = electron.read(20)
        if not header.startswith(b"\x7fELF") or header[4] != 2:
            fail("Linux electron 不是 64 位 ELF")
        if any("/node_modules/cpu-features/" in name for name in members):
            fail("Linux 包不应包含可选原生依赖 cpu-features")
        for script in (
            top + "/prisma-connector",
            top + "/install-linux.sh",
            top + "/uninstall-linux.sh",
            top + "/check-deps.sh",
        ):
            data = package.extractfile(members[script])
            if data is None:
                fail("无法读取脚本: " + script)
            first = data.read(2)
            if first != b"#!":
                fail("脚本缺少 shebang: " + script)
    check_checksum(archive)
    print("Linux package OK: " + archive.name)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--windows",
        default="",
        help="Path to Prisma-Connector-Windows-x64-0.1.0.zip",
    )
    parser.add_argument(
        "--linux",
        default="",
        help="Path to Prisma-Connector-Linux-x64-0.1.0.tar.gz",
    )
    parser.add_argument(
        "--windows-installer",
        default="",
        help="Path to Prisma-Connector-Setup-0.1.0-x64.exe",
    )
    args = parser.parse_args()
    if not args.windows and not args.linux and not args.windows_installer:
        fail("请通过 --windows、--windows-installer 和/或 --linux 指定待校验产物。")
    if args.windows:
        validate_windows(Path(args.windows).resolve())
    if args.windows_installer:
        validate_windows_installer(Path(args.windows_installer).resolve())
    if args.linux:
        validate_linux(Path(args.linux).resolve())


if __name__ == "__main__":
    main()
