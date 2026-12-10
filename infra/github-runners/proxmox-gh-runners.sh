#!/usr/bin/env bash
# shellcheck disable=SC2317
# ---------------------------------------------------------------------------
# Selbst gehostete GitHub-Actions-Runner als LXC auf Proxmox VE
#
# Erzeugt RUNNER_COUNT Debian-13-LXC (Standard: über das community-scripts
# Debian-Skript, Fallback: direkt per pct), installiert darin den
# GitHub-Actions-Runner, registriert ihn bei den Repos aus REPOS und richtet
# ihn als systemd-Dienst ein. Docker ist optional (DOCKER=1, Standard), weil
# frenck/action-home-assistant (ha-config-CI) das HA-Image per Docker startet.
#
# Aufruf auf dem Proxmox-Host als root:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/SaulGoodman1337/optolink/main/infra/github-runners/proxmox-gh-runners.sh)"
#
# Der GitHub-Token (Fine-grained PAT, "Administration: Read and write" auf
# den Repos aus REPOS) wird interaktiv abgefragt oder per GH_PAT übergeben.
# Er bleibt auf dem Host: in die Container gelangen nur die kurzlebigen
# Registrierungs-Tokens (1 h gültig), die nach der Registrierung gelöscht
# werden.
#
# Idempotent: vorhandene eigene Container (Tag gh-runner + passender
# Hostname) werden nur ergänzt (fehlende Pakete/Runner), bereits registrierte
# Runner bleiben unangetastet. Eine belegte CTID mit fremdem Container führt
# zum Abbruch, bevor irgendetwas angelegt wird. Es wird nie etwas gelöscht.
# ---------------------------------------------------------------------------

main() {
set -Eeuo pipefail

# ---------------------------- Einstellungen --------------------------------
# Alles per Umgebungsvariable überschreibbar, z. B.
#   RUNNER_COUNT=2 CTID_START=960 bash -c "$(curl -fsSL …)"
REPOS="${REPOS:-SaulGoodman1337/ha-config}"   # Leerzeichen-getrennt, owner/repo
RUNNER_COUNT="${RUNNER_COUNT:-4}"
CTID_START="${CTID_START:-950}"               # CTIDs CTID_START … +RUNNER_COUNT-1
HOSTNAME_PREFIX="${HOSTNAME_PREFIX:-gh-runner}" # gh-runner-1 … gh-runner-4
BASE="${BASE:-community}"                     # community | pct
CPU="${CPU:-2}"
RAM="${RAM:-2048}"                            # MiB (HA-Check braucht ~1 GB)
SWAP="${SWAP:-1024}"                          # MiB (nur BASE=pct)
DISK="${DISK:-24}"                            # GiB, HA-Image braucht ~2-3 GB je Version
STORAGE="${STORAGE:-local-zfs}"               # Rootfs-Storage
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}" # Storage für das Debian-Template
BRIDGE="${BRIDGE:-vmbr0}"
VLAN="${VLAN:-}"                              # leer = kein VLAN-Tag
NET="${NET:-dhcp}"                            # dhcp oder z. B. 192.0.2.90/24 (nur bei RUNNER_COUNT=1 sinnvoll)
GATEWAY="${GATEWAY:-}"
DNS="${DNS:-}"                                # leer = vom Host
DOCKER="${DOCKER:-1}"                         # 1 = Docker im LXC (nesting+keyctl)
EXTRA_LABELS="${EXTRA_LABELS:-proxmox}"       # self-hosted,linux,x64 setzt GitHub selbst
RUNNER_USER="${RUNNER_USER:-runner}"
RUNNER_VERSION="${RUNNER_VERSION:-latest}"    # oder z. B. 2.338.2
ALLOW_PUBLIC="${ALLOW_PUBLIC:-0}"             # 1 = auch öffentliche Repos (Sicherheitsrisiko!)
DRY_RUN="${DRY_RUN:-0}"                       # 1 = nur anzeigen, nichts ändern
CS_URL="${CS_URL:-https://raw.githubusercontent.com/community-scripts/ProxmoxVE/main/ct/debian.sh}"
GH_API="${GH_API:-https://api.github.com}"
TAG="gh-runner"

# ------------------------------ Hilfen -------------------------------------
c_ok=$'\e[32m'; c_warn=$'\e[33m'; c_err=$'\e[31m'; c_dim=$'\e[2m'; c_off=$'\e[0m'
info() { printf '%s==>%s %s\n' "$c_dim" "$c_off" "$*"; }
ok()   { printf '%s[ok]%s %s\n' "$c_ok" "$c_off" "$*"; }
warn() { printf '%s[warnung]%s %s\n' "$c_warn" "$c_off" "$*" >&2; }
die()  { printf '%s[fehler]%s %s\n' "$c_err" "$c_off" "$*" >&2; exit 1; }
run()  { if [[ "$DRY_RUN" == 1 ]]; then printf '%s[dry-run]%s %s\n' "$c_dim" "$c_off" "$*"; else "$@"; fi; }

WORK="$(mktemp -d /run/gh-runners.XXXXXX)"
chmod 700 "$WORK"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT
trap 'die "Abbruch in Zeile $LINENO (Befehl: $BASH_COMMAND)"' ERR

# --------------------------- Vorbedingungen --------------------------------
[[ $EUID -eq 0 ]] || die "Bitte als root auf dem Proxmox-Host ausführen."
command -v pct >/dev/null || die "pct nicht gefunden: kein Proxmox-VE-Host?"
command -v curl >/dev/null || die "curl fehlt."
[[ "$RUNNER_COUNT" =~ ^[1-9][0-9]*$ ]] || die "RUNNER_COUNT ungültig: $RUNNER_COUNT"
[[ "$CTID_START" =~ ^[1-9][0-9]{2,8}$ ]] || die "CTID_START ungültig: $CTID_START"
[[ "$BASE" == community || "$BASE" == pct ]] || die "BASE muss community oder pct sein."
[[ -z "$VLAN" || "$VLAN" =~ ^[0-9]+$ ]] || die "VLAN ungültig: $VLAN"
if [[ "$NET" != dhcp && "$RUNNER_COUNT" -gt 1 ]]; then
  die "Feste IP (NET=$NET) geht nur mit RUNNER_COUNT=1; für mehrere Runner NET=dhcp und DHCP-Reservierungen nutzen."
fi
read -r -a REPO_LIST <<<"$REPOS"
[[ ${#REPO_LIST[@]} -gt 0 ]] || die "REPOS ist leer."
for r in "${REPO_LIST[@]}"; do
  [[ "$r" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || die "Repo-Name ungültig: $r"
done

labels="$EXTRA_LABELS"
[[ "$DOCKER" == 1 && ",$labels," != *,docker,* ]] && labels="${labels:+$labels,}docker"

# ------------------------ Container-Plan prüfen ----------------------------
# Für jeden Slot: neu | eigen (ergänzen) | fremd (Abbruch, nichts tun)
declare -a SLOT_ID SLOT_HOST SLOT_STATE
for ((i = 1; i <= RUNNER_COUNT; i++)); do
  id=$((CTID_START + i - 1))
  host="${HOSTNAME_PREFIX}-${i}"
  SLOT_ID[i]=$id; SLOT_HOST[i]=$host
  # Cluster-weit prüfen (pve + pve02): /etc/pve/nodes/*/{lxc,qemu-server}/<id>.conf
  conf="$(compgen -G "/etc/pve/nodes/*/lxc/${id}.conf" || true)"
  if compgen -G "/etc/pve/nodes/*/qemu-server/${id}.conf" >/dev/null; then
    die "CTID $id ist eine VM. Bitte CTID_START anders wählen (z. B. CTID_START=$((CTID_START + 100)))."
  elif [[ -z "$conf" ]]; then
    SLOT_STATE[i]=neu
  elif grep -qE "^hostname: ${host}\$" "$conf" && grep -qE "^tags:.*\b${TAG}\b" "$conf"; then
    if [[ "$conf" != /etc/pve/nodes/"$(hostname)"/* ]]; then
      die "Runner-Container $id liegt auf einem anderen Knoten ($conf). Skript dort ausführen oder CTID_START ändern."
    fi
    SLOT_STATE[i]=eigen
  else
    die "CTID $id ist belegt durch einen fremden Container ($conf). Nichts geändert. Bitte CTID_START anders wählen."
  fi
done

info "Plan (Knoten $(hostname)):"
for ((i = 1; i <= RUNNER_COUNT; i++)); do
  printf '    CT %s  %-14s %s\n' "${SLOT_ID[i]}" "${SLOT_HOST[i]}" "${SLOT_STATE[i]}"
done
printf '    Repos: %s | Labels: self-hosted,linux,x64,%s | %s CPU, %s MiB, %s GiB auf %s | %s%s | Basis: %s\n' \
  "$REPOS" "$labels" "$CPU" "$RAM" "$DISK" "$STORAGE" "$BRIDGE" "${VLAN:+ VLAN $VLAN}" "$BASE"

# ----------------------------- GitHub-Token --------------------------------
GH_PAT="${GH_PAT:-}"
if [[ -z "$GH_PAT" ]]; then
  [[ -r /dev/tty ]] || die "Kein Terminal: GH_PAT als Umgebungsvariable übergeben."
  printf 'GitHub Fine-grained PAT (Administration: Read and write auf %s): ' "$REPOS" >/dev/tty
  IFS= read -rs GH_PAT </dev/tty
  printf '\n' >/dev/tty
fi
[[ -n "$GH_PAT" ]] || die "Kein Token angegeben."
# Header-Datei statt -H "Authorization: …": Token taucht nicht in ps auf
hdr="$WORK/auth.hdr"
( umask 077; printf 'Authorization: Bearer %s\n' "$GH_PAT" >"$hdr" )
unset GH_PAT

gh_api() { # gh_api METHOD PATH -> JSON auf stdout
  curl -fsS -X "$1" -H @"$hdr" -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" "$GH_API$2"
}
json_str() { sed -n "s/.*\"$1\": *\"\\([^\"]*\\)\".*/\\1/p" | head -n1; }

declare -A REG_TOKEN
for r in "${REPO_LIST[@]}"; do
  meta="$(gh_api GET "/repos/$r" 2>/dev/null)" || die "Repo $r nicht lesbar: Token prüfen (Repository access muss $r enthalten)."
  if grep -qE '"private": *false' <<<"$meta" && [[ "$ALLOW_PUBLIC" != 1 ]]; then
    die "$r ist öffentlich. Selbst gehostete Runner an öffentlichen Repos führen Code aus fremden Fork-PRs in deinem Netz aus; öffentliche Repos haben ohnehin kostenlose GitHub-Runner. Abbruch (ALLOW_PUBLIC=1 erzwingt es)."
  fi
  if [[ "$DRY_RUN" == 1 ]]; then
    REG_TOKEN[$r]="DRYRUN"
  else
    tok="$(gh_api POST "/repos/$r/actions/runners/registration-token" 2>/dev/null | json_str token)" \
      || die "Registrierungs-Token für $r abgelehnt: PAT braucht 'Administration: Read and write'."
    [[ -n "$tok" ]] || die "Leerer Registrierungs-Token für $r."
    REG_TOKEN[$r]="$tok"
  fi
  ok "Registrierungs-Token für $r geholt"
done

# --------------------------- Container anlegen -----------------------------
cs_create() { # cs_create ID HOST
  local id=$1 host=$2 script="$WORK/debian.sh"
  [[ -s "$script" ]] || curl -fsSL "$CS_URL" -o "$script"
  # community-scripts ohne Rückfragen: mode=default + PHS_SILENT, alle Werte als var_*
  local diag=/usr/local/community-scripts/diagnostics
  if [[ ! -f "$diag" ]]; then mkdir -p "${diag%/*}"; printf 'DIAGNOSTICS=no\n' >"$diag"; fi
  run env mode=default PHS_SILENT=1 \
    var_ctid="$id" var_hostname="$host" var_cpu="$CPU" var_ram="$RAM" var_disk="$DISK" \
    var_os=debian var_version=13 var_unprivileged=1 var_nesting=1 var_keyctl="$DOCKER" \
    var_brg="$BRIDGE" var_vlan="$VLAN" var_net="$NET" var_gateway="$GATEWAY" var_ns="$DNS" \
    var_container_storage="$STORAGE" var_template_storage="$TEMPLATE_STORAGE" \
    var_tags="$TAG" var_ssh=no var_verbose=no \
    bash "$script" </dev/null
}

pct_create() { # pct_create ID HOST
  local id=$1 host=$2 tmpl
  run pveam update >/dev/null || warn "pveam update fehlgeschlagen, nutze vorhandene Liste"
  tmpl="$(pveam available --section system | awk '{print $2}' | grep -E '^debian-13-standard_.*_amd64\.tar\.zst$' | sort -V | tail -n1)"
  [[ -n "$tmpl" ]] || die "Kein debian-13-standard-Template gefunden."
  pveam list "$TEMPLATE_STORAGE" | grep -q "$tmpl" || run pveam download "$TEMPLATE_STORAGE" "$tmpl"
  local ip="ip=$NET"; [[ "$NET" != dhcp && -n "$GATEWAY" ]] && ip+=",gw=$GATEWAY"
  local netopt="name=eth0,bridge=$BRIDGE,$ip${VLAN:+,tag=$VLAN}"
  local feat="nesting=1"; [[ "$DOCKER" == 1 ]] && feat+=",keyctl=1"
  run pct create "$id" "$TEMPLATE_STORAGE:vztmpl/$tmpl" --hostname "$host" \
    --cores "$CPU" --memory "$RAM" --swap "$SWAP" --rootfs "$STORAGE:$DISK" \
    --net0 "$netopt" ${DNS:+--nameserver "$DNS"} --unprivileged 1 --features "$feat" \
    --onboot 1 --tags "$TAG" --ostype debian --start 1
}

ensure_features() { # nesting/keyctl nachziehen, falls fehlen (nur eigene CTs)
  local id=$1 want="nesting=1" cur
  [[ "$DOCKER" == 1 ]] && want+=",keyctl=1"
  cur="$(pct config "$id" | sed -n 's/^features: //p')"
  if [[ "$DOCKER" == 1 && "$cur" != *keyctl=1* ]] || [[ "$cur" != *nesting=1* ]]; then
    info "CT $id: setze features $want (Neustart)"
    run pct set "$id" --features "$want"
    run pct reboot "$id"
  fi
  run pct set "$id" --onboot 1
}

wait_online() { # wartet auf Netz im Container
  local id=$1 n
  [[ "$DRY_RUN" == 1 ]] && return 0
  [[ "$(pct status "$id")" == *running* ]] || pct start "$id"
  for ((n = 0; n < 60; n++)); do
    pct exec "$id" -- sh -c 'getent hosts api.github.com >/dev/null 2>&1' && return 0
    sleep 2
  done
  die "CT $id hat nach 120 s kein Netz/DNS."
}

# ------------------------- Installation im Container -----------------------
write_guest_script() {
cat >"$WORK/guest.sh" <<'GUEST'
#!/usr/bin/env bash
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive
TOKFILE=/root/.gh-reg-tokens
trap 'rm -f "$TOKFILE"' EXIT
log() { printf '    [%s] %s\n' "$(hostname)" "$*"; }

pkgs=(curl ca-certificates git jq sudo tar gzip xz-utils zstd unzip rsync
      python3 python3-venv python3-pip pipx shellcheck dpkg-dev apt-utils fakeroot)
[[ "$DOCKER" == 1 ]] && pkgs+=(docker.io)
missing=()
for p in "${pkgs[@]}"; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'ok installed' || missing+=("$p"); done
if ((${#missing[@]})); then
  log "Pakete: ${missing[*]}"
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends "${missing[@]}" >/dev/null
fi

id -u "$RUNNER_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$RUNNER_USER"
if [[ "$DOCKER" == 1 ]]; then
  systemctl enable --now docker >/dev/null 2>&1
  usermod -aG docker "$RUNNER_USER"
  # Wöchentlich alte Images/Container aufräumen (HA-Images sind groß)
  cat >/etc/systemd/system/gh-runner-docker-prune.service <<'EOF'
[Unit]
Description=Docker-Aufräumen für GitHub-Runner
[Service]
Type=oneshot
ExecStart=/usr/bin/docker system prune -af --filter until=336h
EOF
  cat >/etc/systemd/system/gh-runner-docker-prune.timer <<'EOF'
[Unit]
Description=Wöchentliches Docker-Aufräumen
[Timer]
OnCalendar=Sun 04:00
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now gh-runner-docker-prune.timer >/dev/null 2>&1
  if ! docker run --rm busybox:stable true >/dev/null 2>&1; then
    log "WARNUNG: 'docker run' im LXC schlägt fehl. Proxmox-Host aktualisieren (pve-container/lxc-pve, runc-Sysctl-Problem) und features nesting=1,keyctl=1 prüfen."
  fi
fi

# Docker-Container schreiben als root in den Workspace (z. B. HA-Config-Check).
# Damit actions/checkout beim nächsten Job aufräumen kann, setzen Job-Hooks
# die Rechte zurück. Eng begrenzte sudo-Regel nur für dieses Skript.
install -d -m 755 /usr/local/lib/gh-runner
cat >/usr/local/sbin/gh-runner-fix-perms <<EOF
#!/bin/sh
for d in /opt/actions-runner/*/_work; do
  [ -d "\$d" ] && chown -R $RUNNER_USER:$RUNNER_USER "\$d"
done
exit 0
EOF
chmod 755 /usr/local/sbin/gh-runner-fix-perms
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/gh-runner-fix-perms\n' "$RUNNER_USER" >/etc/sudoers.d/gh-runner
chmod 440 /etc/sudoers.d/gh-runner
cat >/usr/local/lib/gh-runner/job-hook.sh <<'EOF'
#!/bin/sh
sudo -n /usr/local/sbin/gh-runner-fix-perms || true
EOF
chmod 755 /usr/local/lib/gh-runner/job-hook.sh

# Runner-Paket holen (einmal, mit SHA-256 aus den Release-Notes)
dist=/opt/actions-runner/.dist
install -d -m 755 /opt/actions-runner "$dist"
if [[ "$RUNNER_VERSION" == latest ]]; then
  rel="$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest)"
else
  rel="$(curl -fsSL "https://api.github.com/repos/actions/runner/releases/tags/v${RUNNER_VERSION#v}")"
fi
ver="$(jq -r .tag_name <<<"$rel")"; ver="${ver#v}"
tgz="$dist/actions-runner-linux-x64-$ver.tar.gz"
if [[ ! -s "$tgz" ]]; then
  log "Lade Runner $ver"
  curl -fsSL -o "$tgz.part" "https://github.com/actions/runner/releases/download/v$ver/actions-runner-linux-x64-$ver.tar.gz"
  sha="$(jq -r .body <<<"$rel" | sed -n 's/.*<!-- BEGIN SHA linux-x64 -->\([0-9a-f]\{64\}\)<!-- END SHA linux-x64 -->.*/\1/p')"
  if [[ -n "$sha" ]]; then
    echo "$sha  $tgz.part" | sha256sum -c --quiet - || { rm -f "$tgz.part"; echo "SHA-256 falsch" >&2; exit 1; }
  else
    log "WARNUNG: keine SHA-256 in den Release-Notes gefunden, Prüfung übersprungen"
  fi
  mv "$tgz.part" "$tgz"
fi

while read -r repo token; do
  [[ -n "$repo" ]] || continue
  dir="/opt/actions-runner/${repo//\//-}"
  if [[ -f "$dir/.runner" ]]; then
    log "$repo: bereits registriert, unverändert"
    continue
  fi
  install -d -o "$RUNNER_USER" -g "$RUNNER_USER" "$dir"
  tar -xzf "$tgz" -C "$dir"
  chown -R "$RUNNER_USER:$RUNNER_USER" "$dir"
  "$dir/bin/installdependencies.sh" >/dev/null || log "WARNUNG: installdependencies.sh meldet Fehler (libicu/lttng prüfen)"
  log "$repo: registriere als $(hostname) [$LABELS]"
  sudo -u "$RUNNER_USER" -H "$dir/config.sh" --unattended \
    --url "https://github.com/$repo" --token "$token" \
    --name "$(hostname)" --labels "$LABELS" --work _work --replace >/dev/null
  {
    echo "ACTIONS_RUNNER_HOOK_JOB_STARTED=/usr/local/lib/gh-runner/job-hook.sh"
    echo "ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/usr/local/lib/gh-runner/job-hook.sh"
  } >>"$dir/.env"
  (cd "$dir" && ./svc.sh install "$RUNNER_USER" >/dev/null && ./svc.sh start >/dev/null)
  log "$repo: Dienst läuft ($(cd "$dir" && ./svc.sh status | grep -m1 -oE 'active \(running\)|inactive|failed' || echo '?'))"
done <"$TOKFILE"
GUEST
}

write_guest_script
for ((i = 1; i <= RUNNER_COUNT; i++)); do
  id=${SLOT_ID[i]}; host=${SLOT_HOST[i]}
  info "CT $id ($host)"
  if [[ "${SLOT_STATE[i]}" == neu ]]; then
    if [[ "$BASE" == community ]]; then
      cs_create "$id" "$host" || die "community-scripts-Lauf für CT $id fehlgeschlagen (Fallback: BASE=pct)."
      if [[ "$DRY_RUN" != 1 ]]; then
        # Absicherung: community-scripts weicht bei belegter ID aus – das darf nicht passieren
        pct config "$id" 2>/dev/null | grep -qE "^hostname: ${host}\$" \
          || die "CT $id wurde nicht wie erwartet angelegt; bitte 'pct list' prüfen."
        grep -qE "^tags:.*\b${TAG}\b" "/etc/pve/lxc/${id}.conf" || pct set "$id" --tags "community-script;$TAG"
      fi
    else
      pct_create "$id" "$host"
    fi
    ok "CT $id angelegt"
  fi
  [[ "$DRY_RUN" == 1 ]] || ensure_features "$id"
  wait_online "$id"

  tokfile="$WORK/tokens.$id"
  ( umask 077; for r in "${REPO_LIST[@]}"; do printf '%s %s\n' "$r" "${REG_TOKEN[$r]}"; done >"$tokfile" )
  run pct push "$id" "$WORK/guest.sh" /root/gh-runner-setup.sh --perms 700
  run pct push "$id" "$tokfile" /root/.gh-reg-tokens --perms 600
  rm -f "$tokfile"
  run pct exec "$id" -- env DOCKER="$DOCKER" RUNNER_USER="$RUNNER_USER" \
    RUNNER_VERSION="$RUNNER_VERSION" LABELS="$labels" bash /root/gh-runner-setup.sh
  ok "CT $id fertig"
done

# ------------------------------- Kontrolle ---------------------------------
if [[ "$DRY_RUN" != 1 ]]; then
  info "Runner laut GitHub:"
  for r in "${REPO_LIST[@]}"; do
    gh_api GET "/repos/$r/actions/runners?per_page=100" \
      | grep -oE "\"name\": *\"${HOSTNAME_PREFIX}-[^\"]*\"|\"status\": *\"[^\"]*\"" | paste - - | sed "s|^|    $r  |"
  done
fi
ok "Fertig. Workflows mit  runs-on: [self-hosted, linux, proxmox]  nutzen diese Runner."
}

main "$@"
