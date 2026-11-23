#!/usr/bin/env python3
"""Download the CentOS 7.9 RPMs needed by the Prisma Linux runtime.

The resulting directory is intended to be shipped inside the offline Prisma
archive. The target machine installs the RPMs with ``yum localinstall`` and
does not need access to a network repository.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple


REPOS = (
    (
        "base",
        "https://mirrors.aliyun.com/centos-vault/7.9.2009/os/x86_64/",
    ),
    (
        "updates",
        "https://mirrors.aliyun.com/centos-vault/7.9.2009/updates/x86_64/",
    ),
    (
        "extras",
        "https://mirrors.aliyun.com/centos-vault/7.9.2009/extras/x86_64/",
    ),
)

DEFAULT_PACKAGES = (
    "gtk3",
    "nss",
    "libnotify",
    "libsecret",
    "at-spi2-atk",
    "libX11",
    "libXcomposite",
    "libXdamage",
    "libXrandr",
    "libXcursor",
    "libXi",
    "libXtst",
    "libXScrnSaver",
    "libXext",
    "libXfixes",
    "libXrender",
    "libXinerama",
    "libxcb",
    "xdg-utils",
    "cups-libs",
    "alsa-lib",
    "pango",
    "libdrm",
    "mesa-libgbm",
    "mesa-libGL",
    "mesa-libEGL",
    "libxkbcommon",
    "libxkbcommon-x11",
    "libxshmfence",
    "libwayland-client",
    "libwayland-server",
    "dejavu-sans-fonts",
    "wqy-zenhei-fonts",
    "fontconfig",
    "freetype",
    "libpng",
    "libjpeg-turbo",
    "harfbuzz",
    "graphite2",
    "cairo",
    "pixman",
    "gdk-pixbuf2",
    "shared-mime-info",
    "glib2",
    "atk",
    "at-spi2-core",
    "dbus-libs",
    "dbus-glib",
    "expat",
    "zlib",
    "bzip2-libs",
    "xz-libs",
    "libffi",
    "pcre",
    "libselinux",
    "libsepol",
    "audit-libs",
    "systemd-libs",
    "libcap",
    "libcap-ng",
    "lz4",
    "libuuid",
    "libgcrypt",
    "libgpg-error",
    "libtasn1",
    "p11-kit",
    "sqlite",
    "nspr",
    "krb5-libs",
    "openssl-libs",
    "avahi-libs",
    "libappindicator-gtk3",
    "xkeyboard-config",
    "gsettings-desktop-schemas",
    "adwaita-icon-theme",
    "hicolor-icon-theme",
)

SKIPPED_REQUIREMENTS = {
    "rpmlib(CompressedFileNames)",
    "rpmlib(FileDigests)",
    "rpmlib(PayloadFilesHavePrefix)",
    "rtld(GNU_HASH)",
}

CORE_SONAMES = {
    "ld-linux-x86-64.so.2",
    "libc.so.6",
    "libcrypt.so.1",
    "libdl.so.2",
    "libm.so.6",
    "libnsl.so.1",
    "libpthread.so.0",
    "libresolv.so.2",
    "librt.so.1",
    "libutil.so.1",
}

RUNTIME_REQUIREMENTS = {
    "adwaita-icon-theme",
    "adwaita-cursor-theme",
    "ca-certificates",
    "cracklib-dicts",
    "dbus",
    "dbus-libs",
    "dejavu-fonts-common",
    "desktop-file-utils",
    "dconf",
    "elfutils-default-yama-scope",
    "elfutils-libelf",
    "emacs-filesystem",
    "fontconfig",
    "fontpackages-filesystem",
    "fribidi",
    "glib-networking",
    "gsettings-desktop-schemas",
    "gtk-update-icon-cache",
    "hicolor-icon-theme",
    "hwdata",
    "info",
    "libX11-common",
    "libXft",
    "libepoxy",
    "libglvnd-glx",
    "libpwquality",
    "libthai",
    "libwayland-cursor",
    "mesa-libglapi",
    "nss-pem",
    "nss-softokn",
    "nss-softokn-freebl",
    "nss-sysinit",
    "nss-system-init",
    "nss-util",
    "ncurses-base",
    "p11-kit-trust",
    "shared-mime-info",
    "trousers",
    "which",
    "xkeyboard-config",
}

# These packages belong to the CentOS base system. The offline archive must
# add desktop libraries without replacing the kernel, glibc or service manager.
PROTECTED_PACKAGES = {
    "bash",
    "coreutils",
    "glibc",
    "glibc-common",
    "kernel",
    "systemd",
    "systemd-libs",
}


@dataclass(frozen=True)
class Requirement:
    name: str
    flags: str = ""
    epoch: str = "0"
    version: str = ""
    release: str = ""

    @property
    def evr(self) -> str:
        if not self.version:
            return ""
        epoch = self.epoch or "0"
        value = f"{epoch}:{self.version}"
        if self.release:
            value += f"-{self.release}"
        return value


@dataclass
class Package:
    name: str
    arch: str
    epoch: str
    version: str
    release: str
    location: str
    checksum: str
    size: int
    repo: str
    provides: List[Requirement] = field(default_factory=list)
    requires: List[Requirement] = field(default_factory=list)

    @property
    def filename(self) -> str:
        return Path(self.location).name

    @property
    def evr(self) -> str:
        epoch = self.epoch or "0"
        return f"{epoch}:{self.version}-{self.release}"

    @property
    def sort_key(self) -> Tuple[str, str, str, str]:
        return (self.epoch or "0", self.version, self.release, self.arch)


def log(message: str) -> None:
    print(message, flush=True)


def normalize_capability(name: str) -> str:
    value = name.strip()
    for suffix in ("()(64bit)", "()(32bit)", "(x86-64)", "(x86-32)"):
        if value.endswith(suffix):
            value = value[: -len(suffix)]
    return value


def download(url: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    for attempt in range(1, 5):
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "Prisma-offline-packager/1.0"},
            )
            with urllib.request.urlopen(request, timeout=120) as response:
                with partial.open("wb") as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
            partial.replace(destination)
            return
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            partial.unlink(missing_ok=True)
            if attempt == 4:
                raise
            log(f"Download attempt {attempt} failed for {url}: {error}")
            time.sleep(attempt * 2)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checked_download(url: str, destination: Path, expected: str) -> None:
    if destination.is_file() and sha256_file(destination) == expected:
        return
    log(f"Downloading {url}")
    download(url, destination)
    actual = sha256_file(destination)
    if actual != expected:
        destination.unlink(missing_ok=True)
        raise RuntimeError(
            f"SHA256 mismatch for {destination}: expected {expected}, got {actual}"
        )


def rpmvercmp(left: str, right: str) -> int:
    """Compare RPM version strings closely enough for CentOS package metadata."""

    token_re = re.compile(r"(\d+|[A-Za-z]+|~|\^)")
    left_tokens = token_re.findall(left)
    right_tokens = token_re.findall(right)
    index = 0
    while index < len(left_tokens) or index < len(right_tokens):
        left_token = left_tokens[index] if index < len(left_tokens) else ""
        right_token = right_tokens[index] if index < len(right_tokens) else ""
        if left_token == right_token:
            index += 1
            continue
        if left_token == "~":
            return -1
        if right_token == "~":
            return 1
        if left_token == "^":
            return -1
        if right_token == "^":
            return 1
        if not left_token:
            return -1
        if not right_token:
            return 1
        left_numeric = left_token.isdigit()
        right_numeric = right_token.isdigit()
        if left_numeric and right_numeric:
            left_value = int(left_token)
            right_value = int(right_token)
            if left_value != right_value:
                return -1 if left_value < right_value else 1
        elif left_numeric != right_numeric:
            return 1 if left_numeric else -1
        else:
            return -1 if left_token < right_token else 1
        index += 1
    return 0


def evr_compare(left: Requirement, right: Requirement) -> int:
    left_epoch = int(left.epoch or "0")
    right_epoch = int(right.epoch or "0")
    if left_epoch != right_epoch:
        return -1 if left_epoch < right_epoch else 1
    version_result = rpmvercmp(left.version, right.version)
    if version_result:
        return version_result
    return rpmvercmp(left.release, right.release)


def matches(provided: Requirement, required: Requirement) -> bool:
    if normalize_capability(provided.name) != normalize_capability(required.name):
        return False
    if not required.flags or not required.version:
        return True
    result = evr_compare(provided, required)
    if required.flags == "EQ":
        return result == 0
    if required.flags == "GE":
        return result >= 0
    if required.flags == "LE":
        return result <= 0
    if required.flags == "GT":
        return result > 0
    if required.flags == "LT":
        return result < 0
    return True


def package_provides(package: Package) -> List[Requirement]:
    return [
        Requirement(
            package.name,
            "EQ",
            package.epoch or "0",
            package.version,
            package.release,
        ),
        *package.provides,
    ]


def package_rank(package: Package) -> Tuple[int, Tuple[str, str, str, str]]:
    arch_rank = 1 if package.arch == "x86_64" else 0
    return arch_rank, package.sort_key


def is_protected_package(package: Package) -> bool:
    name = package.name
    return (
        name in PROTECTED_PACKAGES
        or name.startswith("kernel-")
        or name.startswith("glibc-")
    )


def elf_needed(path: Path) -> List[str]:
    """Return DT_NEEDED names from an ELF64 little-endian executable."""

    payload = path.read_bytes()
    if len(payload) < 64 or payload[:4] != b"\x7fELF":
        return []
    if payload[4] != 2 or payload[5] != 1:
        return []

    header = struct.unpack_from("<16sHHIQQQIHHHHHH", payload, 0)
    program_offset = header[5]
    program_entry_size = header[9]
    program_count = header[10]
    if not program_offset or not program_entry_size or not program_count:
        return []

    loads: List[Tuple[int, int, int]] = []
    dynamic_offset = 0
    dynamic_size = 0
    for index in range(program_count):
        offset = program_offset + index * program_entry_size
        if offset + 56 > len(payload):
            break
        entry = struct.unpack_from("<IIQQQQQQ", payload, offset)
        program_type, _, file_offset, virtual_address, _, file_size, _, _ = entry
        if program_type == 1:
            loads.append((virtual_address, file_offset, file_size))
        elif program_type == 2:
            dynamic_offset = file_offset
            dynamic_size = file_size

    if not dynamic_offset or not dynamic_size:
        return []

    entries: Dict[int, List[int]] = {}
    for offset in range(dynamic_offset, dynamic_offset + dynamic_size, 16):
        if offset + 16 > len(payload):
            break
        tag, value = struct.unpack_from("<qQ", payload, offset)
        entries.setdefault(tag, []).append(value)

    string_table_address = entries.get(5, [0])[0]
    needed_values = entries.get(1, [])
    if not string_table_address or not needed_values:
        return []

    string_table_offset = None
    for virtual_address, file_offset, file_size in loads:
        if virtual_address <= string_table_address < virtual_address + file_size:
            string_table_offset = file_offset + string_table_address - virtual_address
            break
    if string_table_offset is None:
        return []

    names: List[str] = []
    for value in needed_values:
        start = string_table_offset + value
        if start >= len(payload):
            continue
        end = payload.find(b"\x00", start)
        if end < 0:
            continue
        names.append(payload[start:end].decode("ascii", errors="replace"))
    return names


def collect_elf_sonames(root: Path) -> List[str]:
    names: Set[str] = set()
    if not root.is_dir():
        return []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            for needed in elf_needed(path):
                if needed.startswith("$ORIGIN"):
                    needed = Path(needed).name
                names.add(normalize_capability(needed))
        except OSError:
            continue
    return sorted(names)


def collect_bundled_sonames(root: Path) -> List[str]:
    names: Set[str] = set()
    if not root.is_dir():
        return []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith("lib") and ".so" in path.name:
            names.add(path.name)
        if path.parent.name == "bin" and path.name.startswith("libpython"):
            names.add(path.name)
    return sorted(names)


def parse_repomd(repo_url: str, cache_dir: Path, repo_name: str) -> Path:
    repomd_path = cache_dir / f"{repo_name}-repomd.xml"
    download(urllib.parse.urljoin(repo_url, "repodata/repomd.xml"), repomd_path)
    root = ET.fromstring(repomd_path.read_bytes())
    namespace = {"repo": "http://linux.duke.edu/metadata/repo"}
    for data in root.findall("repo:data", namespace):
        if data.attrib.get("type") != "primary":
            continue
        location = data.find("repo:location", namespace)
        checksum = data.find("repo:checksum", namespace)
        if location is None or checksum is None:
            raise RuntimeError(f"Invalid primary metadata in {repo_name}")
        href = location.attrib["href"]
        expected = checksum.text.strip()
        primary_path = cache_dir / f"{repo_name}-{Path(href).name}"
        checked_download(urllib.parse.urljoin(repo_url, href), primary_path, expected)
        return primary_path
    raise RuntimeError(f"No primary metadata found in {repo_name}")


def parse_primary(path: Path, repo_name: str) -> List[Package]:
    namespace = {
        "common": "http://linux.duke.edu/metadata/common",
        "rpm": "http://linux.duke.edu/metadata/rpm",
    }
    with gzip.open(path, "rb") as source:
        root = ET.parse(source).getroot()

    packages: List[Package] = []
    for node in root.findall("common:package", namespace):
        arch = node.findtext("common:arch", default="", namespaces=namespace)
        if arch not in {"x86_64", "noarch"}:
            continue
        version = node.find("common:version", namespace)
        location = node.find("common:location", namespace)
        checksum = node.find("common:checksum", namespace)
        size = node.find("common:size", namespace)
        if version is None or location is None or checksum is None or size is None:
            continue
        package = Package(
            name=node.findtext("common:name", default="", namespaces=namespace),
            arch=arch,
            epoch=version.attrib.get("epoch", "0"),
            version=version.attrib.get("ver", ""),
            release=version.attrib.get("rel", ""),
            location=location.attrib["href"],
            checksum=checksum.text.strip(),
            size=int(size.attrib.get("package", "0")),
            repo=repo_name,
        )
        format_node = node.find("common:format", namespace)
        if format_node is None:
            continue
        for entry in format_node.findall("rpm:provides/rpm:entry", namespace):
            package.provides.append(
                Requirement(
                    entry.attrib.get("name", ""),
                    entry.attrib.get("flags", ""),
                    entry.attrib.get("epoch", "0"),
                    entry.attrib.get("ver", ""),
                    entry.attrib.get("rel", ""),
                )
            )
        for entry in format_node.findall("rpm:requires/rpm:entry", namespace):
            package.requires.append(
                Requirement(
                    entry.attrib.get("name", ""),
                    entry.attrib.get("flags", ""),
                    entry.attrib.get("epoch", "0"),
                    entry.attrib.get("ver", ""),
                    entry.attrib.get("rel", ""),
                )
            )
        packages.append(package)
    return packages


def choose_latest(candidates: Iterable[Package]) -> Package:
    return max(candidates, key=package_rank)


def build_indexes(
    packages: Iterable[Package],
) -> Tuple[Dict[str, List[Package]], Dict[str, List[Package]]]:
    by_name: Dict[str, List[Package]] = {}
    by_provide: Dict[str, List[Package]] = {}
    for package in packages:
        by_name.setdefault(package.name, []).append(package)
        for provided in package_provides(package):
            by_provide.setdefault(normalize_capability(provided.name), []).append(package)
    return by_name, by_provide


def resolve_packages(
    requested: Iterable[str],
    packages: List[Package],
    skip_requirements: Set[str],
) -> Tuple[List[Package], List[str]]:
    by_name, by_provide = build_indexes(packages)
    selected: Dict[Tuple[str, str], Package] = {}
    queue: List[str] = list(requested)
    missing: Set[str] = set()
    assumed: Set[str] = set()

    def add_package(package: Package) -> None:
        key = (package.name, package.arch)
        if key not in selected:
            selected[key] = package
            queue.append(package.name)

    while queue:
        name = queue.pop(0)
        if name in by_name:
            add_package(choose_latest(by_name[name]))
            continue
        candidates = by_provide.get(name)
        if candidates:
            add_package(choose_latest(candidates))
            continue
        missing.add(name)

    changed = True
    while changed:
        changed = False
        selected_provides: List[Requirement] = []
        for package in selected.values():
            selected_provides.extend(package_provides(package))
        for package in list(selected.values()):
            for requirement in package.requires:
                if requirement.name in skip_requirements:
                    assumed.add(requirement.name)
                    continue
                if requirement.name.startswith(("/", "rpmlib(", "config(", "kernel(")):
                    assumed.add(requirement.name)
                    continue
                if any(matches(provided, requirement) for provided in selected_provides):
                    continue
                candidates = by_provide.get(requirement.name)
                if not candidates:
                    missing.add(requirement.name)
                    continue
                add_package(choose_latest(candidates))
                changed = True
                break

    result = sorted(selected.values(), key=lambda package: (package.name, package.arch))
    return result, sorted(missing | assumed)


def resolve_runtime_packages(
    requested: Iterable[str],
    sonames: Iterable[str],
    packages: List[Package],
    bundled_sonames: Iterable[str],
) -> Tuple[List[Package], List[str], List[str]]:
    by_name, by_provide = build_indexes(packages)
    selected: Dict[Tuple[str, str], Package] = {}
    missing: Set[str] = set()
    assumed: Set[str] = set()
    queue: List[str] = []
    bundled = set(bundled_sonames)

    def add_package(package: Package) -> None:
        if is_protected_package(package):
            assumed.add(package.name)
            return
        key = (package.name, package.arch)
        if key not in selected:
            selected[key] = package
            queue.append(package.name)

    def selected_provides() -> List[Requirement]:
        provided: List[Requirement] = []
        for package in selected.values():
            provided.extend(package_provides(package))
        return provided

    for name in requested:
        candidates = by_name.get(name)
        if candidates:
            add_package(choose_latest(candidates))
        else:
            missing.add(name)

    for soname in sonames:
        soname = normalize_capability(soname)
        if soname in bundled:
            continue
        if soname in CORE_SONAMES:
            assumed.add(soname)
            continue
        candidates = by_provide.get(normalize_capability(soname))
        if candidates:
            add_package(choose_latest(candidates))
        else:
            missing.add(soname)

    changed = True
    runtime_requirements = {
        normalize_capability(name) for name in RUNTIME_REQUIREMENTS
    }
    while changed:
        changed = False
        provided = selected_provides()
        for package in list(selected.values()):
            for requirement in package.requires:
                if requirement.name in SKIPPED_REQUIREMENTS:
                    assumed.add(requirement.name)
                    continue
                if requirement.name.startswith(("/", "rpmlib(", "config(", "kernel(")):
                    assumed.add(requirement.name)
                    continue
                if any(matches(item, requirement) for item in provided):
                    continue
                requirement_name = normalize_capability(requirement.name)
                is_runtime_library = (
                    ".so" in requirement_name
                    or requirement_name.startswith("ld-linux")
                )
                is_arch_capability = "(x86-64)" in requirement.name
                if (
                    not is_runtime_library
                    and not is_arch_capability
                    and requirement_name not in runtime_requirements
                ):
                    assumed.add(requirement.name)
                    continue
                candidates = by_provide.get(requirement_name)
                if not candidates:
                    missing.add(requirement.name)
                    continue
                candidate = choose_latest(candidates)
                if is_protected_package(candidate):
                    assumed.add(requirement.name)
                    continue
                add_package(candidate)
                changed = True
                break

    result = sorted(selected.values(), key=lambda package: (package.name, package.arch))
    return result, sorted(missing), sorted(assumed)


def write_manifest(
    output_dir: Path,
    packages: Iterable[Package],
    assumed: Iterable[str],
) -> None:
    package_list = list(packages)
    manifest = {
        "schema_version": 1,
        "platform": "CentOS 7.9.2009 x86_64",
        "repositories": [{"name": name, "url": url} for name, url in REPOS],
        "assumed_system_requirements": sorted(assumed),
        "package_count": len(package_list),
        "packages": [
            {
                "name": package.name,
                "arch": package.arch,
                "epoch": package.epoch,
                "version": package.version,
                "release": package.release,
                "filename": package.filename,
                "sha256": package.checksum,
                "size": package.size,
                "repository": package.repo,
            }
            for package in sorted(package_list, key=lambda item: item.filename)
        ],
    }
    (output_dir / "manifest.json").write_bytes(
        (json.dumps(manifest, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    )

    checksum_lines = [
        f"{package.checksum}  {package.filename}"
        for package in sorted(package_list, key=lambda item: item.filename)
    ]
    checksum_lines.append(
        f"{sha256_file(output_dir / 'RPM-GPG-KEY-CentOS-7')}  "
        "RPM-GPG-KEY-CentOS-7"
    )
    (output_dir / "SHA256SUMS").write_bytes(
        ("\n".join(checksum_lines) + "\n").encode("ascii")
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory that will contain the downloaded RPM files.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path("build/linux-prebuilt/offline-cache"),
        help="Directory for repository metadata.",
    )
    parser.add_argument(
        "--package",
        action="append",
        dest="packages",
        help="Additional top-level package name. Can be repeated.",
    )
    parser.add_argument(
        "--skip-requirement",
        action="append",
        default=[],
        help="Dependency name assumed to be present on the target system.",
    )
    parser.add_argument(
        "--elf-root",
        type=Path,
        help="Package directory used to discover DT_NEEDED runtime libraries.",
    )
    parser.add_argument(
        "--full-closure",
        action="store_true",
        help="Resolve every RPM requirement instead of runtime library requirements.",
    )
    args = parser.parse_args()

    output_dir = args.output_dir.resolve()
    cache_dir = args.cache_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    all_packages: List[Package] = []
    for repo_name, repo_url in REPOS:
        log(f"Reading repository metadata: {repo_name}")
        primary = parse_repomd(repo_url, cache_dir, repo_name)
        repo_packages = parse_primary(primary, repo_name)
        log(f"  {len(repo_packages)} x86_64/noarch packages")
        all_packages.extend(repo_packages)

    requested = list(DEFAULT_PACKAGES)
    requested.extend(args.packages or [])
    if args.full_closure:
        skip_requirements = set(SKIPPED_REQUIREMENTS)
        skip_requirements.update(args.skip_requirement or [])
        selected, assumed = resolve_packages(
            requested,
            all_packages,
            skip_requirements,
        )
        missing = []
    else:
        if args.elf_root is None:
            raise RuntimeError("--elf-root is required unless --full-closure is used.")
        sonames = collect_elf_sonames(args.elf_root.resolve())
        if not sonames:
            raise RuntimeError(f"No ELF DT_NEEDED entries found under {args.elf_root}")
        selected, missing, assumed = resolve_runtime_packages(
            requested,
            sonames,
            all_packages,
            collect_bundled_sonames(args.elf_root.resolve()),
        )
    if not selected:
        raise RuntimeError("No RPM packages were resolved.")

    if missing:
        log("Unresolved runtime requirements:")
        for name in missing:
            log(f"  {name}")
        raise RuntimeError("Some runtime requirements could not be resolved.")

    unresolved = [
        name
        for name in assumed
        if name not in SKIPPED_REQUIREMENTS
        and not name.startswith(("/", "rpmlib(", "config(", "kernel("))
    ]
    if unresolved:
        log("Requirements assumed to be provided by the base CentOS installation:")
        for name in unresolved:
            log(f"  {name}")

    for package in selected:
        repo_url = next(url for name, url in REPOS if name == package.repo)
        source_url = urllib.parse.urljoin(repo_url, package.location)
        destination = output_dir / package.filename
        checked_download(source_url, destination, package.checksum)

    selected_filenames = {package.filename for package in selected}
    for stale_rpm in output_dir.glob("*.rpm"):
        if stale_rpm.name not in selected_filenames:
            log(f"Removing stale RPM: {stale_rpm.name}")
            stale_rpm.unlink()

    key_path = cache_dir / "RPM-GPG-KEY-CentOS-7"
    if not key_path.is_file():
        download(
            "https://mirrors.aliyun.com/centos-vault/RPM-GPG-KEY-CentOS-7",
            key_path,
        )
    key_destination = output_dir / "RPM-GPG-KEY-CentOS-7"
    key_destination.write_bytes(key_path.read_bytes())
    write_manifest(output_dir, selected, assumed)

    total_size = sum(path.stat().st_size for path in output_dir.glob("*.rpm"))
    log("")
    log(f"Offline RPM directory: {output_dir}")
    log(f"Packages: {len(selected)}")
    log(f"RPM size: {total_size / (1024 * 1024):.1f} MiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
