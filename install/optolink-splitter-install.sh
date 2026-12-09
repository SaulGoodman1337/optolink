#!/usr/bin/env bash

# Copyright (c) 2026
# License: MIT
# Source: https://github.com/philippoo66/optolink-splitter
#
# Runs inside a newly created LXC. This script builds the initial upstream
# splitter installation, lays down the local production helpers/units and then
# uses the same profile-activation helper as normal updates. Machine-specific
# values remain in /opt/optolink/settings_ini.py and are not stored in Git.
#
# Fresh installs intentionally start with mqtt_broker=None. MQTT-backed helper
# services are therefore installed but left inactive until the operator
# configures MQTT and runs the normal production updater.

CS_REPO="${COMMUNITY_SCRIPTS_REPO:-SaulGoodman1337/optolink}"
CS_REF="${COMMUNITY_SCRIPTS_REF:-optolink-splitter-ha}"

cs_repo_fetch() {
  local rel="${1:?repo-relative path}"
  local dest="${2:?destination}"

  if [[ -n "${COMMUNITY_SCRIPTS_ROOT:-}" && -f "${COMMUNITY_SCRIPTS_ROOT}/$rel" ]]; then
    cp "${COMMUNITY_SCRIPTS_ROOT}/$rel" "$dest"
    return 0
  fi

  # Prefer the public raw endpoint. This deliberately ignores stale saved
  # credentials when the repository is public.
  if curl -fsSL "https://raw.githubusercontent.com/$CS_REPO/$CS_REF/$rel" -o "$dest"; then
    return 0
  fi

  rm -f "$dest"
  if [[ -n "${COMMUNITY_SCRIPTS_GITHUB_TOKEN:-}" ]]; then
    curl -fsSL \
      -H "Authorization: Bearer $COMMUNITY_SCRIPTS_GITHUB_TOKEN" \
      -H "Accept: application/vnd.github.raw+json" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      "https://api.github.com/repos/$CS_REPO/contents/$rel?ref=$CS_REF" \
      -o "$dest"
    return 0
  fi

  return 1
}
install_private_update() {
  local target="${1:?ct script path}"
  install -d -m 0755 /usr/local/lib/community-scripts
  cs_repo_fetch tools/private-update.sh /usr/local/lib/community-scripts/private-update.sh
  chmod 755 /usr/local/lib/community-scripts/private-update.sh
  cat >/etc/community-scripts-private.conf <<EOF_PRIVATE_UPDATE
COMMUNITY_SCRIPTS_REPO=$CS_REPO
COMMUNITY_SCRIPTS_REF=$CS_REF
COMMUNITY_SCRIPTS_TARGET=$target
EOF_PRIVATE_UPDATE
  chmod 600 /etc/community-scripts-private.conf
  ln -sf /usr/local/lib/community-scripts/private-update.sh /usr/bin/update
}

source /dev/stdin <<<"$FUNCTIONS_FILE_PATH"
color
verb_ip6
catch_errors
setting_up_container
network_check
update_os

msg_info "Installing dependencies"
$STD apt-get install -y \
  ca-certificates \
  curl \
  openssl \
  git \
  python3 \
  python3-venv
msg_ok "Installed dependencies"

msg_info "Creating Optolink service account"
if ! id optolink >/dev/null 2>&1; then
  useradd --system --home-dir /opt/optolink --shell /usr/sbin/nologin optolink
fi
usermod -aG dialout optolink
msg_ok "Created Optolink service account"

msg_info "Installing Optolink-Splitter"
git clone --depth=1 https://github.com/philippoo66/optolink-splitter.git /opt/optolink
chown -R optolink:optolink /opt/optolink
runuser -u optolink -- python3 -m venv /opt/optolink/venv
runuser -u optolink -- /opt/optolink/venv/bin/pip install --upgrade pip setuptools wheel
runuser -u optolink -- /opt/optolink/venv/bin/pip install pyserial paho-mqtt websockets
msg_ok "Installed Optolink-Splitter"

msg_info "Preparing configuration"
cp /opt/optolink/settings_ini.py.example /opt/optolink/settings_ini.py

cs_repo_fetch config/optolink-splitter/vdensho1-20c2-wb2a-homeassistant.py /opt/optolink/homeassistant_poll_list.py
python3 -m py_compile /opt/optolink/homeassistant_poll_list.py
rm -f /opt/optolink/poll_list.py

sed -i \
  -e "s|^port_vitoconnect = .*|port_vitoconnect = None             # Optional second serial adapter, e.g. '/dev/ttyUSB1'|" \
  -e 's|^mqtt_broker = .*|mqtt_broker = None                     # Set to "host:1883" to enable MQTT|' \
  -e 's|^mqtt_topic = .*|mqtt_topic = "openv"|' \
  -e 's|^mqtt_listen = .*|mqtt_listen = "openv/cmnd"|' \
  -e 's|^mqtt_respond = .*|mqtt_respond = "openv/resp"|' \
  -e 's|^mqtt_fstr = .*|mqtt_fstr = "{dpname}"|' \
  /opt/optolink/settings_ini.py

cs_repo_fetch tools/optolink-apply-vdensho1-ha-profile.sh /usr/local/bin/optolink-apply-vdensho1-ha-profile
chmod 755 /usr/local/bin/optolink-apply-vdensho1-ha-profile


# Shared maintenance core plus guarded CLI/API frontends.
cs_repo_fetch config/optolink-splitter/optolink_maintenance_core.py /opt/optolink/optolink_maintenance_core.py
chmod 644 /opt/optolink/optolink_maintenance_core.py
chown optolink:optolink /opt/optolink/optolink_maintenance_core.py

cs_repo_fetch tools/optolink-maintenance.py /usr/local/bin/optolink-maintenance
chmod 750 /usr/local/bin/optolink-maintenance
chown root:root /usr/local/bin/optolink-maintenance
ln -sf /usr/local/bin/optolink-maintenance /usr/bin/optolink-maintenance

cs_repo_fetch tools/optolink-maintenance-api.py /usr/local/bin/optolink-maintenance-api
chmod 750 /usr/local/bin/optolink-maintenance-api
chown root:optolink /usr/local/bin/optolink-maintenance-api

cs_repo_fetch tools/wb2a-schedule-probe.py /usr/local/bin/wb2a-schedule-probe
chmod 750 /usr/local/bin/wb2a-schedule-probe
chown root:root /usr/local/bin/wb2a-schedule-probe
ln -sf /usr/local/bin/wb2a-schedule-probe /usr/bin/wb2a-schedule-probe

cs_repo_fetch tools/optolink-schedule-manager.py /usr/local/bin/optolink-schedule-manager
chmod 755 /usr/local/bin/optolink-schedule-manager
chown root:root /usr/local/bin/optolink-schedule-manager

cs_repo_fetch tools/optolink-party-emulator.py /usr/local/bin/optolink-party-emulator
chmod 755 /usr/local/bin/optolink-party-emulator
chown root:root /usr/local/bin/optolink-party-emulator

cs_repo_fetch tools/optolink-clock-sync.py /usr/local/bin/optolink-clock-sync
chmod 755 /usr/local/bin/optolink-clock-sync
chown root:root /usr/local/bin/optolink-clock-sync
/usr/local/bin/optolink-clock-sync --self-test

cs_repo_fetch tools/optolink-service-programs.py /usr/local/bin/optolink-service-programs
chmod 755 /usr/local/bin/optolink-service-programs
chown root:root /usr/local/bin/optolink-service-programs
/usr/local/bin/optolink-service-programs --self-test

cs_repo_fetch tools/optolink-room-control.py /usr/local/bin/optolink-room-control
chmod 755 /usr/local/bin/optolink-room-control
chown root:root /usr/local/bin/optolink-room-control
/usr/local/bin/optolink-room-control --self-test
cs_repo_fetch tools/optolink-mag-tpms.py /usr/local/bin/optolink-mag-tpms
chmod 755 /usr/local/bin/optolink-mag-tpms
chown root:root /usr/local/bin/optolink-mag-tpms
/usr/local/bin/optolink-mag-tpms --self-test
cs_repo_fetch tools/optolink-abgleich.py /usr/local/bin/optolink-abgleich
chmod 755 /usr/local/bin/optolink-abgleich
chown root:root /usr/local/bin/optolink-abgleich
/usr/local/bin/optolink-abgleich --self-test
cs_repo_fetch tools/optolink-tuya-local-watch.py /usr/local/bin/optolink-tuya-local-watch
chmod 755 /usr/local/bin/optolink-tuya-local-watch
chown root:root /usr/local/bin/optolink-tuya-local-watch
/usr/local/bin/optolink-tuya-local-watch --self-test



cs_repo_fetch config/optolink-splitter/optolink-party-emulator.service /etc/systemd/system/optolink-party-emulator.service
chmod 644 /etc/systemd/system/optolink-party-emulator.service
chown root:root /etc/systemd/system/optolink-party-emulator.service

cs_repo_fetch config/optolink-splitter/optolink-schedule-manager.service /etc/systemd/system/optolink-schedule-manager.service
chmod 644 /etc/systemd/system/optolink-schedule-manager.service
chown root:root /etc/systemd/system/optolink-schedule-manager.service

cs_repo_fetch config/optolink-splitter/optolink-maintenance-api.service /etc/systemd/system/optolink-maintenance-api.service
chmod 644 /etc/systemd/system/optolink-maintenance-api.service
chown root:root /etc/systemd/system/optolink-maintenance-api.service

cs_repo_fetch config/optolink-splitter/optolink-clock-sync.service /etc/systemd/system/optolink-clock-sync.service
chmod 644 /etc/systemd/system/optolink-clock-sync.service
chown root:root /etc/systemd/system/optolink-clock-sync.service

cs_repo_fetch config/optolink-splitter/optolink-clock-sync.timer /etc/systemd/system/optolink-clock-sync.timer
chmod 644 /etc/systemd/system/optolink-clock-sync.timer
chown root:root /etc/systemd/system/optolink-clock-sync.timer

cs_repo_fetch config/optolink-splitter/optolink-service-programs.service /etc/systemd/system/optolink-service-programs.service
chmod 644 /etc/systemd/system/optolink-service-programs.service
chown root:root /etc/systemd/system/optolink-service-programs.service

cs_repo_fetch config/optolink-splitter/optolink-room-control.service /etc/systemd/system/optolink-room-control.service
chmod 644 /etc/systemd/system/optolink-room-control.service
chown root:root /etc/systemd/system/optolink-room-control.service
cs_repo_fetch config/optolink-splitter/optolink-mag-tpms.service /etc/systemd/system/optolink-mag-tpms.service
chmod 644 /etc/systemd/system/optolink-mag-tpms.service
chown root:root /etc/systemd/system/optolink-mag-tpms.service
cs_repo_fetch config/optolink-splitter/optolink-abgleich.service /etc/systemd/system/optolink-abgleich.service
chmod 644 /etc/systemd/system/optolink-abgleich.service
chown root:root /etc/systemd/system/optolink-abgleich.service
cs_repo_fetch config/optolink-splitter/optolink-tuya-local-watch.service /etc/systemd/system/optolink-tuya-local-watch.service
chmod 644 /etc/systemd/system/optolink-tuya-local-watch.service
chown root:root /etc/systemd/system/optolink-tuya-local-watch.service

cs_repo_fetch config/optolink-splitter/vcontrol-mapping.md /root/optolink-vcontrol-mapping.md

chown optolink:optolink /opt/optolink/settings_ini.py /opt/optolink/homeassistant_poll_list.py
touch /opt/optolink/.maintenance.lock
chown optolink:optolink /opt/optolink/.maintenance.lock
chmod 660 /opt/optolink/.maintenance.lock
chmod 640 /opt/optolink/settings_ini.py /opt/optolink/homeassistant_poll_list.py
msg_ok "Prepared VDensHO1/20C2 Home Assistant configuration"

msg_info "Creating systemd service"
cs_repo_fetch config/optolink-splitter/optolink-splitter.service /etc/systemd/system/optolink-splitter.service
chmod 644 /etc/systemd/system/optolink-splitter.service
chown root:root /etc/systemd/system/optolink-splitter.service

cat <<'EOF_PORTS' >/usr/local/bin/optolink-ports
#!/usr/bin/env bash
set -e
printf '%s\n' 'Serial devices visible inside this LXC:'
ls -l /dev/serial/by-id 2>/dev/null || true
ls -l /dev/ttyUSB* /dev/ttyACM* 2>/dev/null || true
printf '\npyserial detection:\n'
exec /opt/optolink/venv/bin/python /opt/optolink/list_ports.py
EOF_PORTS
chmod 755 /usr/local/bin/optolink-ports

systemctl daemon-reload
systemctl enable optolink-splitter.service
# Fresh installs intentionally start with mqtt_broker=None. Install the API
# unit now but leave it disabled until MQTT is configured and the updater runs.
systemctl disable --now optolink-maintenance-api.service >/dev/null 2>&1 || true
systemctl disable --now optolink-clock-sync.timer >/dev/null 2>&1 || true
systemctl disable --now optolink-service-programs.service >/dev/null 2>&1 || true

msg_info "Activating validated VDensHO1 permanent-VS1 profile"
if COMMUNITY_SCRIPTS_REPO="$CS_REPO" \
   COMMUNITY_SCRIPTS_REF="$CS_REF" \
   COMMUNITY_SCRIPTS_GITHUB_TOKEN="${COMMUNITY_SCRIPTS_GITHUB_TOKEN:-}" \
   /usr/local/bin/optolink-apply-vdensho1-ha-profile; then
  msg_ok "Activated validated VDensHO1 permanent-VS1 profile"
else
  msg_error "Could not activate validated VDensHO1 permanent-VS1 profile"
  exit 1
fi

# The Party emulator is enabled by the VDensHO1 profile helper once MQTT is
# configured. The fresh installation intentionally leaves it disabled because
# mqtt_broker defaults to None.
msg_ok "Created systemd service"

msg_info "Checking configured serial adapter"
optolink_port="$(runuser -u optolink -- /opt/optolink/venv/bin/python - <<'PY_PORT'
import sys
sys.path.insert(0, "/opt/optolink")
import settings_ini
print(getattr(settings_ini, "port_optolink", None) or "")
PY_PORT
)"

if [[ -n "$optolink_port" && -c "$optolink_port" ]]; then
  if ! runuser -u optolink -- test -r "$optolink_port" || ! runuser -u optolink -- test -w "$optolink_port"; then
    msg_warn "$optolink_port is present but the optolink service user cannot read/write it"
    stat -Lc 'Device permissions: %A owner=%U group=%G uid=%u gid=%g' "$optolink_port" || true
    id optolink || true
    msg_warn "Fix the serial-device permissions on the Proxmox host, then restart the container/service"
  fi

  systemctl start optolink-splitter.service
  sleep 2
  if systemctl is-active --quiet optolink-splitter.service; then
    msg_ok "Optolink-Splitter is running on $optolink_port"
  else
    msg_warn "Service was started but did not stay active; check serial-device permissions and configuration"
    journalctl -u optolink-splitter.service -n 20 --no-pager || true
  fi
else
  msg_warn "Configured Optolink serial device is unavailable: ${optolink_port:-<not configured>}"
  msg_warn "Pass through the configured adapter, then run: systemctl start optolink-splitter"
fi

motd_ssh
customize
cleanup_lxc
install_private_update tools/optolink-splitter-update.sh
