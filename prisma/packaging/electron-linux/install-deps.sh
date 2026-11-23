#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
RPM_DIR="$SCRIPT_DIR/rpms"

if [ "$(id -u)" -ne 0 ]; then
  echo "This script must run as root. Use: sudo ./install-deps.sh" >&2
  exit 2
fi

for command_name in rpm yum sha256sum ldconfig; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    echo "Required system command is missing: $command_name" >&2
    exit 2
  fi
done

if [ ! -d "$RPM_DIR" ]; then
  echo "Offline RPM directory is missing: $RPM_DIR" >&2
  exit 2
fi
if [ ! -f "$RPM_DIR/manifest.json" ] || \
    [ ! -f "$RPM_DIR/SHA256SUMS" ] || \
    [ ! -f "$RPM_DIR/RPM-GPG-KEY-CentOS-7" ]; then
  echo "The offline RPM metadata is incomplete: $RPM_DIR" >&2
  exit 2
fi

rpm_count=$(find "$RPM_DIR" -maxdepth 1 -type f -name '*.rpm' | wc -l)
if [ "$rpm_count" -lt 100 ]; then
  echo "The offline RPM set is unexpectedly small ($rpm_count packages)." >&2
  exit 2
fi

if ! rpm -q glibc systemd systemd-libs >/dev/null 2>&1; then
  echo "The target system is not a complete CentOS 7.9 base installation." >&2
  echo "Required base packages: glibc, systemd and systemd-libs." >&2
  exit 2
fi

echo "Verifying the offline RPM checksums..."
(
  cd "$RPM_DIR"
  sha256sum -c SHA256SUMS
)

echo "Importing the CentOS 7 RPM signing key..."
rpm --import "$RPM_DIR/RPM-GPG-KEY-CentOS-7"

echo "Installing desktop runtime RPMs without using any network repository..."
yum -y --disablerepo='*' localinstall "$RPM_DIR"/*.rpm

ldconfig

echo "Offline desktop runtime dependencies were installed successfully."
