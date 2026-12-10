#!/usr/bin/env bash
# `update` im Paketbetrieb: holt die neueste Version von optolink-splitter-ha
# aus dem apt-Repo. Das Einspielen (Backup, Neustart, Gesundheitsprüfung,
# Rollback) erledigt optolink-deploy im postinst des Pakets.
#
#   update                 nur den Splitter aktualisieren
#   update --system        zusätzlich alle Debian-Pakete (apt-get upgrade)
#   update --version VER   bestimmte Version installieren (Rollback)
#   update --list          verfügbare Versionen zeigen
set -euo pipefail
PKG=optolink-splitter-ha
export DEBIAN_FRONTEND=noninteractive

[[ $EUID -eq 0 ]] || exec sudo -n "$0" "$@"

case "${1:-}" in
  --list)
    apt-get update -qq
    apt-cache madison "$PKG"
    exit 0 ;;
  --version)
    ver="${2:?Version fehlt}"
    apt-get update -qq
    apt-get install -y --allow-downgrades "$PKG=$ver"
    exit 0 ;;
  --system)
    apt-get update
    apt-get upgrade -y
    exit 0 ;;
  "")
    apt-get update -qq
    before="$(dpkg-query -W -f='${Version}' "$PKG" 2>/dev/null || echo none)"
    apt-get install -y --only-upgrade "$PKG"
    after="$(dpkg-query -W -f='${Version}' "$PKG")"
    if [[ "$before" == "$after" ]]; then
      echo "$PKG ist aktuell ($after)."
    else
      echo "$PKG: $before -> $after"
    fi
    exit 0 ;;
  *)
    sed -n '2,10p' "$0"; exit 2 ;;
esac
