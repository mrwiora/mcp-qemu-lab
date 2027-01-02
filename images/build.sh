#!/bin/bash
# Build one mcp-qemu-lab pool image with mkosi.
#
#   ./build.sh <debian|arch> <minimal|kde> [luks] [native]
#   ./build.sh all            # the default matrix (see MATRIX below)
#
# Output: ../pool/<name>@<date>.qcow2 + .json manifest, and the
# ../pool/<name>.qcow2 / .json symlinks switched atomically to the new version.
# Running VMs keep using the versioned file they were started from.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POOL="${QEMU_LAB_POOL:-$HERE/../pool}"
MKOSI="${MKOSI:-$HERE/../.tools/mkosi/bin/mkosi}"
LOCK="$HERE/.build.lock"

MATRIX=(
    "debian minimal"
    "debian minimal luks"
    "debian kde"
    "arch minimal"
    "arch minimal luks"
    "arch kde"
)

die() { echo "build.sh: $*" >&2; exit 1; }

build_one() {
    local distro="$1" role="$2" luks="" native="" flag
    shift 2
    for flag in "$@"; do
        case "$flag" in
            luks) luks=luks ;;
            native) native=native ;;
            *) die "unknown option '$flag' (expected: luks, native)" ;;
        esac
    done
    case "$distro" in debian|arch) ;; *) die "unknown distro '$distro'";; esac
    case "$role" in minimal|kde) ;; *) die "unknown role '$role'";; esac
    [[ -z "$native" || "$role" == minimal ]] || die "the native boot chain is only built for the minimal role"

    local name="$distro-$role${native:+-native}${luks:+-luks}"
    local version; version="$(date -u +%Y%m%d-%H%M)"
    local versioned="$name@$version"
    local profiles=()
    [[ "$role" != minimal ]] && profiles+=(--profile "$role")
    [[ -n "$luks" ]] && profiles+=(--profile luks)
    [[ -n "$native" ]] && profiles+=(--profile native)
    local initrd="mkosi-initrd (systemd)"
    if [[ -n "$native" ]]; then
        [[ "$distro" == arch ]] && initrd="mkinitcpio (systemd hooks)" || initrd="initramfs-tools"
    fi

    # 1.5 GB: with 1 GB the Arch initrd can fail to unpack ("write error") on a busy host.
    local memory=1536 display=false
    if [[ "$role" == kde ]]; then memory=4096; display=true; fi
    # LUKS2 Argon2id key derivation needs up to 1 GB in the initrd.
    if [[ -n "$luks" && $memory -lt 2048 ]]; then memory=2048; fi
    local passphrase=null
    [[ -n "$luks" ]] && passphrase="\"$(cat "$HERE/luks-passphrase")\""

    echo "==> building $versioned (${profiles[*]:-no profiles})"
    (cd "$HERE" && "$MKOSI" -d "$distro" "${profiles[@]}" --image-id="$name" -f build)

    mkdir -p "$POOL"
    local raw="$HERE/mkosi.output/$name.raw"
    [[ -f "$raw" ]] || die "mkosi did not produce $raw"
    local tmp="$POOL/.$versioned.qcow2.tmp"
    qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$raw" "$tmp"
    chmod 0444 "$tmp"
    mv -f "$tmp" "$POOL/$versioned.qcow2"
    rm -f "$raw"

    cat > "$POOL/.$versioned.json.tmp" <<EOF
{
  "name": "$name",
  "distro": "$distro",
  "role": "$role",
  "version": "$version",
  "firmware": "uefi",
  "secure_boot": false,
  "tpm": false,
  "display": $display,
  "serial_console": "ttyS0",
  "luks": $([[ -n "$luks" ]] && echo true || echo false),
  "luks_passphrase": $passphrase,
  "user": "tester",
  "password": "tester",
  "root_password": "root",
  "keymap": "us",
  "memory_mb": $memory,
  "cpus": 2,
  "disk_gb": 20,
  "qga": true,
  "bootloader": "systemd-boot",
  "initrd": "$initrd",
  "boot_chain": "$([[ -n "$native" ]] && echo native || echo uki)",
  "secure_boot_signed": $([[ -n "$native" ]] && echo false || echo true)$([[ -z "$native" ]] && printf ',\n  "secure_boot_cert_pem": %s' "$(python3 -c 'import json,sys; print(json.dumps(open(sys.argv[1]).read()))' "$HERE/mkosi.crt")")
}
EOF
    mv -f "$POOL/.$versioned.json.tmp" "$POOL/$versioned.json"

    # Atomic symlink switch: create a temp link, then rename over the old one.
    for ext in qcow2 json; do
        ln -sfn "$versioned.$ext" "$POOL/.$name.$ext.lnk"
        mv -Tf "$POOL/.$name.$ext.lnk" "$POOL/$name.$ext"
    done
    echo "==> $POOL/$name.qcow2 -> $versioned.qcow2 ($(du -h "$POOL/$versioned.qcow2" | cut -f1) on disk)"
}

[[ -x "$MKOSI" ]] || die "mkosi not found at $MKOSI (see docs/images.md)"
# git does not keep file modes beyond the executable bit; mkosi requires 0600 here.
chmod 0600 "$HERE/luks-passphrase"
# Secure Boot signing key for this host (systemd-boot + UKI); created once, never committed.
if [[ ! -f "$HERE/mkosi.key" || ! -f "$HERE/mkosi.crt" ]]; then
    echo "==> generating the Secure Boot image signing key (images/mkosi.key, images/mkosi.crt)"
    (cd "$HERE" && "$MKOSI" --genkey-common-name="mcp-qemu-lab image signing key ($(uname -n))" \
        --genkey-valid-days=3650 -f genkey)
fi
chmod 0600 "$HERE/mkosi.key"
command -v qemu-img >/dev/null || die "qemu-img not found"

# One build at a time: mkosi shares its cache and tools tree in this directory.
exec 9>"$LOCK"
flock -n 9 || { echo "build.sh: waiting for another build to finish..." >&2; flock 9; }

if [[ "${1:-}" == all ]]; then
    for entry in "${MATRIX[@]}"; do
        # shellcheck disable=SC2086
        build_one $entry
    done
else
    [[ $# -ge 2 ]] || die "usage: $0 <debian|arch> <minimal|kde> [luks] [native] | all"
    build_one "$@"
fi
