#!/usr/bin/env bash
set -euo pipefail

# Transactional activation of the production WB2A/VDensHO1 profile.
#
# This script is intentionally more conservative than a normal "copy config"
# helper. It pins the known-good upstream splitter revision, self-tests the two
# local runtime patchers before touching installed files, snapshots every file
# it may modify, validates the HA discovery output and rolls back if activation
# fails. Keep new deployment steps inside that transaction model.
#
# Local helper services never replace the splitter as serial-port owner; they
# communicate through the splitter's configured MQTT command/response topics.

CS_REPO="${COMMUNITY_SCRIPTS_REPO:-SaulGoodman1337/optolink}"
CS_REF="${COMMUNITY_SCRIPTS_REF:-optolink-splitter-ha}"
HELPER_REV="2026-11-24-r14-link-recovery"
APP_DIR="/opt/optolink"
VALIDATED_UPSTREAM_REF="c1ee204a1421447721603c5f21c6da7337fdac97"

echo "VDensHO1 profile helper: $HELPER_REV"
echo "Optolink source: $CS_REPO @ $CS_REF"
PROFILE_REL="config/optolink-splitter/vdensho1-20c2-wb2a-homeassistant.py"
PROFILE_NAME="vdensho1-20c2-wb2a-homeassistant.py"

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
if [[ ! -d "$APP_DIR" || ! -f "$APP_DIR/settings_ini.py" ]]; then
  echo "Optolink-Splitter installation not found in $APP_DIR" >&2
  exit 1
fi

if [[ ! -d "$APP_DIR/.git" ]]; then
  echo "Optolink-Splitter checkout has no .git metadata; refusing validated profile activation." >&2
  exit 1
fi

# Existing machines carry intentional local, profile-generated tracked diffs.
# A reset --hard without a pre-reset backup would silently destroy those.
# Snapshot all tracked changes as both a patch and the original file contents.
# The backup is root-only and kept separate from the application checkout.
if systemctl is-active --quiet optolink-hybrid-continuous-canary.service; then
  echo "Refusing upstream reset while a P300 canary is active." >&2
  exit 1
fi
if ! runuser -u optolink -- git -C "$APP_DIR" diff --quiet --exit-code; then
  install -d -m 0700 /var/backups/optolink-update
  old_umask="$(umask)"
  umask 077
  backup="$(mktemp -d /var/backups/optolink-update/before-reset-XXXXXXXX)"
  if ! runuser -u optolink -- git -C "$APP_DIR" diff --binary >"$backup/tracked-changes.patch"; then
    echo "Failed to preserve local patch; refusing upstream reset." >&2
    exit 1
  fi
  if ! runuser -u optolink -- git -C "$APP_DIR" diff --name-only -z |
       tar -C "$APP_DIR" --null -T - -czf "$backup/tracked-files.tar.gz"; then
    echo "Failed to preserve modified files; refusing upstream reset." >&2
    exit 1
  fi
  for relative in settings_ini.py homeassistant_poll_list.py poll_list.py; do
    if [[ -f "$APP_DIR/$relative" ]]; then
      cp -a "$APP_DIR/$relative" "$backup/$relative"
    fi
  done
  runuser -u optolink -- git -C "$APP_DIR" rev-parse HEAD >"$backup/original-commit.txt"
  umask "$old_umask"
  echo "Existing local tracked changes safely archived at $backup"
fi

current_upstream="$(runuser -u optolink -- git -C "$APP_DIR" rev-parse HEAD)"
if [[ "$current_upstream" != "$VALIDATED_UPSTREAM_REF" ]]; then
  echo "Restoring hardware-validated upstream ref $VALIDATED_UPSTREAM_REF..."
  if ! runuser -u optolink -- git -C "$APP_DIR" cat-file -e "$VALIDATED_UPSTREAM_REF^{commit}" 2>/dev/null; then
    runuser -u optolink -- git -C "$APP_DIR" fetch --depth=1 origin "$VALIDATED_UPSTREAM_REF"
  fi
  runuser -u optolink -- git -C "$APP_DIR" reset --hard "$VALIDATED_UPSTREAM_REF"
fi

[[ "$(runuser -u optolink -- git -C "$APP_DIR" rev-parse HEAD)" == "$VALIDATED_UPSTREAM_REF" ]] || {
  echo "Could not activate validated upstream ref $VALIDATED_UPSTREAM_REF." >&2
  exit 1
}
echo "Validated upstream ref: $VALIDATED_UPSTREAM_REF"

STAMP="$(date +%Y%m%d-%H%M%S)"
install -d -m 0755 "$APP_DIR/profiles"

tmp="$(mktemp)"
gfa_patcher_tmp="$(mktemp)"
poll_patcher_tmp="$(mktemp)"
link_patcher_tmp="$(mktemp)"
p300rt_patcher_tmp="$(mktemp)"
pumpguard_patcher_tmp="$(mktemp)"
pumpguard_module_tmp="$(mktemp)"
fanp06_patcher_tmp="$(mktemp)"
fanp06_module_tmp="$(mktemp)"
taktmodel_module_tmp="$(mktemp)"
trap 'rm -f "$tmp" "$gfa_patcher_tmp" "$poll_patcher_tmp" "$link_patcher_tmp" "$p300rt_patcher_tmp" "$pumpguard_patcher_tmp" "$pumpguard_module_tmp" "$fanp06_patcher_tmp" "$fanp06_module_tmp" "$taktmodel_module_tmp"' EXIT

cs_repo_fetch "$PROFILE_REL" "$tmp"
python3 -m py_compile "$tmp"

cs_repo_fetch tools/optolink-apply-vs1-gfa-readonly-patch.py "$gfa_patcher_tmp"
python3 -m py_compile "$gfa_patcher_tmp"

cs_repo_fetch tools/optolink-apply-phased-poll-scheduler-patch.py "$poll_patcher_tmp"
python3 -m py_compile "$poll_patcher_tmp"

cs_repo_fetch tools/optolink-apply-link-recovery-patch.py "$link_patcher_tmp"
python3 -m py_compile "$link_patcher_tmp"

cs_repo_fetch tools/optolink-apply-p300-runtime-patch.py "$p300rt_patcher_tmp"
python3 -m py_compile "$p300rt_patcher_tmp"

cs_repo_fetch tools/optolink-apply-pump-guard-patch.py "$pumpguard_patcher_tmp"
python3 -m py_compile "$pumpguard_patcher_tmp"
cs_repo_fetch config/optolink-splitter/pump_guard.py "$pumpguard_module_tmp"
python3 -m py_compile "$pumpguard_module_tmp"
# learning cycle detection used by pump_guard 2.x (optional import, guard runs without it)
cs_repo_fetch config/optolink-splitter/takt_model.py "$taktmodel_module_tmp"
python3 -m py_compile "$taktmodel_module_tmp"

cs_repo_fetch tools/optolink-apply-fan-p06-patch.py "$fanp06_patcher_tmp"
python3 -m py_compile "$fanp06_patcher_tmp"
cs_repo_fetch config/optolink-splitter/fan_p06.py "$fanp06_module_tmp"
python3 -m py_compile "$fanp06_module_tmp"

# Optolink protocol: VS1 is the default. Permanent P300 (needed for the
# inverted pump RAM override) is selected per host with
#   echo p300 > /etc/optolink/protocol
# Remove the file (or write vs1) and re-run the helper to return to VS1.
OPTOLINK_PROTOCOL_FILE="${OPTOLINK_PROTOCOL_FILE:-/etc/optolink/protocol}"
optolink_protocol="vs1"
if [[ -f "$OPTOLINK_PROTOCOL_FILE" ]]; then
  optolink_protocol="$(tr -d '[:space:]' <"$OPTOLINK_PROTOCOL_FILE" | tr '[:upper:]' '[:lower:]')"
fi
case "$optolink_protocol" in
  vs1|p300) ;;
  *) echo "Unsupported Optolink protocol '$optolink_protocol' in $OPTOLINK_PROTOCOL_FILE (use vs1 or p300)." >&2; exit 1 ;;
esac
echo "Optolink protocol selected: $optolink_protocol"

# Run every patcher's pure self-test before touching the installed profile or
# runtime tree. A broken test fixture must never leave a half-staged deploy.
echo "Preflighting VS1/GFA, phased scheduler and link-recovery patchers..."
"$APP_DIR/venv/bin/python" "$gfa_patcher_tmp" --self-test
"$APP_DIR/venv/bin/python" "$poll_patcher_tmp" --self-test
"$APP_DIR/venv/bin/python" "$link_patcher_tmp" --self-test
"$APP_DIR/venv/bin/python" "$p300rt_patcher_tmp" --self-test
"$APP_DIR/venv/bin/python" "$pumpguard_patcher_tmp" --self-test
"$APP_DIR/venv/bin/python" "$fanp06_patcher_tmp" --self-test
echo "Patcher preflight OK."

cp "$tmp" "$APP_DIR/profiles/$PROFILE_NAME"

cp -a "$APP_DIR/settings_ini.py" "$APP_DIR/settings_ini.py.bak-$STAMP"

# Back up every upstream runtime file modified by the GFA and phased-scheduler
# integrations. The helper must never leave a partially patched runtime tree.
runtime_patch_files=(
  optolinkvs1.py
  vs12_adapter.py
  requests_util.py
  c_polllist.py
  optolinkvs2_switch.py
)
# Seit 2026-12: runtime/ im Repository enthält Upstream c1ee204 mit allen
# Patches als Commits. Ist es vorhanden (Repo-Snapshot oder .deb-Payload),
# werden diese Dateien direkt installiert; die Patcher unten laufen danach
# nur noch als Prüfung (sie sind auf einem fertigen Baum ein No-op, siehe
# tests/test_runtime_tree.py). Alle dabei ersetzten Dateien kommen ins
# Backup und in den Rollback.
runtime_tree=""
if [[ -n "${COMMUNITY_SCRIPTS_ROOT:-}" && -f "${COMMUNITY_SCRIPTS_ROOT}/runtime/optolinkvs2_switch.py" ]]; then
  runtime_tree="${COMMUNITY_SCRIPTS_ROOT}/runtime"
  while IFS= read -r -d '' f; do
    rel="$(basename "$f")"
    [[ "$rel" == "pump_guard.py" || "$rel" == "fan_p06.py" || "$rel" == "takt_model.py" ]] && continue
    [[ " ${runtime_patch_files[*]} " == *" $rel "* ]] || runtime_patch_files+=("$rel")
  done < <(find "$runtime_tree" -maxdepth 1 -name '*.py' -print0 | sort -z)
fi
for rel in "${runtime_patch_files[@]}"; do
  if [[ -f "$APP_DIR/$rel" ]]; then
    cp -a "$APP_DIR/$rel" "$APP_DIR/$rel.bak-$STAMP"
  fi
done
had_pumpguard=0
if [[ -f "$APP_DIR/pump_guard.py" ]]; then
  had_pumpguard=1
  cp -a "$APP_DIR/pump_guard.py" "$APP_DIR/pump_guard.py.bak-$STAMP"
fi
had_taktmodel=0
if [[ -f "$APP_DIR/takt_model.py" ]]; then
  had_taktmodel=1
  cp -a "$APP_DIR/takt_model.py" "$APP_DIR/takt_model.py.bak-$STAMP"
fi
had_fanp06=0
if [[ -f "$APP_DIR/fan_p06.py" ]]; then
  had_fanp06=1
  cp -a "$APP_DIR/fan_p06.py" "$APP_DIR/fan_p06.py.bak-$STAMP"
fi

had_poll=0
had_ha=0
if [[ -f "$APP_DIR/poll_list.py" ]]; then
  had_poll=1
  cp -a "$APP_DIR/poll_list.py" "$APP_DIR/poll_list.py.bak-$STAMP"
fi
if [[ -f "$APP_DIR/homeassistant_poll_list.py" ]]; then
  had_ha=1
  cp -a "$APP_DIR/homeassistant_poll_list.py" "$APP_DIR/homeassistant_poll_list.py.bak-$STAMP"
fi

rollback_profile() {
  echo "Rolling back Optolink profile..." >&2
  cp -a "$APP_DIR/settings_ini.py.bak-$STAMP" "$APP_DIR/settings_ini.py"
  if [[ "$had_poll" == "1" ]]; then
    cp -a "$APP_DIR/poll_list.py.bak-$STAMP" "$APP_DIR/poll_list.py"
  else
    rm -f "$APP_DIR/poll_list.py"
  fi
  if [[ "$had_ha" == "1" ]]; then
    cp -a "$APP_DIR/homeassistant_poll_list.py.bak-$STAMP" "$APP_DIR/homeassistant_poll_list.py"
  else
    rm -f "$APP_DIR/homeassistant_poll_list.py"
  fi
  for rel in "${runtime_patch_files[@]}"; do
    if [[ -f "$APP_DIR/$rel.bak-$STAMP" ]]; then
      cp -a "$APP_DIR/$rel.bak-$STAMP" "$APP_DIR/$rel"
    fi
  done
  chown optolink:optolink "$APP_DIR/settings_ini.py" 2>/dev/null || true
  [[ ! -f "$APP_DIR/poll_list.py" ]] || chown optolink:optolink "$APP_DIR/poll_list.py"
  [[ ! -f "$APP_DIR/homeassistant_poll_list.py" ]] || chown optolink:optolink "$APP_DIR/homeassistant_poll_list.py"
  for rel in "${runtime_patch_files[@]}"; do
    chown optolink:optolink "$APP_DIR/$rel" 2>/dev/null || true
  done
  if [[ "$had_pumpguard" == "1" ]]; then
    cp -a "$APP_DIR/pump_guard.py.bak-$STAMP" "$APP_DIR/pump_guard.py"
  fi
  if [[ "$had_fanp06" == "1" ]]; then
    cp -a "$APP_DIR/fan_p06.py.bak-$STAMP" "$APP_DIR/fan_p06.py"
  fi
  if [[ "$had_taktmodel" == "1" ]]; then
    cp -a "$APP_DIR/takt_model.py.bak-$STAMP" "$APP_DIR/takt_model.py"
  else
    rm -f "$APP_DIR/takt_model.py"
  fi
}

cp "$tmp" "$APP_DIR/homeassistant_poll_list.py"

if [[ -n "$runtime_tree" ]]; then
  echo "Installing patched runtime from $runtime_tree ..."
  for rel in "${runtime_patch_files[@]}"; do
    if [[ -f "$runtime_tree/$rel" ]]; then
      install -m 0644 -o optolink -g optolink "$runtime_tree/$rel" "$APP_DIR/$rel"
    fi
  done
fi

echo "Applying validated read-only VS1 GFA runtime integration..."
if ! "$APP_DIR/venv/bin/python" "$gfa_patcher_tmp" --apply; then
  echo "VS1/GFA runtime integration failed." >&2
  rollback_profile
  exit 1
fi

# Production timing contract for the locally validated read-only GFA path:
# first attempt follows the fast global VS1 cadence; a raw-FF recovery retry
# gets a conservative 150 ms gap. Fail closed if a future patcher revision no
# longer provides exactly this behavior.
if ! python3 - "$APP_DIR/optolinkvs1.py" <<'PY'
import ast
from pathlib import Path
import sys

path = Path(sys.argv[1])
src = path.read_text()
tree = ast.parse(src)

values = {}
for node in tree.body:
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        continue
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if len(targets) != 1 or not isinstance(targets[0], ast.Name):
        continue
    name = targets[0].id
    if name not in {"GFA_FIRST_GAP_SECONDS", "GFA_RETRY_GAP_SECONDS"}:
        continue
    try:
        values[name] = ast.literal_eval(node.value)
    except Exception:
        pass

expected = {
    "GFA_FIRST_GAP_SECONDS": 0.025,
    "GFA_RETRY_GAP_SECONDS": 0.15,
}
if values != expected:
    raise SystemExit(
        "Unexpected GFA timing contract after patch: "
        f"{values!r}, expected {expected!r}"
    )

required = (
    "returned FF on fast attempt; ",
    "recovered on FF retry",
    "quarantined after retry",
)
missing = [marker for marker in required if marker not in src]
if missing:
    raise SystemExit(f"Missing GFA retry/quarantine markers: {missing!r}")

print(
    "GFA timing contract OK: first=0.025s retry=0.15s "
    "with one raw-FF recovery retry"
)
PY
then
  echo "GFA timing contract validation failed." >&2
  rollback_profile
  exit 1
fi

echo "Applying phased poll scheduler..."
if ! "$APP_DIR/venv/bin/python" "$poll_patcher_tmp" --apply; then
  echo "Phased poll scheduler integration failed." >&2
  rollback_profile
  exit 1
fi

# Must run after the phased scheduler: it is pinned to that output layout.
# Keeps the splitter alive while the boiler is unreachable (VS1 link watchdog
# re-opens the serial port; re-start loop backs off instead of exiting).
echo "Applying Optolink link recovery..."
if ! "$APP_DIR/venv/bin/python" "$link_patcher_tmp" --apply; then
  echo "Optolink link recovery integration failed." >&2
  rollback_profile
  exit 1
fi

# Must run after link recovery: pinned to its output. Watchdog/keep-alive for
# both protocols, VS1-only GFA items skipped under P300. VS1 is unchanged.
echo "Applying P300 runtime compatibility..."
if ! "$APP_DIR/venv/bin/python" "$p300rt_patcher_tmp" --apply; then
  echo "P300 runtime integration failed." >&2
  rollback_profile
  exit 1
fi

# Must run after the P300 runtime patch: pinned to its output. The fail-safe
# pump guard only runs in permanent P300 and stays off until Home Assistant
# switches it on (retained openv/pump_guard/enabled/state). Under VS1 the hook
# is inert. E7 must stay persistently coded to 100 %.
echo "Installing fail-safe pump guard..."
install -m 0644 -o optolink -g optolink "$taktmodel_module_tmp" "$APP_DIR/takt_model.py"
install -m 0644 -o optolink -g optolink "$pumpguard_module_tmp" "$APP_DIR/pump_guard.py"
if ! "$APP_DIR/venv/bin/python" "$pumpguard_patcher_tmp" --apply; then
  echo "Pump guard integration failed." >&2
  rollback_profile
  exit 1
fi

# Must run after the pump guard patch: pinned to its output. Real GFA P06 fan
# speed in permanent P300 via short read-only VS1 windows while the flame is
# on (fan_p06.py). Under VS1 the hook is inert; HA can switch it off
# (openv/fan_p06/enabled/set OFF).
echo "Installing VS1-window fan speed reader..."
install -m 0644 -o optolink -g optolink "$fanp06_module_tmp" "$APP_DIR/fan_p06.py"
if ! "$APP_DIR/venv/bin/python" "$fanp06_patcher_tmp" --apply; then
  echo "Fan P06 integration failed." >&2
  rollback_profile
  exit 1
fi

echo "Enabling permanent $optolink_protocol timing and retained MQTT states..."
if ! python3 - "$APP_DIR/settings_ini.py" "$optolink_protocol" <<'PY'
import ast
from pathlib import Path
import sys

path = Path(sys.argv[1])
use_vs1 = sys.argv[2] == "vs1"
src = path.read_text()
tree = ast.parse(src)

values = {}
nodes = {}
for node in tree.body:
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        continue
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if len(targets) != 1 or not isinstance(targets[0], ast.Name):
        continue
    name = targets[0].id
    try:
        values[name] = ast.literal_eval(node.value)
    except Exception:
        pass
    if name in {"vs1protocol", "olbreath", "mqtt_retain", "mqtt_no_redundant"}:
        nodes[name] = node

if values.get("port_vitoconnect") is not None:
    raise SystemExit("Permanent VS1/P300 requires port_vitoconnect=None; refusing profile activation.")
if not {"vs1protocol", "olbreath", "mqtt_retain"} <= set(nodes):
    raise SystemExit("Could not uniquely locate vs1protocol, olbreath and mqtt_retain settings.")

# mqtt_no_redundant=True: unveränderte Werte nicht erneut senden (gemessen
# 2026-12-09: 66 % von 531 Nachrichten/min waren Wiederholungen). Werte sind
# retained, HA und Broker behalten den letzten Stand. Nur setzen, wenn die
# Zeile in settings_ini.py existiert (Upstream-Default ist False).
managed = [("vs1protocol", use_vs1), ("olbreath", 0.025), ("mqtt_retain", True)]
if "mqtt_no_redundant" in nodes:
    managed.append(("mqtt_no_redundant", True))

lines = src.splitlines(keepends=True)
for name, value in managed:
    node = nodes[name]
    if node.lineno != getattr(node, "end_lineno", node.lineno):
        raise SystemExit(f"{name} must be a one-line top-level assignment.")
    old = lines[node.lineno - 1]
    eol = "\r\n" if old.endswith("\r\n") else "\n" if old.endswith("\n") else ""
    lines[node.lineno - 1] = f"{name} = {value!r}{eol}"

out = "".join(lines)
ast.parse(out)
retain_assignments = [
    node for node in ast.parse(out).body
    if isinstance(node, ast.Assign)
    and len(node.targets) == 1
    and isinstance(node.targets[0], ast.Name)
    and node.targets[0].id == "mqtt_retain"
]
if len(retain_assignments) != 1 or ast.literal_eval(retain_assignments[0].value) is not True:
    raise SystemExit("mqtt_retain=True verification failed.")
path.write_text(out)
print("MQTT state retention verified: mqtt_retain = True")
PY
then
  echo "Could not validate VS1 and MQTT-retain settings; rolling back." >&2
  rollback_profile
  exit 1
fi

# c_polllist.py gives poll_list.py precedence. Remove it after creating a
# timestamped backup so the Home Assistant adapter becomes the active source.
rm -f "$APP_DIR/poll_list.py"

chown optolink:optolink   "$APP_DIR/settings_ini.py"   "$APP_DIR/homeassistant_poll_list.py"   "$APP_DIR/profiles/$PROFILE_NAME"
chmod 640   "$APP_DIR/settings_ini.py"   "$APP_DIR/homeassistant_poll_list.py"   "$APP_DIR/profiles/$PROFILE_NAME"

# The upstream HA discovery publisher currently expands %mqtt_listen% only
# for domain-level command_topic values. Our VDensHO1 profile also uses the
# supported Optolink /set topics and expresses them as {mqtt_base}/<dp>/set,
# including item-level command_topic values. Expand both placeholders centrally
# for every generated string field so Home Assistant never receives a literal
# "{mqtt_base}" topic.
publisher="$APP_DIR/homeassistant_publish.py"
python3 - "$publisher" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
src = path.read_text()

patched_marker = '# community-scripts: expand mqtt topic placeholders'
if patched_marker not in src:
    old = '''                if dpaddr_str is not None:
                    for key, value in list(discovery_config.items()):
                        if isinstance(value, str):
                            if "%DpAddr%" in value or "%Length%" in value:
                                discovery_config[key] = (
                                    value.replace("%DpAddr%", dpaddr_str)
                                         .replace("%Length%", str(length))
                                )
'''
    new = '''                # community-scripts: expand mqtt topic placeholders
                for key, value in list(discovery_config.items()):
                    if isinstance(value, str):
                        value = value.replace("{mqtt_base}", mqtt_base)
                        if settings.mqtt_listen is not None:
                            value = value.replace("%mqtt_listen%", settings.mqtt_listen)
                        if dpaddr_str is not None and ("%DpAddr%" in value or "%Length%" in value):
                            value = (
                                value.replace("%DpAddr%", dpaddr_str)
                                     .replace("%Length%", str(length))
                            )
                        discovery_config[key] = value
'''
    if old not in src:
        raise SystemExit(
            "Unsupported upstream homeassistant_publish.py layout; "
            "refusing to publish discovery with unresolved MQTT placeholders."
        )
    path.write_text(src.replace(old, new, 1))
PY

python3 -m py_compile "$publisher"

# Use staged read-backs for all /set writes. Some VDensHO1 state changes are
# visible immediately while others settle a few seconds later. A single
# read-back at 1 s can therefore report a transient value. Re-poll the written
# datapoint several times after the write; this only adds bus traffic when the
# user actually changes a writable control.
mqtt_module="$APP_DIR/mqtt_util.py"
python3 - "$mqtt_module" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
src = path.read_text()
marker = '# community-scripts: staged writable readback'

if marker not in src:
    old = '''        # Ensure the affected datapoint will be refreshed quite soon
        force_delayed(list_index, settings.readback_delay_set)
'''
    new = '''        # community-scripts: staged writable readback
        # Some controller states briefly expose the requested value, then
        # settle, or apply only after several seconds. Publish the real state
        # as soon as possible and confirm it again after settling.
        delays = (0.25, 1.0, 2.5, 5.0)
        for delay in delays:
            force_delayed(list_index, delay)
'''
    if old not in src:
        raise SystemExit(
            "Unsupported upstream mqtt_util.py layout; refusing to patch "
            "writable state read-back handling."
        )
    path.write_text(src.replace(old, new, 1))
PY

python3 -m py_compile "$mqtt_module"

echo "Validating Home Assistant discovery configuration..."
# Validate the generated HA discovery configuration before touching the service.
#
# homeassistant_publish.py applies ha_device["mqtt_delay"] after every entity
# even in console-only mode. With a large discovery profile that artificial
# delay alone can exceed the validation timeout. Override it only for this
# console dry-run; the real MQTT discovery publish keeps its configured delay.
if (
  cd "$APP_DIR"
  timeout 30s runuser -u optolink -- "$APP_DIR/venv/bin/python" -c '
import sys

sys.argv = ["homeassistant_publish.py", "-c"]

import homeassistant_publish

homeassistant_publish.ha_device["mqtt_delay"] = 0
homeassistant_publish.publish_ha_discovery()
'
) > /root/optolink-ha-discovery-dry-run.txt 2>&1; then
  :
else
  rc=$?
  if [[ "$rc" == "124" ]]; then
    echo "Home Assistant discovery dry-run timed out after 30s." >&2
  else
    echo "Home Assistant discovery dry-run failed (exit $rc)." >&2
  fi
  echo "Last dry-run output:" >&2
  tail -n 120 /root/optolink-ha-discovery-dry-run.txt >&2 || true
  rollback_profile
  exit 1
fi

if grep -Fq '"command_topic": "{mqtt_base}' /root/optolink-ha-discovery-dry-run.txt; then
  echo "Home Assistant discovery still contains an unresolved {mqtt_base} command topic." >&2
  rollback_profile
  exit 1
fi

echo "Discovery dry-run OK."
systemctl daemon-reload

optolink_port="$(runuser -u optolink -- "$APP_DIR/venv/bin/python" - <<'PY'
import sys
sys.path.insert(0, "/opt/optolink")
import settings_ini
print(getattr(settings_ini, "port_optolink", None) or "")
PY
)"

serial_ready=0
if [[ -n "$optolink_port" && -c "$optolink_port" ]]; then
  serial_ready=1
fi

if [[ "$serial_ready" == "1" ]]; then
  echo "Configured Optolink serial device: $optolink_port"
  echo "Restarting Optolink-Splitter with VDensHO1 profile..."
  systemctl restart optolink-splitter.service
  sleep 3

  if ! systemctl is-active --quiet optolink-splitter.service; then
    echo "Optolink-Splitter did not stay active with the new profile." >&2
    journalctl -u optolink-splitter.service -n 30 --no-pager >&2 || true
    rollback_profile
    systemctl restart optolink-splitter.service || true
    exit 1
  fi
else
  systemctl stop optolink-splitter.service 2>/dev/null || true
  if [[ -z "$optolink_port" ]]; then
    echo "No port_optolink is configured; profile installed but service left stopped."
  else
    echo "Configured Optolink serial device is not available: $optolink_port"
    echo "Profile installed but service left stopped."
  fi
fi

mqtt_enabled="$(runuser -u optolink -- "$APP_DIR/venv/bin/python" - <<'PY'
import sys
sys.path.insert(0, "/opt/optolink")
import settings_ini
print("1" if getattr(settings_ini, "mqtt_broker", None) else "0")
PY
)"

if [[ "$mqtt_enabled" == "1" && "$serial_ready" == "1" ]]; then
  if systemctl cat optolink-party-emulator.service >/dev/null 2>&1; then
    echo "Starting persistent Party emulation service..."
    systemctl enable optolink-party-emulator.service >/dev/null 2>&1 || true
    systemctl restart optolink-party-emulator.service
    sleep 2
    if systemctl is-active --quiet optolink-party-emulator.service; then
      echo "Party emulation service is active."
    else
      echo "WARNING: Party emulation service did not stay active." >&2
      journalctl -u optolink-party-emulator.service -n 30 --no-pager >&2 || true
    fi
  fi

  if systemctl cat optolink-schedule-manager.service >/dev/null 2>&1; then
    echo "Starting guarded schedule manager..."
    systemctl enable optolink-schedule-manager.service >/dev/null 2>&1 || true
    systemctl restart optolink-schedule-manager.service
    sleep 2
    if systemctl is-active --quiet optolink-schedule-manager.service; then
      echo "Schedule manager is active."
    else
      echo "WARNING: Schedule manager did not stay active." >&2
      journalctl -u optolink-schedule-manager.service -n 30 --no-pager >&2 || true
    fi
  fi

  if systemctl cat optolink-service-programs.service >/dev/null 2>&1; then
    echo "Starting guarded filling/venting service-program manager..."
    systemctl enable optolink-service-programs.service >/dev/null 2>&1 || true
    systemctl restart optolink-service-programs.service
    sleep 2
    if systemctl is-active --quiet optolink-service-programs.service; then
      echo "Filling/venting service-program manager is active."
    else
      echo "WARNING: Filling/venting service-program manager did not stay active." >&2
      journalctl -u optolink-service-programs.service -n 30 --no-pager >&2 || true
    fi
  fi

  if systemctl cat optolink-room-control.service >/dev/null 2>&1; then
    # The service starts with control disabled until switched on in Home
    # Assistant; its persisted configuration survives restarts.
    echo "Starting room-temperature feedback service..."
    systemctl enable optolink-room-control.service >/dev/null 2>&1 || true
    systemctl restart optolink-room-control.service
    sleep 2
    if systemctl is-active --quiet optolink-room-control.service; then
      echo "Room-temperature feedback service is active."
    else
      echo "WARNING: Room-temperature feedback service did not stay active." >&2
      journalctl -u optolink-room-control.service -n 30 --no-pager >&2 || true
    fi
  fi

  echo "Publishing Home Assistant MQTT discovery (timeout 120s)..."
  # Discovery publishing is intentionally non-fatal: the Optolink service
  # remains useful even if Home Assistant/MQTT is temporarily unavailable.
  if timeout 120s runuser -u optolink --       "$APP_DIR/venv/bin/python" "$APP_DIR/homeassistant_publish.py"; then
    echo "Home Assistant MQTT discovery published."

    # Discovery is published after the splitter has already started. New HA
    # entities can therefore miss their first non-retained state message.
    # Clear the splitters MQTT publish cache and force one complete poll after
    # HA has subscribed to the newly created discovery entities.
    echo "Refreshing MQTT states after discovery..."
    if (
      cd "$APP_DIR"
      timeout 20s runuser -u optolink -- ./venv/bin/python - <<'PY'
import time
from c_settings_adapter import settings
from homeassistant_adapter import ha_device
from homeassistant_publish import connect_mqtt

client = connect_mqtt(retries=2, delay=2)
if client is None:
    raise SystemExit(1)

try:
    if not settings.mqtt_listen:
        raise RuntimeError("mqtt_listen is disabled")

    # Remove retained discovery for entities that were disproved by hardware
    # captures and deliberately removed from the active profile.
    ha_prefix = ha_device.get("discovery_prefix") or "homeassistant"
    node_id = ha_device["node_id"]
    obsolete_discovery = [
        ("sensor", "geblaesedrehzahl"),
        # Superseded after live maintenance write testing proved that 0x756C
        # and 0x7570 are custom reference registers, not direct month/hour
        # measurements.
        ("sensor", "wartung_vergangene_zeit_seit_letzter_wartung"),
        ("sensor", "wartung_brennerstunden_seit_letzter_wartung"),
    ]
    for domain, name_id in obsolete_discovery:
        topic = f"{ha_prefix}/{domain}/{node_id}/{name_id}/config"
        client.publish(topic, "", retain=True).wait_for_publish()

    client.publish(settings.mqtt_listen, "reset").wait_for_publish()
    time.sleep(0.5)
    client.publish(settings.mqtt_listen, "forcepoll").wait_for_publish()
    time.sleep(1.0)
finally:
    client.loop_stop()
    client.disconnect()
PY
    )
    then
      echo "MQTT state refresh triggered."
    else
      echo "WARNING: Could not trigger MQTT state refresh; restart optolink-splitter to republish states." >&2
    fi
  else
    rc=$?
    if [[ "$rc" == "124" ]]; then
      echo "WARNING: HA discovery publish timed out after 120s." >&2
    else
      echo "WARNING: HA discovery publish failed (exit $rc)." >&2
    fi
    echo "Optolink remains active. Retry later with:" >&2
    echo "  cd /opt/optolink && ./venv/bin/python homeassistant_publish.py" >&2
  fi
elif [[ "$mqtt_enabled" != "1" ]]; then
  echo "MQTT is disabled in settings_ini.py; discovery was validated but not published."
else
  echo "MQTT is configured, but the Optolink serial device is unavailable: ${optolink_port:-<not configured>}"
  echo "Discovery was validated but not published because the splitter is not running."
fi

echo "VDensHO1/20C2 Home Assistant profile is active."
echo "Active profile: $APP_DIR/homeassistant_poll_list.py"
echo "Discovery dry-run: /root/optolink-ha-discovery-dry-run.txt"
if [[ -f "$APP_DIR/poll_list.py.bak-$STAMP" ]]; then
  echo "Previous poll list backup: $APP_DIR/poll_list.py.bak-$STAMP"
fi
if [[ -f "$APP_DIR/homeassistant_poll_list.py.bak-$STAMP" ]]; then
  echo "Previous HA profile backup: $APP_DIR/homeassistant_poll_list.py.bak-$STAMP"
fi
