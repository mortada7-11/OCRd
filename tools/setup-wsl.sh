#!/bin/bash
# Installs the system packages, veraPDF, RustFS and promtool that the test suite uses on Ubuntu 24.04.
# Run it as root; it is safe to run again. eval/agents/dev-environment.md has the rest
# of the setup. Keep the packages in step with tools/linux-tests/Dockerfile.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive

apt-get update -qq
# LibreOffice and its sandbox; Pango for WeasyPrint; an Arabic font; Java for veraPDF.
apt-get install -y -qq --no-install-recommends \
    python3 python3-venv \
    libreoffice-writer-nogui bubblewrap util-linux \
    libpango-1.0-0 libpangoft2-1.0-0 fonts-hosny-amiri fonts-dejavu-core \
    default-jre-headless curl unzip gpg gpg-agent ca-certificates

if ! command -v verapdf >/dev/null; then
    # Published at https://docs.verapdf.org/install/
    signer=13DD102B4DD69354D12DE5A83184863278B17FE7
    release=https://software.verapdf.org/releases/verapdf-installer.zip
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    export GNUPGHOME=$work/gnupg
    mkdir -m 700 "$GNUPGHOME"
    mkdir "$work/unpacked"

    curl -fsSL -o "$work/installer.zip" "$release"
    curl -fsSL -o "$work/installer.zip.asc" "$release.asc"
    curl -fsSL https://software.verapdf.org/keys/KEY | gpg --quiet --batch --import
    # The last field of VALIDSIG is the fingerprint of the signer's primary key.
    gpg --batch --status-fd 1 --verify "$work/installer.zip.asc" "$work/installer.zip" \
        > "$work/signature" 2>/dev/null || true
    if ! grep -q "^\[GNUPG:\] VALIDSIG .* $signer\$" "$work/signature"; then
        echo "The veraPDF installer is not signed by $signer; not installing it." >&2
        exit 1
    fi

    unzip -q "$work/installer.zip" -d "$work/unpacked"
    sed 's/\r$//' "$here/linux-tests/verapdf-auto-install.xml" > "$work/auto-install.xml"
    java -jar "$work"/unpacked/verapdf-greenfield-*/verapdf-izpack-installer-*.jar \
        "$work/auto-install.xml"
    ln -sf /opt/verapdf/verapdf /usr/local/bin/verapdf
fi

# The S3-compatible server that the storage tests start.
rustfs_version=1.1.0
rustfs_sha256=09ff3c593fea638645f071605716335203fc10c4fa6ee7b3855dc3be14819068
if ! rustfs --version 2>/dev/null | grep -qF "$rustfs_version"; then
    download=$(mktemp -d)
    curl -fsSL -o "$download/rustfs.zip" \
        "https://github.com/rustfs/rustfs/releases/download/$rustfs_version/rustfs-linux-x86_64-gnu-v$rustfs_version.zip"
    echo "$rustfs_sha256  $download/rustfs.zip" | sha256sum --check --quiet
    unzip -q "$download/rustfs.zip" rustfs -d "$download"
    install -m 755 "$download/rustfs" /usr/local/bin/rustfs
    rm -rf "$download"
fi

# The tool of Prometheus that the tests of the alerts run.
prometheus_version=3.17.0
prometheus_sha256=9a73a05033c76ccec9dba2285eabdd897d347186908fa79417356f915fdb9427
if ! promtool --version 2>/dev/null | grep -qF "version $prometheus_version "; then
    download=$(mktemp -d)
    name=prometheus-$prometheus_version.linux-amd64
    curl -fsSL -o "$download/prometheus.tar.gz" \
        "https://github.com/prometheus/prometheus/releases/download/v$prometheus_version/$name.tar.gz"
    echo "$prometheus_sha256  $download/prometheus.tar.gz" | sha256sum --check --quiet
    tar -xzf "$download/prometheus.tar.gz" -C "$download" "$name/promtool"
    install -m 755 "$download/$name/promtool" /usr/local/bin/promtool
    rm -rf "$download"
fi

soffice --version
bwrap --version
verapdf --version
rustfs --version
promtool --version
