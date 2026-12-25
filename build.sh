#!/usr/bin/env bash
# build.sh — Reproducibly rebuild Ubuntu 26.04's stock Asterisk package with
# Debian's fixed 2016_opus_plc.patch (Debian #1151451 / Ubuntu LP#2053070).
#
# Usage: bash build.sh <out_dir> [--with-source]
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C.UTF-8

OUT_DIR="${1:?usage: build.sh <out_dir> [--with-source]}"
WITH_SOURCE=false
if [[ "${2:-}" == "--with-source" ]]; then
    WITH_SOURCE=true
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PATCH_FILE="$SCRIPT_DIR/patches/2016_opus_plc.patch"
STOCK_VERSION="1:22.5.2~dfsg+~cs6.15.60671435-1"
PATCHED_VERSION="1:22.5.2~dfsg+~cs6.15.60671435-1ubuntu0~aipbx1"

[[ -f "$PATCH_FILE" ]] || { echo "Missing patch file: $PATCH_FILE" >&2; exit 1; }

# Verify strict Debian version ordering: stock < patched < Ubuntu SRU (-1ubuntu0.1)
dpkg --compare-versions "$STOCK_VERSION" lt "$PATCHED_VERSION" \
    || { echo "Invalid version ordering: $STOCK_VERSION >= $PATCHED_VERSION" >&2; exit 1; }
dpkg --compare-versions "$PATCHED_VERSION" lt "1:22.5.2~dfsg+~cs6.15.60671435-1ubuntu0.1" \
    || { echo "Invalid version ordering: $PATCHED_VERSION >= -1ubuntu0.1" >&2; exit 1; }

# Enable deb-src entries on Ubuntu 26.04 (DEB822 ubuntu.sources or legacy sources.list)
if [[ -f /etc/apt/sources.list.d/ubuntu.sources ]]; then
    sed -i -E 's/^Types:[[:space:]]*deb[[:space:]]*$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources
fi
if [[ -f /etc/apt/sources.list ]]; then
    sed -i -E 's/^#[[:space:]]*deb-src /deb-src /' /etc/apt/sources.list
fi

apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    dpkg-dev devscripts quilt debhelper ca-certificates fakeroot
apt-get build-dep -y -qq asterisk

mkdir -p "$OUT_DIR"
OUT_ABS="$(cd "$OUT_DIR" && pwd)"
ARCH="$(dpkg --print-architecture)"

# shellcheck disable=SC1091
. /etc/os-release
OS_ID="${ID:-ubuntu}"
OS_VER="${VERSION_ID:-26.04}"

WORK="$(mktemp -d /tmp/aipbx-asterisk-build.XXXXXX)"
trap 'rm -rf -- "$WORK"' EXIT

cd "$WORK"
apt-get source --download-only asterisk
DSC_FILE="$(ls asterisk_*.dsc | head -n1)"
[[ -n "$DSC_FILE" ]] || { echo "No asterisk .dsc downloaded" >&2; exit 1; }

dpkg-source --skip-patches -x "$DSC_FILE" src
cd "$WORK/src"

CUR_VER="$(dpkg-parsechangelog -S Version)"
if [[ "$CUR_VER" != "$STOCK_VERSION" ]]; then
    echo "Expected stock Ubuntu 26.04 asterisk version $STOCK_VERSION, got $CUR_VER." >&2
    echo "Ubuntu may have shipped an SRU already — verify LP#2053070 before updating!" >&2
    exit 1
fi

STOCK_PATCH="debian/patches/2016_opus_plc.patch"
[[ -f "$STOCK_PATCH" ]] || { echo "Expected stock patch $STOCK_PATCH not found" >&2; exit 1; }
if grep -q 'PLC_MAX_SEQNO_GAP' "$STOCK_PATCH" && grep -q 'native_plc' "$STOCK_PATCH"; then
    echo "Stock Ubuntu patch already includes PLC_MAX_SEQNO_GAP and native_plc!" >&2
    exit 1
fi

# Save human-readable diff of our exact single-patch change
diff -u "$STOCK_PATCH" "$PATCH_FILE" > "$OUT_ABS/2016_opus_plc.patch.diff" || true

# Replace ONLY 2016_opus_plc.patch with Debian 1:24.0.0's fixed version
cp "$PATCH_FILE" "$STOCK_PATCH"

# Apply the full Debian patch series cleanly with zero rejects
QUILT_PATCHES=debian/patches quilt push -a

# Verify the fix actually landed in main/translate.c
grep -q 'PLC_MAX_SEQNO_GAP' main/translate.c \
    || { echo "PLC_MAX_SEQNO_GAP missing from main/translate.c after quilt push" >&2; exit 1; }
grep -q 'path->t->native_plc' main/translate.c \
    || { echo "path->t->native_plc missing from main/translate.c after quilt push" >&2; exit 1; }

# Bump Debian changelog to 1:22.5.2~dfsg+~cs6.15.60671435-1ubuntu0~aipbx1
DEBFULLNAME="AiPBX Maintainers" DEBEMAIL="maintainers@aipbx.bid" \
    dch --newversion "$PATCHED_VERSION" --distribution resolute --force-distribution \
    "Backport fixed 2016_opus_plc.patch from Debian 1:24.0.0 (native_plc guard + PLC_MAX_SEQNO_GAP 50) to fix one-way transcoded audio and one-sided MixMonitor recordings (Debian #1151451, LP: #2053070). Sorts below Ubuntu -1ubuntu0.1 so official SRUs upgrade cleanly."

# Pop patches before dpkg-source -b if building corresponding GPL-2.0 source package
if $WITH_SOURCE; then
    QUILT_PATCHES=debian/patches quilt pop -a
    cd "$WORK"
    dpkg-source -b src
    # Bundle corresponding GPL-2.0 source package in a single tar so original Debian
    # filenames containing ~ and + are preserved intact across GitHub Releases.
    tar -cf "$OUT_ABS/asterisk-22.5.2-ubuntu2604-aipbx1-source.tar" \
        asterisk_*ubuntu0~aipbx*.dsc \
        asterisk_*.orig*.tar.* \
        asterisk_*ubuntu0~aipbx*.debian.tar.*
    cd "$WORK/src"
fi

# Build binary packages (no debug symbol packages, live RTP tests run separately)
DEB_BUILD_OPTIONS="nocheck noddebs parallel=$(nproc)" dpkg-buildpackage -b -us -uc

cd "$WORK"
MANIFEST="$OUT_ABS/manifest-${ARCH}.tsv"
: > "$MANIFEST"

shopt -s nullglob
for deb in asterisk_*.deb asterisk-*.deb; do
    # Skip debug symbols and huge offline doxygen docs (not depended on via = binary:Version)
    case "$deb" in
        *-dbgsym_*|asterisk-doc_*) continue ;;
    esac
    pkg="$(dpkg-deb -f "$deb" Package)"
    ver="$(dpkg-deb -f "$deb" Version)"
    deb_arch="$(dpkg-deb -f "$deb" Architecture)"
    [[ "$ver" == "$PATCHED_VERSION" ]] || { echo "Unexpected version in $deb: $ver" >&2; exit 1; }
    # Use GitHub-Release-safe filenames (no ~ or + that GitHub rewrites to . / %2B);
    # dpkg/apt read the exact Debian version from the .deb internal control metadata.
    safe_deb="${pkg}_22.5.2-ubuntu2604-aipbx1_${deb_arch}.deb"
    cp "$deb" "$OUT_ABS/$safe_deb"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
        "$STOCK_VERSION" "$PATCHED_VERSION" "$OS_ID" "$OS_VER" "$deb_arch" "$pkg" "$safe_deb" >> "$MANIFEST"
done

LC_ALL=C sort -u -o "$MANIFEST" "$MANIFEST"
echo "Built packages for $ARCH:"
cat "$MANIFEST"
