#!/usr/bin/env bash
# Baut optolink-splitter-ha_<version>_all.deb aus dem Repository.
#   packaging/build-deb.sh <version> [ausgabeordner]
# Version z. B. 2026.12.09.1+g1a2b3c4 (CI setzt sie automatisch).
set -euo pipefail
VERSION="${1:?Version fehlt}"
OUT="${2:-dist}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PKG=optolink-splitter-ha
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

[[ "$VERSION" =~ ^[0-9][A-Za-z0-9.+~-]*$ ]] || { echo "Ungültige Version: $VERSION" >&2; exit 2; }

PAYLOAD="$STAGE/usr/share/$PKG"
install -d "$PAYLOAD" "$STAGE/usr/sbin" "$STAGE/DEBIAN" "$STAGE/usr/share/doc/$PKG"

# Payload = genau die Teile, die Update/Profil-Skript brauchen. Research,
# Archiv und Doku-Bilder bleiben draußen.
(cd "$REPO" && tar -cf - \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='tools/research' \
    runtime tools config install packaging/requirements.txt packaging/optolink-apt-update.sh) \
  | tar -C "$PAYLOAD" -xf -
rm -f "$PAYLOAD/runtime/install.sh" "$PAYLOAD/runtime/deploy.sh"
echo "$VERSION" > "$PAYLOAD/VERSION"
git -C "$REPO" rev-parse HEAD > "$PAYLOAD/COMMIT" 2>/dev/null || echo unbekannt > "$PAYLOAD/COMMIT"

install -m 0755 "$REPO/packaging/optolink-deploy" "$STAGE/usr/sbin/optolink-deploy"
install -m 0644 "$REPO/runtime/LICENSE" "$STAGE/usr/share/doc/$PKG/copyright"

sed "s/@VERSION@/$VERSION/" "$REPO/packaging/debian/control.in" > "$STAGE/DEBIAN/control"
install -m 0755 "$REPO/packaging/debian/postinst" "$STAGE/DEBIAN/postinst"
echo "Installed-Size: $(du -sk "$STAGE/usr" | cut -f1)" >> "$STAGE/DEBIAN/control"

find "$STAGE" -type d -exec chmod 0755 {} +
find "$PAYLOAD" -type f -exec chmod 0644 {} +
find "$PAYLOAD" -type f \( -name '*.sh' -o -path '*/tools/optolink-*' \) -exec chmod 0755 {} +

mkdir -p "$OUT"
deb="$OUT/${PKG}_${VERSION}_all.deb"
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$deb" >/dev/null
echo "$deb"
