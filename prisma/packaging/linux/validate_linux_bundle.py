#!/usr/bin/env python3
"""Validate the CentOS 7.9 compatibility and offline contents of an archive."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import tarfile
from typing import BinaryIO, Iterable


MAX_GLIBC = (2, 17)
MAX_GLIBCXX = (3, 4, 19)
MIN_RPM_COUNT = 100
PROTECTED_PACKAGES = {"bash", "coreutils", "glibc", "glibc-common", "kernel", "systemd"}


def version_tuple(value: bytes, width: int) -> tuple[int, ...]:
    parts = tuple(int(part) for part in value.decode("ascii").split("."))
    return parts + (0,) * (width - len(parts))


def sha256_stream(source: BinaryIO) -> str:
    digest = hashlib.sha256()
    while True:
        chunk = source.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def is_protected_package(name: str) -> bool:
    return (
        name in PROTECTED_PACKAGES
        or name.startswith("glibc-")
        or name.startswith("kernel-")
        or name.startswith("systemd-")
    )


def parse_checksum_file(payload: bytes) -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw_line in payload.decode("ascii").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(maxsplit=1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise ValueError(f"Invalid SHA256SUMS line: {raw_line}")
        entries[parts[1].lstrip("*")] = parts[0]
    return entries


def expected_rpm_names(packages: Iterable[dict[str, object]]) -> set[str]:
    names: set[str] = set()
    for package in packages:
        filename = str(package.get("filename", ""))
        if not filename.endswith(".rpm") or "/" in filename or "\\" in filename:
            raise ValueError(f"Invalid RPM filename in manifest: {filename!r}")
        names.add(filename)
    return names


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", required=True)
    args = parser.parse_args()

    archive_path = Path(args.archive).resolve()
    if not archive_path.is_file():
        raise SystemExit(f"Archive does not exist: {archive_path}")

    errors: list[str] = []
    elf_count = 0
    max_glibc = (0, 0)
    max_glibcxx = (0, 0, 0)
    verified_rpms = 0
    rpm_bytes = 0

    with tarfile.open(archive_path, "r:gz") as archive:
        members = {member.name: member for member in archive.getmembers()}
        top_levels = {name.split("/", 1)[0] for name in members}
        if len(top_levels) != 1:
            errors.append(f"Archive must contain one top-level directory, found {top_levels}")
            print("\n".join(f"ERROR: {error}" for error in errors))
            return 1
        top_level = next(iter(top_levels))

        required = {
            f"{top_level}/electron",
            f"{top_level}/prisma",
            f"{top_level}/install.sh",
            f"{top_level}/install-deps.sh",
            f"{top_level}/install-multiuser-centos7.sh",
            f"{top_level}/install-multiuser-user-centos7.sh",
            f"{top_level}/uninstall-multiuser-centos7.sh",
            f"{top_level}/uninstall.sh",
            f"{top_level}/prisma-multiuser.service",
            f"{top_level}/prisma-multiuser-user.service",
            f"{top_level}/prisma-nginx.conf",
            f"{top_level}/MULTIUSER-CENTOS7.md",
            f"{top_level}/MULTIUSER-CENTOS7-USER.md",
            f"{top_level}/LINUX-INSTALL.md",
            f"{top_level}/python-runtime/bin/python3",
            f"{top_level}/python-runtime/bin/python3.8",
            f"{top_level}/resources/app/main.js",
            f"{top_level}/resources/app/api/server.py",
            f"{top_level}/resources/app/api/multiuser.py",
            f"{top_level}/resources/app/ai/__init__.py",
            f"{top_level}/resources/app/ai/input_agent.py",
            f"{top_level}/resources/app/ai/agent_runtime.py",
            f"{top_level}/resources/app/ai/provider.py",
            f"{top_level}/resources/app/ai/workflow_agent.py",
            f"{top_level}/resources/app/ai/script_agent.py",
            f"{top_level}/resources/app/ai/byok.py",
            f"{top_level}/resources/app/ai/knowledge_index.py",
            f"{top_level}/resources/app/ai/model_ledger.py",
            f"{top_level}/resources/app/ai/skills.py",
            f"{top_level}/resources/app/ai/text_safety.py",
            f"{top_level}/resources/app/ai/context_refs.py",
            f"{top_level}/resources/app/ai/config.py",
            f"{top_level}/resources/app/ai/audit.py",
            f"{top_level}/resources/app/common/reporting.py",
            f"{top_level}/resources/app/config/config.yaml",
            f"{top_level}/resources/app/config/logger.conf",
            f"{top_level}/resources/app/data/test_data.xlsx",
            f"{top_level}/resources/app/inputs/mini.i",
            f"{top_level}/resources/app/skills/nusolsys-lmr-workflow.json",
            f"{top_level}/resources/app/software-library/relap5/software.json",
            f"{top_level}/resources/app/ui/index.html",
            f"{top_level}/resources/app/ui/login.html",
            f"{top_level}/resources/app/ui/admin.html",
            f"{top_level}/resources/app/docs/集中式多用户-CentOS7.9部署.md",
            f"{top_level}/resources/app/docs/集中式多用户-CentOS7.9-普通用户安装.md",
            f"{top_level}/rpms/manifest.json",
            f"{top_level}/rpms/SHA256SUMS",
            f"{top_level}/rpms/RPM-GPG-KEY-CentOS-7",
        }
        for name in sorted(required):
            if name not in members:
                errors.append(f"Missing required file: {name}")

        for name in members:
            if "__pycache__" in name or name.endswith((".pyc", ".pyo")):
                errors.append(f"Generated Python cache file in archive: {name}")
                break

        for executable in (
            "electron",
            "prisma",
            "install.sh",
            "install-deps.sh",
            "install-multiuser-centos7.sh",
            "install-multiuser-user-centos7.sh",
            "uninstall-multiuser-centos7.sh",
            "uninstall.sh",
        ):
            member = members.get(f"{top_level}/{executable}")
            if member and not member.mode & 0o111:
                errors.append(f"File is not executable: {member.name}")

        python_link = members.get(f"{top_level}/python-runtime/bin/python3")
        if python_link and not python_link.issym():
            errors.append("python-runtime/bin/python3 must remain a symbolic link")

        manifest_member = members.get(f"{top_level}/rpms/manifest.json")
        manifest: dict[str, object] = {}
        manifest_rpms: set[str] = set()
        manifest_checksums: dict[str, str] = {}
        if manifest_member is not None:
            source = archive.extractfile(manifest_member)
            if source is None:
                errors.append("Could not read rpms/manifest.json")
            else:
                try:
                    manifest = json.loads(source.read().decode("utf-8"))
                    packages = manifest.get("packages", [])
                    if not isinstance(packages, list):
                        raise ValueError("packages must be a list")
                    manifest_rpms = expected_rpm_names(packages)
                    manifest_checksums = {
                        str(package["filename"]): str(package["sha256"])
                        for package in packages
                    }
                    if manifest.get("package_count") != len(packages):
                        errors.append("RPM manifest package_count does not match packages")
                    if len(manifest_rpms) < MIN_RPM_COUNT:
                        errors.append(
                            f"Offline RPM set is unexpectedly small: {len(manifest_rpms)}"
                        )
                    for package in packages:
                        name = str(package.get("name", ""))
                        if is_protected_package(name):
                            errors.append(
                                f"Protected CentOS base package is bundled: {name}"
                            )
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                    errors.append(f"Invalid RPM manifest: {error}")

        checksum_member = members.get(f"{top_level}/rpms/SHA256SUMS")
        checksum_entries: dict[str, str] = {}
        if checksum_member is not None:
            source = archive.extractfile(checksum_member)
            if source is None:
                errors.append("Could not read rpms/SHA256SUMS")
            else:
                try:
                    checksum_entries = parse_checksum_file(source.read())
                except (UnicodeDecodeError, ValueError) as error:
                    errors.append(f"Invalid rpms/SHA256SUMS: {error}")

        expected_checksum_names = manifest_rpms | {"RPM-GPG-KEY-CentOS-7"}
        if checksum_entries and set(checksum_entries) != expected_checksum_names:
            errors.append("SHA256SUMS entries do not match the RPM manifest")
        if manifest_checksums:
            for filename, checksum in manifest_checksums.items():
                if checksum_entries.get(filename) != checksum:
                    errors.append(f"SHA256SUMS mismatch for {filename}")

        key_member = members.get(f"{top_level}/rpms/RPM-GPG-KEY-CentOS-7")
        if key_member is not None:
            source = archive.extractfile(key_member)
            if source is None:
                errors.append("Could not read RPM-GPG-KEY-CentOS-7")
            else:
                key_checksum = sha256_stream(source)
                expected_key_checksum = checksum_entries.get("RPM-GPG-KEY-CentOS-7")
                if expected_key_checksum is None:
                    errors.append("RPM signing key is missing from SHA256SUMS")
                elif key_checksum != expected_key_checksum:
                    errors.append("SHA256 mismatch for RPM-GPG-KEY-CentOS-7")

        install_deps_member = members.get(f"{top_level}/install-deps.sh")
        if install_deps_member is not None:
            source = archive.extractfile(install_deps_member)
            if source is not None and b"--disablerepo='*'" not in source.read():
                errors.append("install-deps.sh does not disable all online yum repositories")

        actual_rpms: set[str] = set()
        rpm_prefix = f"{top_level}/rpms/"
        for member in members.values():
            if not member.isfile():
                continue

            relative = member.name[len(rpm_prefix) :] if member.name.startswith(rpm_prefix) else ""
            is_rpm = bool(relative and relative.endswith(".rpm") and "/" not in relative)
            if is_rpm:
                actual_rpms.add(relative)
                rpm_bytes += member.size
                source = archive.extractfile(member)
                if source is None:
                    errors.append(f"Could not read RPM: {member.name}")
                else:
                    actual_checksum = sha256_stream(source)
                    expected_checksum = manifest_checksums.get(relative)
                    if expected_checksum is None:
                        errors.append(f"RPM is missing from manifest: {relative}")
                    elif actual_checksum != expected_checksum:
                        errors.append(f"SHA256 mismatch for RPM: {relative}")
                    else:
                        verified_rpms += 1
                continue

            source = archive.extractfile(member)
            if source is None:
                continue
            prefix = source.read(4)
            if prefix != b"\x7fELF":
                continue
            payload = prefix + source.read()
            elf_count += 1

            if len(payload) < 20 or payload[4] != 2 or payload[5] != 1:
                errors.append(f"Unsupported ELF class or byte order: {member.name}")
                continue

            for match in re.finditer(rb"GLIBC_(\d+)\.(\d+)", payload):
                value = version_tuple(match.group(1) + b"." + match.group(2), 2)
                max_glibc = max(max_glibc, value)
            for match in re.finditer(rb"GLIBCXX_(\d+)\.(\d+)\.(\d+)", payload):
                raw = b".".join(match.groups())
                value = version_tuple(raw, 3)
                max_glibcxx = max(max_glibcxx, value)

        if actual_rpms != manifest_rpms:
            missing = sorted(manifest_rpms - actual_rpms)
            extra = sorted(actual_rpms - manifest_rpms)
            if missing:
                errors.append(f"RPMs listed in manifest but missing: {', '.join(missing[:5])}")
            if extra:
                errors.append(f"RPMs in archive but not manifest: {', '.join(extra[:5])}")
        if verified_rpms < MIN_RPM_COUNT:
            errors.append(f"Verified only {verified_rpms} offline RPMs")
        if rpm_bytes < 20 * 1024 * 1024:
            errors.append(f"Offline RPM payload is unexpectedly small: {rpm_bytes} bytes")

    if max_glibc > MAX_GLIBC:
        errors.append(f"Maximum GLIBC requirement is {max_glibc}, expected <= {MAX_GLIBC}")
    if max_glibcxx > MAX_GLIBCXX:
        errors.append(
            f"Maximum GLIBCXX requirement is {max_glibcxx}, expected <= {MAX_GLIBCXX}"
        )
    if elf_count == 0:
        errors.append("No ELF binaries were found in the archive")

    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1

    print(f"Validated {elf_count} ELF binaries.")
    print(f"Validated {verified_rpms} offline RPMs ({rpm_bytes / (1024 * 1024):.1f} MiB).")
    print(f"Maximum GLIBC requirement: {max_glibc[0]}.{max_glibc[1]}")
    if max_glibcxx[0]:
        print(
            "Maximum GLIBCXX requirement: "
            f"{max_glibcxx[0]}.{max_glibcxx[1]}.{max_glibcxx[2]}"
        )
    else:
        print("Maximum GLIBCXX requirement: not used")
    print("CentOS 7.9 offline compatibility checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
