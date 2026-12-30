#!/bin/bash
set -euo pipefail

# scripts/ci-build-iso.sh - Builds the ISO inside a privileged archlinux container (CI only).
# Leaves the split ISO, its checksums and RELEASE_NOTES.md in OUT_DIR.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
OUT_DIR="${OUT_DIR:-${PROJECT_ROOT}/dist}"
BUILD_DIR="/build"
PROFILE_DIR="${BUILD_DIR}/profile"
REPO_DIR="${BUILD_DIR}/local-repo"
AUR_PACKAGES=(spotify antigravity-ide)

[ -f /.dockerenv ] || { echo "Error: run this inside a disposable container." >&2; exit 1; }

pacman-key --init
pacman -Syu --noconfirm --needed archiso base-devel git

install -d -m 755 "$BUILD_DIR" "$OUT_DIR"
# Build from a copy so the versioned profile is never modified
cp -a "${PROJECT_ROOT}/archiso/profile" "$PROFILE_DIR"
rm -rf "${PROFILE_DIR}/local-repo"
sed -i "s|^Server = file://.*/local-repo$|Server = file://${REPO_DIR}|" "${PROFILE_DIR}/pacman.conf"
grep -qx "Server = file://${REPO_DIR}" "${PROFILE_DIR}/pacman.conf"
# The terminal installer takes PortProton from the ISO (git-ignored copy)
install -Dm644 "${PROJECT_ROOT}/binaries/built/apps/portproton.pkg.tar.zst" \
    "${PROFILE_DIR}/airootfs/opt/yukios-installer/binaries/built/apps/portproton.pkg.tar.zst"

# pacman resolves the profile's Include= paths on the build host
cp "${PROFILE_DIR}"/airootfs/etc/pacman.d/{blackarch,cachyos,cachyos-v3}-mirrorlist /etc/pacman.d/

# AUR PKGBUILDs are third-party code: build them as an unprivileged user without sudo.
# Both only repackage upstream binaries, so makepkg needs no dependencies (--nodeps).
useradd -m builder
install -d -o builder "$REPO_DIR"
for pkg in "${AUR_PACKAGES[@]}"; do
    runuser -u builder -- git clone --depth 1 "https://aur.archlinux.org/${pkg}.git" "/home/builder/${pkg}"
    # Import the signing key the PKGBUILD points to; makepkg still checks it against validpgpkeys
    key_url=$(grep -o 'https://download\.spotify\.com/debian/pubkey_[0-9A-F]*\.gpg' "/home/builder/${pkg}/PKGBUILD" | head -n 1 || true)
    if [ -n "$key_url" ]; then
        curl -fsSL "$key_url" | runuser -u builder -- gpg --import
    fi
    (cd "/home/builder/${pkg}" && runuser -u builder -- env PKGDEST="$REPO_DIR" makepkg --nodeps --noconfirm)
done
repo-add "${REPO_DIR}/yukios-local.db.tar.gz" "${REPO_DIR}"/*.pkg.tar.zst

mkarchiso -v -r -w "${BUILD_DIR}/work" -o "$OUT_DIR" "$PROFILE_DIR"

cd "$OUT_DIR"
iso=$(ls -- *.iso)
sha256sum "$iso" > SHA256SUMS
# GitHub release assets must be under 2 GiB
split -b 1900M -d "$iso" "${iso}.part-"
rm "$iso"
sha256sum "${iso}".part-* >> SHA256SUMS
cat > RELEASE_NOTES.md <<NOTES
La ISO va partida en trozos porque GitHub limita cada archivo a 2 GiB. Descarga todos los \`.part-*\` y \`SHA256SUMS\`, y luego:

\`\`\`sh
cat ${iso}.part-* > ${iso}
sha256sum -c SHA256SUMS
\`\`\`

Borrador: la ISO incluye software propietario (Spotify, Antigravity IDE, Discord). Revisa las licencias antes de publicarlo.
NOTES
