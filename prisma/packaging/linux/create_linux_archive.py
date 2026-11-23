#!/usr/bin/env python3
"""Create a Linux tar.gz with deterministic permissions from Windows."""

from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import tarfile
import time


EXECUTABLE_NAMES = {
    "electron",
    "chrome-sandbox",
    "chrome_crashpad_handler",
    "prisma",
    "install.sh",
    "install-deps.sh",
    "uninstall.sh",
}


def archive_name(top_level: str, relative: PurePosixPath) -> str:
    return str(PurePosixPath(top_level, *relative.parts))


def is_executable(relative: PurePosixPath) -> bool:
    parts = relative.parts
    name = relative.name
    if name in EXECUTABLE_NAMES or name.endswith(".sh"):
        return True
    if len(parts) >= 2 and parts[0] == "python-runtime" and parts[1] == "bin":
        return True
    if ".so" in name:
        return True
    return False


def add_tree(
    archive: tarfile.TarFile,
    source_root: Path,
    current: Path,
    top_level: str,
    build_time: int,
) -> None:
    relative = PurePosixPath(current.relative_to(source_root).as_posix())
    name = archive_name(top_level, relative)

    info = tarfile.TarInfo(name)
    info.mtime = build_time
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"

    if current.is_symlink():
        info.type = tarfile.SYMTYPE
        info.mode = 0o777
        info.linkname = os.readlink(current)
        archive.addfile(info)
        return

    if current.is_dir():
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        archive.addfile(info)
        children = sorted(
            current.iterdir(),
            key=lambda item: (item.is_symlink(), item.name),
        )
        for child in children:
            add_tree(archive, source_root, child, top_level, build_time)
        return

    if not current.is_file():
        return

    info.type = tarfile.REGTYPE
    info.mode = 0o755 if is_executable(relative) else 0o644
    info.size = current.stat().st_size
    with current.open("rb") as source:
        archive.addfile(info, source)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--top-level", required=True)
    parser.add_argument(
        "--timestamp",
        type=int,
        default=int(os.environ.get("SOURCE_DATE_EPOCH", time.time())),
    )
    args = parser.parse_args()

    root = Path(args.root).resolve()
    package_root = root / args.top_level
    archive_path = Path(args.archive).resolve()
    if not package_root.is_dir():
        raise SystemExit(f"Package root does not exist: {package_root}")

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_path.exists():
        archive_path.unlink()

    with tarfile.open(
        archive_path,
        mode="w:gz",
        format=tarfile.PAX_FORMAT,
        compresslevel=9,
    ) as archive:
        add_tree(archive, package_root, package_root, args.top_level, args.timestamp)

    print(f"Created archive: {archive_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
