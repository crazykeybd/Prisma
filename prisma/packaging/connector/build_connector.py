#!/usr/bin/env python3
"""Build portable Prisma Connector packages for Windows x64 and Linux x64."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path


ELECTRON_VERSION = "17.4.11"
ELECTRON_BASE = (
    "https://github.com/electron/electron/releases/download/"
    "v{version}/{archive}"
)
ELECTRON_ARCHIVES = {
    "win32-x64": {
        "archive": "electron-v17.4.11-win32-x64.zip",
        "sha256": "40f89fd5bd3aa59911e80c10d580cd7133d81693c702a933dd0f4c78e064566c",
    },
    "linux-x64": {
        "archive": "electron-v17.4.11-linux-x64.zip",
        "sha256": "c40cc41da8f7958b4edbef953e9b0b4e830689467d1f1993c4d298677e6d0047",
    },
}
RCEDIT = {
    "url": "https://github.com/electron/rcedit/releases/download/v2.0.0/rcedit-x64.exe",
    "name": "rcedit-x64.exe",
    "sha256": "3e7801db1a5edbec91b49a24a094aad776cb4515488ea5a4ca2289c400eade2a",
}
DEFAULT_EPOCH = 1796515200


def fail(message: str) -> None:
    print("ERROR: " + message, file=sys.stderr)
    raise SystemExit(2)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remove_tree(path: Path, root: Path) -> None:
    resolved = path.resolve()
    resolved_root = root.resolve()
    if resolved == resolved_root or resolved_root not in resolved.parents:
        fail("拒绝清理工作区之外的目录: " + str(resolved))
    if path.exists():
        shutil.rmtree(path)


def download(url: str, destination: Path, expected_sha256: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    print("Downloading " + destination.name + "...")
    request = urllib.request.Request(url, headers={"User-Agent": "PrismaConnectorBuilder/1.0"})
    with urllib.request.urlopen(request, timeout=120) as response:
        total = int(response.headers.get("Content-Length") or 0)
        written = 0
        with temporary.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                written += len(chunk)
                if total:
                    percent = int(written * 100 / total)
                    print("\r  {0:3d}%  {1:.1f} MB".format(percent, written / 1048576.0), end="")
    print("")
    actual = sha256_file(temporary)
    if actual != expected_sha256:
        temporary.unlink(missing_ok=True)
        fail("Electron 下载校验失败: " + actual)
    temporary.replace(destination)


def resolve_electron_archive(
    cache_root: Path,
    source_root: Path,
    platform_key: str,
) -> Path:
    spec = ELECTRON_ARCHIVES[platform_key]
    archive_name = spec["archive"]
    candidates = [
        cache_root / archive_name,
        source_root / "build" / "linux-prebuilt" / "cache" / archive_name,
        source_root / "build" / "connector" / "cache" / archive_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            actual = sha256_file(candidate)
            if actual == spec["sha256"]:
                return candidate
            print("Ignoring Electron archive with wrong hash: " + str(candidate))
    destination = cache_root / archive_name
    url = ELECTRON_BASE.format(version=ELECTRON_VERSION, archive=archive_name)
    download(url, destination, spec["sha256"])
    return destination


def extract_zip(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    destination_resolved = destination.resolve()
    with zipfile.ZipFile(str(archive), "r") as package:
        for info in package.infolist():
            relative = Path(info.filename)
            if relative.is_absolute() or ".." in relative.parts:
                fail("ZIP 包含不安全路径: " + info.filename)
            target = (destination / relative).resolve()
            if destination_resolved not in target.parents and target != destination_resolved:
                fail("ZIP 路径越界: " + info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(info, "r") as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            mode = (info.external_attr >> 16) & 0xFFFF
            if mode:
                try:
                    os.chmod(str(target), mode & 0o7777)
                except OSError:
                    pass


def copy_tree(source: Path, destination: Path) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(str(source), str(destination))


def npm_executable() -> str:
    npm = shutil.which("npm")
    if npm:
        return npm
    npm_cmd = shutil.which("npm.cmd")
    if npm_cmd:
        return npm_cmd
    fail("找不到 npm，请先安装 Node.js。")
    return ""


def run_npm_ci(app_dir: Path) -> None:
    env = os.environ.copy()
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"
    npm = npm_executable()
    command = [
        npm,
        "ci",
        "--omit=dev",
        "--omit=optional",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    ]
    if os.name == "nt" and npm.lower().endswith((".cmd", ".bat")):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c"] + command
    print("Installing production Node dependencies...")
    subprocess.run(command, cwd=str(app_dir), env=env, check=True)


def copy_connector_sources(source_root: Path, app_dir: Path) -> None:
    connector_root = source_root / "connector"
    for name in ("main.js", "preload.js", "package.json", "package-lock.json"):
        source = connector_root / name
        if not source.is_file():
            fail("连接器源文件缺失: " + str(source))
        shutil.copy2(str(source), str(app_dir / name))
    for name in ("lib", "ui", "assets"):
        source = connector_root / name
        if not source.is_dir():
            fail("连接器资源目录缺失: " + str(source))
        copy_tree(source, app_dir / name)
    optional_default = connector_root / "default-connection.prisma-connection"
    if optional_default.is_file():
        shutil.copy2(str(optional_default), str(app_dir / optional_default.name))


def resolve_makensis(explicit_path: str) -> Path:
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "tauri" / "NSIS" / "makensis.exe")
    located = shutil.which("makensis") or shutil.which("makensis.exe")
    if located:
        candidates.append(Path(located))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return Path("")


def resolve_rcedit(cache_root: Path) -> Path:
    destination = cache_root / RCEDIT["name"]
    if destination.is_file() and sha256_file(destination) == RCEDIT["sha256"]:
        return destination
    download(RCEDIT["url"], destination, RCEDIT["sha256"])
    return destination


def apply_windows_metadata(
    executable: Path,
    icon: Path,
    version: str,
    version_quad: str,
    rcedit: Path,
) -> None:
    command = [
        str(rcedit),
        str(executable),
        "--set-icon",
        str(icon),
        "--set-file-version",
        version_quad,
        "--set-product-version",
        version_quad,
        "--set-version-string",
        "ProductName",
        "Prisma 连接器",
        "--set-version-string",
        "FileDescription",
        "Prisma 多用户服务 SSH 连接器",
        "--set-version-string",
        "CompanyName",
        "Prisma",
        "--set-version-string",
        "LegalCopyright",
        "Internal distribution",
    ]
    subprocess.run(command, check=True)


def assemble_windows_installer(
    source_root: Path,
    work_root: Path,
    package_root: Path,
    version: str,
    makensis: Path,
) -> Path:
    nsi = source_root / "packaging" / "connector" / "windows" / "PrismaConnector.nsi"
    icon = source_root / "connector" / "assets" / "icon.ico"
    if not nsi.is_file():
        fail("缺少 NSIS 脚本: " + str(nsi))
    if not icon.is_file():
        fail("缺少 Windows 图标: " + str(icon))
    nsi_prepared = work_root / "windows" / "PrismaConnector.utf8-bom.nsi"
    nsi_prepared.write_bytes(b"\xef\xbb\xbf" + nsi.read_bytes())
    parts = []
    for value in version.split("."):
        try:
            parts.append(str(int(value)))
        except ValueError:
            parts.append("0")
    while len(parts) < 4:
        parts.append("0")
    version_quad = ".".join(parts[:4])
    output = work_root / "output" / ("Prisma-Connector-Setup-" + version + "-x64.exe")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()
    print("Compiling the per-user Windows installer...")
    command = [
        str(makensis),
        "/DAPP_VERSION=" + version,
        "/DAPP_VERSION_QUAD=" + version_quad,
        "/DPAYLOAD_DIR=" + str(package_root),
        "/DOUTPUT_FILE=" + str(output),
        "/DICON_FILE=" + str(icon),
        str(nsi_prepared),
    ]
    subprocess.run(command, check=True)
    if not output.is_file():
        fail("NSIS 没有生成 Windows 安装程序: " + str(output))
    return output


def prepare_app(source_root: Path, work_root: Path) -> Path:
    app_dir = work_root / "app"
    if app_dir.exists():
        shutil.rmtree(app_dir)
    app_dir.mkdir(parents=True)
    copy_connector_sources(source_root, app_dir)
    run_npm_ci(app_dir)
    ssh2_dir = app_dir / "node_modules" / "ssh2"
    if not ssh2_dir.is_dir():
        fail("npm 安装后缺少 ssh2 运行库。")
    optional_native = app_dir / "node_modules" / "cpu-features"
    if optional_native.exists():
        shutil.rmtree(optional_native)
    return app_dir


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def assemble_windows(
    source_root: Path,
    work_root: Path,
    cache_root: Path,
    app_source: Path,
    version: str,
    makensis: Path,
) -> list[Path]:
    package_name = "Prisma-Connector-Windows-x64-" + version
    package_root = work_root / "windows" / package_name
    if package_root.exists():
        shutil.rmtree(package_root)
    package_root.mkdir(parents=True)
    electron_zip = resolve_electron_archive(cache_root, source_root, "win32-x64")
    extract_zip(electron_zip, package_root)

    electron_exe = package_root / "electron.exe"
    if not electron_exe.is_file():
        fail("Windows Electron 包缺少 electron.exe")
    application_exe = package_root / "PrismaConnector.exe"
    electron_exe.replace(application_exe)
    rcedit = resolve_rcedit(cache_root)
    parts = []
    for value in version.split("."):
        try:
            parts.append(str(int(value)))
        except ValueError:
            parts.append("0")
    while len(parts) < 4:
        parts.append("0")
    apply_windows_metadata(
        application_exe,
        source_root / "connector" / "assets" / "icon.ico",
        version,
        ".".join(parts[:4]),
        rcedit,
    )
    default_app = package_root / "resources" / "default_app.asar"
    if default_app.exists():
        default_app.unlink()
    copy_tree(app_source, package_root / "resources" / "app")
    shutil.copy2(
        str(source_root / "packaging" / "connector" / "windows" / "README-Windows.txt"),
        str(package_root / "README-Windows.txt"),
    )
    write_text(package_root / "VERSION.txt", version + "\n")

    output = work_root / "output" / (package_name + ".zip")
    output.parent.mkdir(parents=True, exist_ok=True)
    print("Creating " + output.name + "...")
    deterministic_time = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(str(output), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(package_root.rglob("*")):
            relative = path.relative_to(package_root).as_posix()
            if path.is_dir():
                info = zipfile.ZipInfo(package_name + "/" + relative + "/", deterministic_time)
                info.external_attr = (stat.S_IFDIR | 0o755) << 16
                archive.writestr(info, b"")
            else:
                info = zipfile.ZipInfo(package_name + "/" + relative, deterministic_time)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                with path.open("rb") as handle, archive.open(info, "w") as output_handle:
                    shutil.copyfileobj(handle, output_handle, length=1024 * 1024)
    outputs = [output]
    if makensis.is_file():
        outputs.append(
            assemble_windows_installer(
                source_root,
                work_root,
                package_root,
                version,
                makensis,
            )
        )
    else:
        print("WARNING: makensis was not found; skipping the Windows installer.")
    return outputs


def is_executable_in_tar(path: Path) -> bool:
    name = path.name
    if name in {
        "electron",
        "chrome-sandbox",
        "chrome_crashpad_handler",
        "prisma-connector",
        "启动Prisma连接器.sh",
        "install-linux.sh",
        "uninstall-linux.sh",
        "check-deps.sh",
    }:
        return True
    if ".so" in name:
        return True
    return False


def write_tar_gz(source_root: Path, archive_path: Path, top_name: str, epoch: int) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive_path.with_name(archive_path.name + ".tar")
    if temporary.exists():
        temporary.unlink()
    with tarfile.open(str(temporary), "w", format=tarfile.PAX_FORMAT) as archive:
        root_info = tarfile.TarInfo(top_name)
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o755
        root_info.uid = 0
        root_info.gid = 0
        root_info.uname = ""
        root_info.gname = ""
        root_info.mtime = epoch
        archive.addfile(root_info)
        for path in sorted(source_root.rglob("*")):
            relative = path.relative_to(source_root)
            arcname = top_name + "/" + relative.as_posix()
            info = archive.gettarinfo(str(path), arcname)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = epoch
            if path.is_dir():
                info.mode = 0o755
                archive.addfile(info)
            else:
                info.mode = 0o755 if is_executable_in_tar(path) else 0o644
                with path.open("rb") as handle:
                    archive.addfile(info, handle)
    with temporary.open("rb") as source:
        with archive_path.open("wb") as output:
            with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=6, mtime=epoch) as gz:
                shutil.copyfileobj(source, gz, length=1024 * 1024)
    temporary.unlink()


def assemble_linux(
    source_root: Path,
    work_root: Path,
    cache_root: Path,
    app_source: Path,
    version: str,
    epoch: int,
) -> Path:
    package_name = "Prisma-Connector-Linux-x64-" + version
    package_root = work_root / "linux" / package_name
    if package_root.exists():
        shutil.rmtree(package_root)
    package_root.mkdir(parents=True)
    electron_zip = resolve_electron_archive(cache_root, source_root, "linux-x64")
    extract_zip(electron_zip, package_root)

    if not (package_root / "electron").is_file():
        fail("Linux Electron 包缺少 electron 可执行文件")
    default_app = package_root / "resources" / "default_app.asar"
    if default_app.exists():
        default_app.unlink()
    copy_tree(app_source, package_root / "resources" / "app")

    template_root = source_root / "packaging" / "connector" / "linux"
    shutil.copy2(str(template_root / "prisma-connector"), str(package_root / "prisma-connector"))
    shutil.copy2(
        str(template_root / "start-connector.sh"),
        str(package_root / "启动Prisma连接器.sh"),
    )
    shutil.copy2(str(template_root / "install-linux.sh"), str(package_root / "install-linux.sh"))
    shutil.copy2(
        str(template_root / "uninstall-linux.sh"),
        str(package_root / "uninstall-linux.sh"),
    )
    shutil.copy2(str(template_root / "check-deps.sh"), str(package_root / "check-deps.sh"))
    shutil.copy2(
        str(template_root / "README-Linux.txt"),
        str(package_root / "README-Linux.txt"),
    )
    write_text(package_root / "VERSION.txt", version + "\n")

    output = work_root / "output" / (package_name + ".tar.gz")
    print("Creating " + output.name + "...")
    write_tar_gz(package_root, output, package_name, epoch)
    return output


def write_checksum(path: Path) -> Path:
    checksum = sha256_file(path)
    checksum_path = Path(str(path) + ".sha256")
    checksum_path.write_bytes((checksum + "  " + path.name + "\n").encode("ascii"))
    return checksum_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--source-root",
        default=str(Path(__file__).resolve().parents[2]),
    )
    parser.add_argument(
        "--dist-root",
        default=str(Path(__file__).resolve().parents[3] / "dist"),
    )
    parser.add_argument(
        "--build-root",
        default=str(Path(__file__).resolve().parents[2] / "build" / "connector"),
    )
    parser.add_argument("--version", default="0.1.0")
    parser.add_argument("--skip-npm", action="store_true")
    parser.add_argument("--makensis", default="")
    parser.add_argument("--windows-only", action="store_true")
    parser.add_argument("--linux-only", action="store_true")
    args = parser.parse_args()

    source_root = Path(args.source_root).resolve()
    dist_root = Path(args.dist_root).resolve()
    build_root = Path(args.build_root).resolve()
    cache_root = build_root / "cache"
    work_root = build_root / "work"
    epoch = int(os.environ.get("SOURCE_DATE_EPOCH", str(DEFAULT_EPOCH)))

    if not (source_root / "connector" / "main.js").is_file():
        fail("连接器源目录不完整: " + str(source_root / "connector"))
    if not (source_root / "packaging" / "connector" / "build_connector.py").is_file():
        fail("打包脚本目录不完整: " + str(source_root / "packaging" / "connector"))

    build_root.mkdir(parents=True, exist_ok=True)
    cache_root.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    dist_root.mkdir(parents=True, exist_ok=True)

    app_source = work_root / "app"
    if args.skip_npm and (app_source / "node_modules" / "ssh2").is_dir():
        print("Reusing prepared application directory...")
    else:
        app_source = prepare_app(source_root, work_root)

    outputs = []
    if not args.linux_only:
        makensis = resolve_makensis(args.makensis)
        outputs.extend(
            assemble_windows(
                source_root,
                work_root,
                cache_root,
                app_source,
                args.version,
                makensis,
            )
        )
    if not args.windows_only:
        outputs.append(
            assemble_linux(
                source_root,
                work_root,
                cache_root,
                app_source,
                args.version,
                epoch,
            )
        )

    print("")
    for output in outputs:
        final_output = dist_root / output.name
        if final_output.exists():
            final_output.unlink()
        shutil.copy2(str(output), str(final_output))
        checksum_path = write_checksum(final_output)
        digest = sha256_file(final_output)
        print("Package: " + str(final_output))
        print("  Size: {0:.1f} MB".format(final_output.stat().st_size / 1048576.0))
        print("  SHA256: " + digest)
        print("  Checksum: " + str(checksum_path))


if __name__ == "__main__":
    main()
