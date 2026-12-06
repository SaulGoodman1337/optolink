#!/opt/optolink/venv/bin/python
"""Abgleich-Assistent: hydraulic balancing advice per radiator -> Home Assistant.

The presetting rings (Voreinstellung) on the thermostatic valve inserts can only
be turned by hand. This service tells you which ring to turn and in which
direction, from data Home Assistant already has:

* valve opening of the smart radiator thermostat (``sensor.<raum>_ventil_...``),
* room setpoint and room temperature (climate entity, optional wall sensor),
* whether the heating circuit is actually heating (pump output of the boiler).

Every ``interval_minutes`` it reads the Home Assistant history of the last
``window_hours`` (REST ``/api/history/period``), samples it on a 5 minute grid
and keeps only samples where the heating circuit pump runs. Per radiator it
publishes (MQTT discovery device "Hydraulischer Abgleich"):

* ``ventil_mittel``      mean valve opening while heating (%)
* ``ventil_offen``       share of time the valve is >= 90 % open (%)
* ``abweichung``         mean room temperature minus target (K)
* ``unter_soll``         share of time more than 0.5 K below target (%)
* ``aufheizrate``        mean warm-up rate while below target (K/h)
* ``stunden``            evaluated heating hours
* ``empfehlung``         "+1", "-1", "OK", "Daten sammeln" ...
* ``begruendung``        short German explanation

and a number entity ``voreinstellung`` (current ring position, 0.5 steps) per
radiator. Changing that number marks "ring turned now": the evaluation then
only uses data after the change, so each +/-1 step is judged on its own.

Target temperature: the thermostat setpoint. Setpoints >= ``force_open_c``
(e.g. 30.5 degC used to force a valve fully open so the boiler room control
leads) are not a real target; then the boiler's current room setpoint
(``reference_setpoint``) is used and the valve opening is ignored for the
advice, only the temperature counts.

A whole-house sensor ``gesamt`` says whether the heating curve rather than the
rings is the problem (most rooms undersupplied, or all valves mostly closed).

Read-only towards Home Assistant and the boiler: it never writes a thermostat,
a helper or a boiler value. Configuration ``/etc/optolink/abgleich.json``::

    {
      "rooms": [
        {"id": "dario", "name": "Dario", "climate": "climate.dario",
         "valve": "sensor.dario_ventil_offnungsgrad",
         "temperature": "sensor.temperaturdario_temperature"}   # optional
      ],
      "heating_active": "binary_sensor.vitodens_200_wb2a_heizkreis_m1_pumpe_ausgang",
      "reference_setpoint": "sensor.vitodens_200_wb2a_heizkreis_m1_raumsolltemperatur_aktuell",
      "window_hours": 48, "min_hours": 12, "interval_minutes": 15,
      "force_open_c": 28, "ha_url": "http://homeassistant:8123"   # optional
    }
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request

APP_DIR = "/opt/optolink"
CONFIG_FILE = os.environ.get("OPTOLINK_ABGLEICH_CONFIG", "/etc/optolink/abgleich.json")
TOKEN_FILE = "/etc/optolink/ha-token"
STATE_DIR = os.environ.get("OPTOLINK_ABGLEICH_STATE_DIR", "/var/lib/optolink-abgleich")
STEP_S = 300
DEFAULTS = {
    "heating_active": "binary_sensor.vitodens_200_wb2a_heizkreis_m1_pumpe_ausgang",
    "reference_setpoint": "sensor.vitodens_200_wb2a_heizkreis_m1_raumsolltemperatur_aktuell",
    "window_hours": 48,
    "min_hours": 12,
    "interval_minutes": 15,
    "force_open_c": 28.0,
}
UNDER_K = 0.5
OVER_K = 1.0


# --------------------------------------------------------------------------- #
# history handling
# --------------------------------------------------------------------------- #
def _ts(text: str) -> float:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _num(value) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


class Series:
    """Step function (value holds until the next change)."""

    def __init__(self, points: list[tuple[float, object]]):
        self.points = sorted(points, key=lambda p: p[0])
        self._i = 0

    def at(self, t: float):
        """Value at t; calls must come with non-decreasing t."""
        pts = self.points
        if not pts or t < pts[0][0]:
            return None
        while self._i + 1 < len(pts) and pts[self._i + 1][0] <= t:
            self._i += 1
        return pts[self._i][1]


def series_from_history(rows: list[dict], attr: str | None = None) -> Series:
    pts = []
    for r in rows or []:
        when = r.get("last_updated") or r.get("last_changed")
        if not when:
            continue
        if attr is None:
            val = r.get("state")
        else:
            val = (r.get("attributes") or {}).get(attr)
            if r.get("state") in ("unavailable", "unknown"):
                val = None
        pts.append((_ts(when), val))
    return Series(pts)


def sample_room(start: float, end: float, *, active: Series, valve: Series, setpoint: Series,
                temp: Series, reference: Series, force_open_c: float) -> list[dict]:
    """Grid samples (only while heating) with valve, target, temp, forced flag."""
    out = []
    t = start - start % STEP_S + STEP_S
    while t <= end:
        a = active.at(t)
        v, sp, tp, ref = _num(valve.at(t)), _num(setpoint.at(t)), _num(temp.at(t)), _num(reference.at(t))
        if a == "on" and tp is not None and sp is not None:
            forced = sp >= force_open_c
            target = ref if forced else sp
            if target is not None and target >= 10:
                out.append({"t": t, "valve": v, "target": target, "temp": tp, "forced": forced})
        t += STEP_S
    return out


def evaluate(samples: list[dict], min_hours: float) -> dict:
    """Metrics + advice for one radiator from heating-only samples."""
    hours = len(samples) * STEP_S / 3600
    res = {"stunden": round(hours, 1), "ventil_mittel": None, "ventil_offen": None,
           "abweichung": None, "unter_soll": None, "aufheizrate": None,
           "zwangsoffen": None}
    if not samples:
        res.update(empfehlung="Daten sammeln", begruendung="Noch keine Heizphase im Zeitraum.")
        return res
    valves = [s["valve"] for s in samples if s["valve"] is not None]
    dev = [s["temp"] - s["target"] for s in samples]
    forced_share = sum(1 for s in samples if s["forced"]) / len(samples)
    res["zwangsoffen"] = round(forced_share * 100)
    if valves:
        res["ventil_mittel"] = round(sum(valves) / len(valves), 1)
        res["ventil_offen"] = round(sum(1 for v in valves if v >= 90) / len(valves) * 100)
    res["abweichung"] = round(sum(dev) / len(dev), 2)
    under = sum(1 for d in dev if d < -UNDER_K) / len(dev) * 100
    over = sum(1 for d in dev if d > OVER_K) / len(dev) * 100
    res["unter_soll"] = round(under)
    # warm-up rate: consecutive samples 5 min apart while below target
    rates = []
    for a, b in zip(samples, samples[1:]):
        if b["t"] - a["t"] == STEP_S and a["temp"] < a["target"] - 0.3:
            rates.append((b["temp"] - a["temp"]) * 3600 / STEP_S)
    if len(rates) >= 6:
        res["aufheizrate"] = round(sum(rates) / len(rates), 2)

    if hours < min_hours:
        res.update(empfehlung="Daten sammeln",
                   begruendung=f"Erst {hours:.1f} von {min_hours:g} h Heizbetrieb ausgewertet.")
        return res
    vm, vo = res["ventil_mittel"], res["ventil_offen"]
    forced = forced_share >= 0.5
    if forced or vm is None:
        # valve is held open by a 30 degC setpoint: only temperature counts
        if under >= 25:
            res.update(empfehlung="+1", begruendung=(
                f"Ventil zwangsweise offen, trotzdem {under:.0f} % der Zeit "
                f"> {UNDER_K} K unter Soll. Voreinstellung höher."))
        elif over >= 50 and res["abweichung"] > OVER_K:
            res.update(empfehlung="-1", begruendung=(
                f"Ventil zwangsweise offen, Raum im Mittel {res['abweichung']:+.1f} K über Soll. "
                "Voreinstellung kleiner."))
        else:
            res.update(empfehlung="OK", begruendung="Temperatur passt (Ventil zwangsweise offen).")
        return res
    if vo >= 50 and under >= 25:
        res.update(empfehlung="+1", begruendung=(
            f"Ventil {vo} % der Zeit ganz offen und {under:.0f} % der Zeit unter Soll: "
            "zu wenig Durchfluss. Voreinstellung höher."))
    elif vm >= 75 and under >= 15:
        res.update(empfehlung="+1", begruendung=(
            f"Ventil im Mittel {vm:.0f} % offen, Raum oft unter Soll. Voreinstellung höher."))
    elif vm <= 20 and under <= 5:
        res.update(empfehlung="-1", begruendung=(
            f"Ventil im Mittel nur {vm:.0f} % offen und Raum warm genug: "
            "bekommt zu viel Wasser. Voreinstellung kleiner."))
    else:
        res.update(empfehlung="OK", begruendung=f"Ventil im Mittel {vm:.0f} % offen, Soll wird erreicht.")
    return res


def overall(results: dict[str, dict]) -> dict:
    rated = {k: r for k, r in results.items() if r.get("empfehlung") in ("+1", "-1", "OK")}
    plus = [k for k, r in rated.items() if r["empfehlung"] == "+1"]
    minus = [k for k, r in rated.items() if r["empfehlung"] == "-1"]
    vms = [r["ventil_mittel"] for r in rated.values()
           if r.get("ventil_mittel") is not None and not (r.get("zwangsoffen") or 0) >= 50]
    out = {"bewertet": len(rated), "plus": len(plus), "minus": len(minus),
           "ventil_spanne": round(max(vms) - min(vms), 1) if len(vms) >= 2 else None}
    if not rated:
        out.update(status="Daten sammeln", hinweis="Noch kein Heizkörper mit genug Heizstunden.")
    elif len(rated) >= 3 and len(plus) / len(rated) >= 0.6:
        out.update(status="Heizkurve zu niedrig", hinweis=(
            "Die meisten Räume sind unterversorgt. Erst Heizkurve/Niveau anheben, "
            "dann Voreinstellungen beurteilen."))
    elif not plus and vms and max(vms) < 50:
        out.update(status="Heizkurve kann runter", hinweis=(
            "Alle Ventile sind meist weit zu. Heizkurve (Niveau) um 1-2 K senken spart Gas."))
    elif plus or minus:
        out.update(status="Voreinstellung anpassen", hinweis=(
            f"{len(plus)}x höher, {len(minus)}x kleiner. Pro Durchgang nur eine Stufe, "
            "dann mindestens einen Tag beobachten."))
    else:
        out.update(status="Ausgeglichen", hinweis="Alle bewerteten Heizkörper liegen im Zielbereich.")
    return out


# --------------------------------------------------------------------------- #
# Thermostat offset (Homematic TEMPERATURE_OFFSET, MASTER)
# --------------------------------------------------------------------------- #
OFFSET_MIN_INTERVAL_S = 24 * 3600


def parse_offset(text) -> float | None:
    """'0.5K' / '-0.5K' (climate attribute temperature_offset) -> float."""
    if text is None:
        return None
    try:
        return float(str(text).rstrip("K").strip())
    except ValueError:
        return None


def offset_plan(results: dict[str, dict], current: dict[str, float | None], cfg: dict,
                last_change: dict[str, float], now: float) -> dict[str, dict]:
    """Planned offset per room. One step per room and day, at most +-limit.

    -1 (room too warm, valve low): offset up, the thermostat reads warmer and closes earlier.
    +1 (room too cold): offset down, the thermostat reads colder and keeps the valve open longer.
    Holds when the room is >1 K below target, when the valve is already fully open for +1,
    when the setpoint is forced (valve held open by 30 degC) or when no advice exists.
    """
    limit = float(cfg.get("limit_k", 3.5))
    step = float(cfg.get("step_k", 0.5))
    plan = {}
    for rid, room in cfg.get("offset_rooms", {}).items():
        res = results.get(rid)
        cur = current.get(rid)
        entry = {"ist": cur, "ziel": cur, "grund": "", "schreiben": False}
        plan[rid] = entry
        if res is None or cur is None:
            entry["grund"] = "keine Daten"
            continue
        if (res.get("zwangsoffen") or 0) >= 50:
            entry["grund"] = "Soll zwangsweise offen, Offset ohne Wirkung"
            continue
        emp = res.get("empfehlung")
        if emp == "+1":
            if (res.get("ventil_offen") or 0) >= 90:
                entry["grund"] = "Ventil schon ganz offen, Offset wirkt nicht"
                continue
            if (res.get("abweichung") or 0) <= -1.0:
                entry["grund"] = "mehr als 1 K unter Soll, halten"
                continue
            target = max(-limit, round(cur - step, 2))
        elif emp == "-1":
            if (res.get("abweichung") or 0) <= -1.0:
                entry["grund"] = "mehr als 1 K unter Soll, halten"
                continue
            target = min(limit, round(cur + step, 2))
        else:
            entry["grund"] = "OK, halten"
            continue
        if target == cur:
            entry["grund"] = "Grenze erreicht"
            continue
        if now - last_change.get(rid, 0) < OFFSET_MIN_INTERVAL_S:
            entry["grund"] = "letzte Änderung weniger als 24 h her"
            continue
        entry.update(ziel=target, schreiben=True,
                     grund=f"{emp}: Offset {cur:+.1f} -> {target:+.1f} K")
    return plan


def write_offset(ha_url: str, token: str, address: str, channel: int, value: float) -> None:
    """Homematic MASTER TEMPERATURE_OFFSET via homematicip_local.put_paramset (HA service)."""
    body = json.dumps({"device_address": address, "channel": channel, "paramset_key": "MASTER",
                       "paramset": {"TEMPERATURE_OFFSET": value}}).encode()
    req = urllib.request.Request(f"{ha_url.rstrip('/')}/api/services/homematicip_local/put_paramset",
                                 data=body, method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        resp.read()


# --------------------------------------------------------------------------- #
# Home Assistant / MQTT
# --------------------------------------------------------------------------- #
def read_token() -> str:
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    path = os.path.join(cred, "ha-token") if cred else TOKEN_FILE
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def fetch_history(ha_url: str, token: str, start: float, end: float,
                  entities: list[str], minimal: bool) -> dict[str, list[dict]]:
    iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")
    q = {"filter_entity_id": ",".join(entities), "end_time": iso(end),
         "significant_changes_only": "0"}
    if minimal:
        q["minimal_response"] = ""
        q["no_attributes"] = ""
    url = f"{ha_url.rstrip('/')}/api/history/period/{urllib.parse.quote(iso(start))}?" \
          + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.load(resp)
    out: dict[str, list[dict]] = {}
    for rows in data:
        if rows:
            eid = rows[0].get("entity_id")
            for r in rows:  # minimal_response drops entity_id after the first row
                r.setdefault("entity_id", eid)
            out[eid] = rows
    return out


def load_config(path: str = CONFIG_FILE) -> dict:
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not cfg.get("rooms"):
        raise RuntimeError(f"no rooms configured in {path}")
    for k, v in DEFAULTS.items():
        cfg.setdefault(k, v)
    for r in cfg["rooms"]:
        for key in ("id", "climate", "valve"):
            if not r.get(key):
                raise RuntimeError(f"room without {key}: {r}")
        r.setdefault("name", r["id"])
    return cfg


SENSORS = [
    ("empfehlung", "Empfehlung", {"icon": "mdi:knob"}),
    ("begruendung", "Begründung", {"icon": "mdi:text-box-outline"}),
    ("ventil_mittel", "Ventil Mittel", {"unit_of_measurement": "%", "state_class": "measurement",
                                        "icon": "mdi:valve"}),
    ("ventil_offen", "Ventil ganz offen", {"unit_of_measurement": "%", "state_class": "measurement",
                                           "icon": "mdi:valve-open"}),
    ("abweichung", "Abweichung zum Soll", {"unit_of_measurement": "K", "state_class": "measurement",
                                           "suggested_display_precision": 1,
                                           "icon": "mdi:thermometer-minus"}),
    ("unter_soll", "Zeit unter Soll", {"unit_of_measurement": "%", "state_class": "measurement",
                                       "icon": "mdi:thermometer-low"}),
    ("aufheizrate", "Aufheizrate", {"unit_of_measurement": "K/h", "state_class": "measurement",
                                    "suggested_display_precision": 2, "icon": "mdi:trending-up"}),
    ("stunden", "Ausgewertete Heizstunden", {"unit_of_measurement": "h", "state_class": "measurement",
                                             "icon": "mdi:timer-sand"}),
    ("zwangsoffen", "Soll zwangsweise offen", {"unit_of_measurement": "%", "entity_category": "diagnostic",
                                               "icon": "mdi:lock-open-variant"}),
    ("seit", "Auswertung seit", {"device_class": "timestamp", "entity_category": "diagnostic"}),
]
GESAMT = [
    ("status", "Status", {"icon": "mdi:scale-balance"}),
    ("hinweis", "Hinweis", {"icon": "mdi:information-outline"}),
    ("ventil_spanne", "Spanne Ventil Mittel", {"unit_of_measurement": "%", "state_class": "measurement",
                                               "icon": "mdi:arrow-expand-horizontal"}),
    ("bewertet", "Bewertete Heizkörper", {"state_class": "measurement", "icon": "mdi:counter"}),
    ("zuletzt", "Letzte Auswertung", {"device_class": "timestamp", "entity_category": "diagnostic"}),
]
DEVICE = {"identifiers": ["optolink_abgleich"], "name": "Hydraulischer Abgleich",
          "manufacturer": "optolink-splitter", "model": "Abgleich-Assistent"}


def discovery_messages(base: str, rooms: list[dict]) -> list[tuple[str, dict]]:
    out = []
    avail = f"{base}/abgleich/availability"
    for r in rooms:
        rid = r["id"]
        for key, name, extra in SENSORS:
            cfg = {"name": f"{r['name']} {name}", "unique_id": f"optolink_abgleich_{rid}_{key}",
                   "default_entity_id": f"sensor.abgleich_{rid}_{key}",
                   "state_topic": f"{base}/abgleich/{rid}/state",
                   "value_template": "{{ value_json.%s }}" % key,
                   "availability_topic": avail, "device": DEVICE}
            cfg.update(extra)
            out.append((f"homeassistant/sensor/optolink_abgleich/{rid}_{key}/config", cfg))
        out.append((f"homeassistant/number/optolink_abgleich/{rid}_voreinstellung/config", {
            "name": f"{r['name']} Voreinstellung", "unique_id": f"optolink_abgleich_{rid}_voreinstellung",
            "default_entity_id": f"number.abgleich_{rid}_voreinstellung",
            "state_topic": f"{base}/abgleich/{rid}/voreinstellung",
            "command_topic": f"{base}/abgleich/{rid}/voreinstellung/set",
            "min": 0, "max": 8, "step": 0.5, "mode": "box", "icon": "mdi:knob",
            "availability_topic": avail, "device": DEVICE}))
    for key, name, extra in GESAMT:
        cfg = {"name": f"Gesamt {name}", "unique_id": f"optolink_abgleich_gesamt_{key}",
               "default_entity_id": f"sensor.abgleich_gesamt_{key}",
               "state_topic": f"{base}/abgleich/gesamt/state",
               "value_template": "{{ value_json.%s }}" % key,
               "availability_topic": avail, "device": DEVICE}
        cfg.update(extra)
        out.append((f"homeassistant/sensor/optolink_abgleich/gesamt_{key}/config", cfg))
    return out


def _load_settings():
    sys.path.insert(0, APP_DIR)
    from c_settings_adapter import settings  # type: ignore
    if not getattr(settings, "mqtt_broker", None):
        raise RuntimeError("mqtt_broker is not configured in settings_ini.py")
    return settings


def _make_client(settings):
    import ssl
    from paho.mqtt import client as mqtt

    client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                         client_id=f"optolink-abgleich-{os.getpid()}")
    userpass = getattr(settings, "mqtt_user", None)
    if userpass and str(userpass).lower() != "none":
        user, password = str(userpass).split(":", 1)
        client.username_pw_set(user, password)
    if getattr(settings, "mqtt_tls_enable", False):
        skip = bool(getattr(settings, "mqtt_tls_skip_verify", False))
        client.tls_set(ca_certs=getattr(settings, "mqtt_tls_ca_certs", None),
                       certfile=getattr(settings, "mqtt_tls_certfile", None),
                       keyfile=getattr(settings, "mqtt_tls_keyfile", None),
                       cert_reqs=ssl.CERT_NONE if skip else ssl.CERT_REQUIRED)
        client.tls_insecure_set(skip)
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    host, port = settings.mqtt_broker.rsplit(":", 1)
    return client, host, int(port)


class Service:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.rooms = cfg["rooms"]
        self.settings = _load_settings()
        self.base = str(getattr(self.settings, "mqtt_topic", "openv")).rstrip("/")
        self.state_file = os.path.join(STATE_DIR, "voreinstellung.json")
        self.state = self._load_state()
        self.wake = threading.Event()
        self.client, host, port = _make_client(self.settings)
        self.client.will_set(f"{self.base}/abgleich/availability", "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect_async(host, port, keepalive=60)
        self.client.loop_start()
        self.ha_url = cfg.get("ha_url") or f"http://{host}:8123"

    def _load_state(self) -> dict:
        try:
            with open(self.state_file, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=1)
        os.replace(tmp, self.state_file)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        for topic, payload in discovery_messages(self.base, self.rooms):
            client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
        client.publish(f"{self.base}/abgleich/availability", "online", qos=1, retain=True)
        for r in self.rooms:
            client.subscribe(f"{self.base}/abgleich/{r['id']}/voreinstellung/set", qos=1)
            st = self.state.get(r["id"]) or {}
            if st.get("stufe") is not None:
                client.publish(f"{self.base}/abgleich/{r['id']}/voreinstellung",
                               str(st["stufe"]), qos=1, retain=True)
        print(f"MQTT connected ({reason_code}), discovery published", flush=True)
        self.wake.set()

    def _on_message(self, client, userdata, msg):
        parts = msg.topic.split("/")
        rid = parts[-3] if len(parts) >= 3 else None
        if rid not in {r["id"] for r in self.rooms}:
            return
        val = _num(msg.payload.decode(errors="replace").strip())
        if val is None or not 0 <= val <= 8:
            return
        st = self.state.setdefault(rid, {})
        if st.get("stufe") == val:
            return
        st.update(stufe=val, geaendert=time.time(), vorher=st.get("stufe"))
        self._save_state()
        client.publish(f"{self.base}/abgleich/{rid}/voreinstellung", str(val), qos=1, retain=True)
        print(f"{rid}: Voreinstellung {st['vorher']} -> {val}, Auswertung neu ab jetzt", flush=True)
        self.wake.set()

    def run_once(self):
        cfg = self.cfg
        end = time.time()
        start = end - float(cfg["window_hours"]) * 3600
        token = read_token()
        plain = {cfg["heating_active"], cfg["reference_setpoint"]}
        for r in self.rooms:
            plain.add(r["valve"])
            if r.get("temperature"):
                plain.add(r["temperature"])
        hist = fetch_history(self.ha_url, token, start, end, sorted(plain), minimal=True)
        hist.update(fetch_history(self.ha_url, token, start, end,
                                  sorted({r["climate"] for r in self.rooms}), minimal=False))
        results = {}
        for r in self.rooms:
            since = max(start, float((self.state.get(r["id"]) or {}).get("geaendert") or 0))
            clim = hist.get(r["climate"], [])
            temp = series_from_history(hist.get(r["temperature"], [])) if r.get("temperature") \
                else series_from_history(clim, "current_temperature")
            samples = sample_room(
                since, end,
                active=series_from_history(hist.get(cfg["heating_active"], [])),
                valve=series_from_history(hist.get(r["valve"], [])),
                setpoint=series_from_history(clim, "temperature"),
                temp=temp,
                reference=series_from_history(hist.get(cfg["reference_setpoint"], [])),
                force_open_c=float(cfg["force_open_c"]))
            res = evaluate(samples, float(cfg["min_hours"]))
            res["seit"] = dt.datetime.fromtimestamp(since, dt.timezone.utc).isoformat(timespec="seconds")
            results[r["id"]] = res
            self.client.publish(f"{self.base}/abgleich/{r['id']}/state",
                                json.dumps(res, ensure_ascii=False), qos=1, retain=True)
        self._offset_step(hist, results, token, end)
        g = overall(results)
        g["zuletzt"] = dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat(timespec="seconds")
        self.client.publish(f"{self.base}/abgleich/gesamt/state",
                            json.dumps(g, ensure_ascii=False), qos=1, retain=True)
        print("evaluated: " + ", ".join(f"{k}={v['empfehlung']}" for k, v in results.items())
              + f" | {g['status']}", flush=True)

    def _offset_step(self, hist, results, token, now):
        """Plan (and, when enabled and released, write) thermostat offsets. Dry run by default."""
        ocfg = self.cfg.get("offset") or {}
        rooms = ocfg.get("rooms") or {}
        if not rooms:
            return
        current = {}
        for rid, room in rooms.items():
            rows = hist.get(room["climate"]) or []
            current[rid] = parse_offset(rows[-1].get("attributes", {}).get("temperature_offset")) if rows else None
        last = {k: float(v) for k, v in (self.state.get("offset_last") or {}).items()}
        plan = offset_plan(results, current, {**ocfg, "offset_rooms": rooms}, last, now)
        released = set(ocfg.get("freigegeben") or [])
        enabled = bool(ocfg.get("enabled"))
        for rid, entry in plan.items():
            self.client.publish(f"{self.base}/abgleich/{rid}/offset/state",
                                json.dumps(entry, ensure_ascii=False), qos=1, retain=True)
            if not (entry["schreiben"] and enabled and rid in released):
                continue
            room = rooms[rid]
            try:
                write_offset(self.ha_url, token, room["address"], int(room.get("channel", 4)),
                             entry["ziel"])
            except Exception as exc:  # noqa: BLE001 - log, keep the service running
                print(f"{rid}: Offset schreiben fehlgeschlagen: {exc!r}", flush=True)
                continue
            self.state.setdefault("offset_last", {})[rid] = now
            self._save_state()
            print(f"{rid}: Offset {entry['ist']:+.1f} -> {entry['ziel']:+.1f} K geschrieben", flush=True)
        changes = [f"{k}: {v['grund']}" for k, v in plan.items() if v["schreiben"]]
        print("offset plan: " + ("; ".join(changes) if changes else "keine Änderung"), flush=True)

    def run(self):
        delay = float(self.cfg["interval_minutes"]) * 60
        self.wake.wait(30)
        while True:
            self.wake.clear()
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 - keep running, retry next interval
                print(f"evaluation failed: {exc!r}", flush=True)
            self.wake.wait(delay)
            time.sleep(2)  # debounce several number changes in a row


# --------------------------------------------------------------------------- #
def self_test() -> int:
    t0 = 1_800_000_000.0
    on = Series([(t0, "on")])
    hold = lambda v: Series([(t0, v)])
    # undersupplied: valve 100 %, room 1 K below 21
    s = sample_room(t0, t0 + 20 * 3600, active=on, valve=hold("100"), setpoint=hold(21.0),
                    temp=hold("20.0"), reference=hold("21"), force_open_c=28)
    assert len(s) == 240, len(s)
    e = evaluate(s, 12)
    assert e["empfehlung"] == "+1" and e["ventil_offen"] == 100 and e["unter_soll"] == 100, e
    # oversupplied: valve 8 %, room at target
    e = evaluate(sample_room(t0, t0 + 20 * 3600, active=on, valve=hold("8"), setpoint=hold(20.0),
                             temp=hold("20.4"), reference=hold("21"), force_open_c=28), 12)
    assert e["empfehlung"] == "-1", e
    # forced open (30.5) and warm against boiler setpoint 21 -> -1
    e = evaluate(sample_room(t0, t0 + 20 * 3600, active=on, valve=hold("99"), setpoint=hold(30.5),
                             temp=hold("23.6"), reference=hold("21"), force_open_c=28), 12)
    assert e["empfehlung"] == "-1" and e["zwangsoffen"] == 100, e
    # not heating -> no samples
    off = Series([(t0, "off")])
    e = evaluate(sample_room(t0, t0 + 3600, active=off, valve=hold("50"), setpoint=hold(20.0),
                             temp=hold("20"), reference=hold("21"), force_open_c=28), 12)
    assert e["empfehlung"] == "Daten sammeln" and e["stunden"] == 0, e
    # warm-up rate 0.6 K/h
    rise = Series([(t0 + i * 300, 18 + i * 0.05) for i in range(40)])
    e = evaluate(sample_room(t0, t0 + 39 * 300, active=on, valve=hold("100"), setpoint=hold(21.0),
                             temp=rise, reference=hold("21"), force_open_c=28), 1)
    assert abs(e["aufheizrate"] - 0.6) < 0.01, e
    # history parsing with attributes
    rows = [{"state": "heat", "last_updated": "2026-11-29T10:00:00+00:00",
             "attributes": {"temperature": 21, "current_temperature": 20.5}},
            {"state": "unavailable", "last_updated": "2026-11-29T11:00:00+00:00", "attributes": {}}]
    ser = series_from_history(rows, "current_temperature")
    assert ser.at(_ts("2026-11-29T10:30:00+00:00")) == 20.5
    assert ser.at(_ts("2026-11-29T11:30:00+00:00")) is None
    g = overall({"a": {"empfehlung": "+1", "ventil_mittel": 100}, "b": {"empfehlung": "+1", "ventil_mittel": 95},
                 "c": {"empfehlung": "OK", "ventil_mittel": 60}})
    assert g["status"] == "Heizkurve zu niedrig", g
    g = overall({"a": {"empfehlung": "-1", "ventil_mittel": 10}, "b": {"empfehlung": "OK", "ventil_mittel": 40}})
    assert g["status"] == "Heizkurve kann runter", g
    assert parse_offset("-0.5K") == -0.5 and parse_offset(None) is None and parse_offset("x") is None
    rooms = {"dario": {"climate": "climate.dario", "address": "LEQ1204165", "channel": 4}}
    cfgo = {"limit_k": 3.5, "step_k": 0.5, "offset_rooms": rooms}
    warm = {"dario": {"empfehlung": "-1", "abweichung": 1.0, "zwangsoffen": 0, "ventil_offen": 0}}
    p = offset_plan(warm, {"dario": 3.5}, cfgo, {}, t0)
    assert p["dario"]["schreiben"] is False and p["dario"]["ziel"] == 3.5, p   # limit reached
    p = offset_plan(warm, {"dario": 0.0}, cfgo, {}, t0)
    assert p["dario"]["schreiben"] and p["dario"]["ziel"] == 0.5, p
    p = offset_plan(warm, {"dario": 0.0}, cfgo, {"dario": t0 - 3600}, t0)
    assert not p["dario"]["schreiben"], p                                # once per day
    cold = {"dario": {"empfehlung": "+1", "abweichung": -0.3, "zwangsoffen": 0, "ventil_offen": 40}}
    p = offset_plan(cold, {"dario": 0.0}, cfgo, {}, t0)
    assert p["dario"]["ziel"] == -0.5, p
    p = offset_plan({"dario": {"empfehlung": "+1", "abweichung": -1.5, "zwangsoffen": 0, "ventil_offen": 40}},
                    {"dario": 0.0}, cfgo, {}, t0)
    assert not p["dario"]["schreiben"], p                               # >1 K under target: hold
    p = offset_plan({"dario": {"empfehlung": "+1", "abweichung": 0, "zwangsoffen": 0, "ventil_offen": 100}},
                    {"dario": 0.0}, cfgo, {}, t0)
    assert not p["dario"]["schreiben"], p                               # valve already open
    p = offset_plan({"dario": {"empfehlung": "-1", "abweichung": 1, "zwangsoffen": 100, "ventil_offen": 99}},
                    {"dario": 0.0}, cfgo, {}, t0)
    assert not p["dario"]["schreiben"], p                               # forced setpoint
    msgs = discovery_messages("openv", [{"id": "dario", "name": "Dario"}])
    assert any(t.endswith("dario_voreinstellung/config") for t, _ in msgs)
    print("optolink-abgleich self-test OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--self-test", action="store_true", help="run self-test and exit")
    parser.add_argument("--once", action="store_true", help="print one evaluation (no MQTT) and exit")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not os.path.exists(CONFIG_FILE):
        print(f"{CONFIG_FILE} missing; nothing to do", flush=True)
        return 0
    cfg = load_config()
    if args.once:
        class _Dry(Service):
            def __init__(self, cfg):  # noqa: D401 - no MQTT
                self.cfg, self.rooms, self.state = cfg, cfg["rooms"], {}
                self.base = "openv"
                self.ha_url = cfg.get("ha_url") or "http://homeassistant:8123"
                self.client = type("C", (), {"publish": staticmethod(
                    lambda topic, payload, **kw: print(topic, payload))})()
        _Dry(cfg).run_once()
        return 0
    service = Service(cfg)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    service.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
