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

Offset-Regler (optional, ``"offset": {...}`` in the config): instead of turning the
rings, the service nudges the *temperature offset* of the radiator thermostats
(HM-CC-RT-DN MASTER parameter TEMPERATURE_OFFSET, +/-3.5 K in 0.5 steps) by one
step at a time: a room that stays above target while its valve is open gets +0.5 K
(thermostat believes it is warmer and throttles earlier); an undersupplied room
first gets a previous step taken back. Safety: global switch ``Offset-Regler``
(off = dry run, only proposals are published), per room switch ``Offset
freigegeben``, step interval, daily limit, offset bounds, pause after a manual
setpoint change, emergency rollback of all rooms to their start offsets if a room
with a raised offset sits > 1 K below target for 2 h. It writes only
``homematicip_local.put_paramset`` (offset) and never the boiler or setpoints.

Heating schedule (AHC blueprint): per room ``"plan": "schedule.<heizplan>"`` is the schedule
the blueprint uses (comfort when on, eco when off). Only comfort-phase samples count, starting
``plan_settle_min`` (90) minutes after the schedule switched on, and setpoint changes right
after a schedule switch are not treated as manual. The controller therefore never judges or
pushes a room during night setback or warm-up.

Without the offset block it is read-only towards Home Assistant and the boiler:
it never writes a thermostat, a helper or a boiler value. Configuration ``/etc/optolink/abgleich.json``::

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
    "plan_settle_min": 90,  # minutes after the heating schedule switched on before data counts
    "heating_active": "binary_sensor.vitodens_200_wb2a_heizkreis_m1_pumpe_ausgang",
    "reference_setpoint": "sensor.vitodens_200_wb2a_heizkreis_m1_raumsolltemperatur_aktuell",
    "window_hours": 48,
    "min_hours": 12,
    "interval_minutes": 15,
    "force_open_c": 28.0,
}
UNDER_K = 0.5
OVER_K = 1.0
OFFSET_DEFAULTS = {
    "min": -3.5, "max": 3.5, "step": 0.5,   # device limits of the HM-CC-RT-DN
    "ring_min": 1.0, "ring_max": 8.0,       # manual presetting ring 1-8 (8 = fully open)
    "min_hours": 6.0,            # heating hours of data since the last change
    "step_interval_hours": 6.0,  # per room between two changes
    "daily_limit": 1.0,          # K of total change per room in 24 h
    "over_k": 0.7,               # mean room temp above target to throttle
    "valve_min": 40.0,           # throttling only helps if the valve is really open
    "under_pct": 25.0,           # share of time > UNDER_K below target
    "pause_setpoint_hours": 3.0, # manual setpoint change -> hands off
    "emergency_k": 1.0, "emergency_hours": 2.0,
    "max_changes_per_run": 2,
    # Homematic duty cycle (radio airtime, legal 1 %/h budget of the RF stick): every
    # MASTER write costs airtime, so writes are spread and skipped when the stick is busy.
    "duty_cycle_entity": "sensor.homematic_sv_dutycycle",
    "duty_cycle_max": 40.0,      # % - no writes above this
    "min_write_gap_s": 120,      # between two thermostat writes (all rooms)
    "max_writes_per_hour": 4,    # all rooms together
    "readback_delay_s": 4,
}
# HM-CC-RT-DN: MASTER TEMPERATURE_OFFSET is an ENUM index 0..14 = -3.5..+3.5 K (7 = 0 K), on the
# device level (no channel). Verified 10.12.2026 via homematicip_local and CCU XML-RPC.


def offset_to_index(k: float) -> int:
    return int(round((k + 3.5) * 2))


def index_to_offset(v, hmip: bool = False) -> float | None:
    """BidCos ENUM index 0..14 -> K; HmIP devices report K directly (0.0 = 0 K, not index 0)."""
    f = _num(v)
    if f is None:
        return None
    if hmip:
        return f
    if abs(f - round(f)) < 1e-9 and 0 <= f <= 14:
        return round(f) * 0.5 - 3.5
    return f  # HmIP devices report the offset in K as float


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


def _series_age(series: "Series", t: float) -> float | None:
    """Seconds since the series last changed value at t (call after at(t), t non-decreasing)."""
    pts = series.points
    if not pts or t < pts[0][0]:
        return None
    i = series._i
    while i > 0 and pts[i - 1][1] == pts[i][1]:
        i -= 1
    return t - pts[i][0]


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
                temp: Series, reference: Series, force_open_c: float,
                plan: Series | None = None, plan_settle_s: float = 5400) -> list[dict]:
    """Grid samples (only while heating) with valve, target, temp, forced flag.

    With ``plan`` (the room's heating schedule from the AHC blueprint) only the comfort
    phase counts: schedule on and at least ``plan_settle_s`` after it switched on, so the
    warm-up after night setback does not look like an undersupplied room.
    """
    out = []
    t = start - start % STEP_S + STEP_S
    while t <= end:
        a = active.at(t)
        if plan is not None:
            if plan.at(t) != "on" or (_series_age(plan, t) or 0) < plan_settle_s:
                t += STEP_S
                continue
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


def last_change_age(series: Series, now: float, plan: Series | None = None,
                    tol_s: float = 1200) -> float | None:
    """Hours since the value of a series last changed (None if never).

    Changes within ``tol_s`` after a switch of the heating schedule ``plan`` are the plan's
    own setpoint change (comfort/eco), not a manual one, and are ignored.
    """
    pts = series.points
    plan_t: list[float] = []
    if plan is not None:
        pp = plan.points
        plan_t = [pp[i][0] for i in range(1, len(pp)) if pp[i][1] != pp[i - 1][1]]
    last = None
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t1 <= now and v0 != v1:
            if any(0 <= t1 - pt <= tol_s for pt in plan_t):
                continue
            last = t1
    return None if last is None else (now - last) / 3600


def room_ring_max(room: dict) -> float:
    """Highest (= fully open) presetting ring of a room's valve; scales differ (1-6, 1-8)."""
    return float(room.get("ring_max") or OFFSET_DEFAULTS["ring_max"])


def _ring_advice(direction: int, ring: float | None, c: dict, why: str) -> tuple[str, float, str]:
    """Ring hint; the second tuple member (offset) is unused for ring actions."""
    name = "Ring +" if direction > 0 else "Ring -"
    if c.get("ring_fest"):
        return "halten", 0.0, f"{why}, Ventil ohne Voreinstellung (immer voll offen): Heizkurve, Pumpe oder Heizkörpergröße prüfen."
    if ring is None:
        return name, 0.0, f"{why}: manuelle Voreinstellung {'erhöhen' if direction > 0 else 'verkleinern'} (aktuelle Stufe fehlt, bitte im Dashboard eintragen)."
    new = ring + direction
    if direction < 0 and ring <= float(c["ring_min"]):
        return "halten", 0.0, f"{why}, Ring schon auf Minimum {ring:g}: Heizkurve oder Auslegung prüfen."
    new = min(max(new, float(c["ring_min"])), float(c["ring_max"]))
    return name, 0.0, f"{why}: Voreinstellung von {ring:g} auf {new:g} {'erhöhen' if direction > 0 else 'verkleinern'}, danach Stufe im Dashboard eintragen."


def decide_offset(res: dict, offset: float, start: float, cfg: dict, *,
                  hours_since_change: float, day_change: float,
                  setpoint_age_h: float | None, available: bool,
                  ring: float | None = None) -> tuple[str, float, str]:
    """One thermostat-offset step: returns (aktion, neuer_offset, grund).

    aktion: "+" / "-" (step), "Ring -" / "Ring +" (offset cannot do it, the manual
    presetting ring 1-8 should be turned), "halten" (nothing to do), "warten" (not allowed now).
    """
    c = {**OFFSET_DEFAULTS, **cfg}
    step = float(c["step"])
    if not available:
        return "warten", offset, "Thermostat nicht erreichbar."
    if (res.get("zwangsoffen") or 0) >= 50:
        return "warten", offset, "Thermostat-Soll ist zwangsweise offen (>= 28 °C): echten Sollwert einstellen."
    if setpoint_age_h is not None and setpoint_age_h < float(c["pause_setpoint_hours"]):
        return "warten", offset, "Sollwert wurde gerade geändert, Raum pausiert."
    if res.get("empfehlung") == "Daten sammeln" or res["stunden"] < float(c["min_hours"]):
        return "warten", offset, f"Erst {res['stunden']:.1f} von {float(c['min_hours']):g} h Heizbetrieb seit der letzten Änderung."
    if hours_since_change < float(c["step_interval_hours"]):
        return "warten", offset, "Letzte Offset-Änderung noch keine {:g} h her.".format(float(c["step_interval_hours"]))
    if day_change + step > float(c["daily_limit"]) + 1e-9:
        return "warten", offset, f"Tageslimit {float(c['daily_limit']):g} K erreicht."
    vm, dev, under = res.get("ventil_mittel"), res.get("abweichung"), res.get("unter_soll") or 0
    if dev is not None and dev > float(c["over_k"]) and (vm is None or vm >= float(c["valve_min"])):
        new = round(offset + step, 2)
        if new > float(c["max"]):
            return _ring_advice(-1, ring, c, f"Raum {dev:+.1f} K über Soll, Offset-Obergrenze {float(c['max']):+g} K erreicht")
        return "+", new, f"Raum im Mittel {dev:+.1f} K über Soll bei Ventil {vm if vm is not None else 0:.0f} % offen: Thermostat früher drosseln."
    if under >= float(c["under_pct"]):
        if offset > start + 1e-9:
            return "-", round(offset - step, 2), f"Raum {under:.0f} % der Zeit unter Soll: vorigen Drosselschritt zurücknehmen."
        if offset - step >= float(c["min"]) - 1e-9 and vm is not None and vm < 90:
            return "-", round(offset - step, 2), f"Raum {under:.0f} % der Zeit unter Soll bei Ventil {vm:.0f} %: Thermostat öffnet früher."
        if ring is None or ring < float(c["ring_max"]):
            return _ring_advice(+1, ring, c, f"Raum {under:.0f} % der Zeit unter Soll trotz offenem Ventil (Offset hilft nicht)")
        return "halten", offset, "Raum unterversorgt, Ventil bereits offen, Ring auf Maximum: Heizkurve/Pumpe prüfen."
    return "halten", offset, "Raum im Zielbereich."


def emergency_room(samples: list[dict], offset: float, start: float, cfg: dict) -> bool:
    """True if a room with raised offset was > emergency_k below target for emergency_hours."""
    c = {**OFFSET_DEFAULTS, **cfg}
    if offset <= start + 1e-9 or not samples:
        return False
    need = int(float(c["emergency_hours"]) * 3600 / STEP_S)
    recent = [s for s in samples if s["t"] >= samples[-1]["t"] - float(c["emergency_hours"]) * 3600]
    return len(recent) >= need - 1 and all(s["temp"] < s["target"] - float(c["emergency_k"]) for s in recent)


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


def ha_call(ha_url: str, token: str, domain: str, service: str, data: dict,
            response: bool = False):
    url = f"{ha_url.rstrip('/')}/api/services/{domain}/{service}" + ("?return_response" if response else "")
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _paramset_target(room: dict) -> dict:
    d = {"device_address": room["address"], "paramset_key": "MASTER"}
    if room.get("channel") is not None and room.get("offset_typ") == "hmip":
        d["channel"] = int(room["channel"])  # HmIP-eTRV: offset on channel 1 (untested)
    return d


def read_offset(ha_url: str, token: str, room: dict) -> float | None:
    """Current offset in K from the CCU's MASTER cache (no radio traffic)."""
    out = ha_call(ha_url, token, "homematicip_local", "get_paramset", _paramset_target(room),
                  response=True)
    return index_to_offset(_find_key(out, "TEMPERATURE_OFFSET"), hmip=room.get("offset_typ") == "hmip")


def write_offset(ha_url: str, token: str, room: dict, value: float,
                 readback_delay_s: float = 4) -> float | None:
    raw = value if room.get("offset_typ") == "hmip" else offset_to_index(value)
    ha_call(ha_url, token, "homematicip_local", "put_paramset",
            {**_paramset_target(room), "paramset": {"TEMPERATURE_OFFSET": raw}})
    # homematicip_local answers HTTP 200 even if the device write failed (error only in the
    # HA log), so only a read-back counts as confirmation.
    time.sleep(readback_delay_s)
    return read_offset(ha_url, token, room)


def ha_state(ha_url: str, token: str, entity_id: str) -> str | None:
    req = urllib.request.Request(f"{ha_url.rstrip('/')}/api/states/{entity_id}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp).get("state")
    except Exception:  # noqa: BLE001
        return None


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
    ("offset", "Thermostat-Offset", {"unit_of_measurement": "K", "state_class": "measurement",
                                     "icon": "mdi:thermometer-plus"}),
    ("offset_start", "Offset Startwert", {"unit_of_measurement": "K", "entity_category": "diagnostic",
                                          "icon": "mdi:flag-checkered"}),
    ("offset_aktion", "Offset Aktion", {"icon": "mdi:swap-vertical"}),
    ("offset_grund", "Offset Begründung", {"icon": "mdi:text-box-outline"}),
    ("ring_verlauf", "Ring-Dokumentation", {"icon": "mdi:notebook-edit-outline"}),
    ("soll_pruefung", "Sollwert-Prüfung", {"icon": "mdi:thermometer-check"}),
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


def discovery_messages(base: str, rooms: list[dict], offset_enabled: bool = False) -> list[tuple[str, dict]]:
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
            "min": 1, "max": room_ring_max(r), "step": 0.5, "mode": "box", "icon": "mdi:knob",
            "availability_topic": avail, "device": DEVICE}))
    if offset_enabled:
        def switch(uid, name, topic, icon):
            return {"name": name, "unique_id": f"optolink_abgleich_{uid}",
                    "default_entity_id": f"switch.abgleich_{uid}",
                    "state_topic": f"{base}/abgleich/{topic}", "command_topic": f"{base}/abgleich/{topic}/set",
                    "payload_on": "ON", "payload_off": "OFF", "icon": icon,
                    "availability_topic": avail, "device": DEVICE}
        out.append(("homeassistant/switch/optolink_abgleich/offset_regler/config",
                    switch("offset_regler", "Abgleich automatisch anwenden", "offset_regler", "mdi:auto-fix")))
        out.append(("homeassistant/sensor/optolink_abgleich/protokoll/config", {
            "name": "Protokoll Offset-Änderungen", "unique_id": "optolink_abgleich_protokoll",
            "default_entity_id": "sensor.abgleich_protokoll",
            "state_topic": f"{base}/abgleich/protokoll", "value_template": "{{ value_json.letzte }}",
            "json_attributes_topic": f"{base}/abgleich/protokoll",
            "json_attributes_template": "{{ {'eintraege': value_json.eintraege} | tojson }}",
            "icon": "mdi:history", "availability_topic": avail, "device": DEVICE}))
        for r in rooms:
            if r.get("address"):
                out.append((f"homeassistant/switch/optolink_abgleich/{r['id']}_offset_frei/config",
                            switch(f"{r['id']}_offset_frei", f"{r['name']} Offset freigegeben",
                                   f"{r['id']}/offset_frei", "mdi:thermometer-check")))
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
        self.ocfg = {**OFFSET_DEFAULTS, **(cfg.get("offset") or {})} if cfg.get("offset") else None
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
        for topic, payload in discovery_messages(self.base, self.rooms, bool(self.ocfg)):
            client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
        client.publish(f"{self.base}/abgleich/availability", "online", qos=1, retain=True)
        for r in self.rooms:
            client.subscribe(f"{self.base}/abgleich/{r['id']}/voreinstellung/set", qos=1)
            st = self.state.get(r["id"]) or {}
            if st.get("stufe") is not None:
                client.publish(f"{self.base}/abgleich/{r['id']}/voreinstellung",
                               str(st["stufe"]), qos=1, retain=True)
        if self.ocfg:
            client.subscribe(f"{self.base}/abgleich/offset_regler/set", qos=1)
            self._pub_switch("offset_regler", bool((self.state.get("_offset") or {}).get("aktiv")))
            for r in self.rooms:
                if r.get("address"):
                    client.subscribe(f"{self.base}/abgleich/{r['id']}/offset_frei/set", qos=1)
                    self._pub_switch(f"{r['id']}/offset_frei", self._frei(r))
            self._pub_protokoll()
        print(f"MQTT connected ({reason_code}), discovery published", flush=True)
        self.wake.set()

    def _frei(self, r: dict) -> bool:
        """Per-room opt-out; default on (the global switch is the real on/off)."""
        st = self.state.get(r["id"]) or {}
        return bool(st.get("offset_frei", True)) and not r.get("offset_aus")

    def _pub_protokoll(self):
        log = (self.state.get("_offset") or {}).get("protokoll") or []
        last = "keine Änderung" if not log else \
            f"{dt.datetime.fromtimestamp(log[-1]['t']).strftime('%d.%m. %H:%M')} {log[-1]['raum']} {log[-1]['alt']:+g}→{log[-1]['neu']:+g} K"
        self.client.publish(f"{self.base}/abgleich/protokoll",
                            json.dumps({"letzte": last, "eintraege": log[-20:]}, ensure_ascii=False),
                            qos=1, retain=True)

    def _protokoll(self, now, r, old, new, grund):
        o = self.state.setdefault("_offset", {})
        log = o.setdefault("protokoll", [])
        log.append({"t": now, "zeit": dt.datetime.fromtimestamp(now).strftime("%d.%m.%Y %H:%M"),
                    "raum": r["name"], "alt": old, "neu": new, "grund": grund[:160]})
        del log[:-50]
        o.setdefault("writes", []).append(now)
        o["writes"] = [t for t in o["writes"] if now - t < 3600]
        self._pub_protokoll()

    def _write_allowed(self, token, now) -> tuple[bool, str]:
        oc = self.ocfg
        o = self.state.setdefault("_offset", {})
        writes = [t for t in o.get("writes", []) if now - t < 3600]
        if writes and now - writes[-1] < float(oc["min_write_gap_s"]):
            return False, f"Funk-Schonung: höchstens ein Schreibvorgang je {int(oc['min_write_gap_s'])} s."
        if len(writes) >= int(oc["max_writes_per_hour"]):
            return False, f"Funk-Schonung: höchstens {oc['max_writes_per_hour']} Schreibvorgänge pro Stunde."
        ent = oc.get("duty_cycle_entity")
        if ent:
            dc = _num(ha_state(self.ha_url, token, ent))
            if dc is None:
                return False, f"Duty Cycle unbekannt ({ent}), Schreiben ausgesetzt."
            if dc > float(oc["duty_cycle_max"]):
                return False, f"Duty Cycle {dc:.0f} % > {float(oc['duty_cycle_max']):.0f} %, Schreiben ausgesetzt."
        return True, ""

    def _pub_switch(self, topic: str, on: bool):
        self.client.publish(f"{self.base}/abgleich/{topic}", "ON" if on else "OFF", qos=1, retain=True)

    def _on_switch(self, msg) -> bool:
        if not self.ocfg or not msg.topic.endswith("/set"):
            return False
        topic = msg.topic[len(self.base) + len("/abgleich/"):-len("/set")]
        on = msg.payload.decode(errors="replace").strip().upper() == "ON"
        if topic == "offset_regler":
            self.state.setdefault("_offset", {})["aktiv"] = on
        elif topic.endswith("/offset_frei") and topic.split("/")[0] in {r["id"] for r in self.rooms}:
            self.state.setdefault(topic.split("/")[0], {})["offset_frei"] = on
        else:
            return False
        self._save_state()
        self._pub_switch(topic, on)
        print(f"switch {topic} -> {'ON' if on else 'OFF'}", flush=True)
        self.wake.set()
        return True

    def _on_message(self, client, userdata, msg):
        if self._on_switch(msg):
            return
        parts = msg.topic.split("/")
        rid = parts[-3] if len(parts) >= 3 else None
        room = next((r for r in self.rooms if r["id"] == rid), None)
        if room is None:
            return
        val = _num(msg.payload.decode(errors="replace").strip())
        if val is None or not 1 <= val <= room_ring_max(room):
            return
        st = self.state.setdefault(rid, {})
        if st.get("stufe") == val:
            return
        st.update(stufe=val, geaendert=time.time(), vorher=st.get("stufe"))
        log = st.setdefault("ring_log", [])
        log.append([time.time(), st["vorher"], val])
        del log[:-20]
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
            if r.get("plan"):
                plain.add(r["plan"])
        hist = fetch_history(self.ha_url, token, start, end, sorted(plain), minimal=True)
        hist.update(fetch_history(self.ha_url, token, start, end,
                                  sorted({r["climate"] for r in self.rooms}), minimal=False))
        results = {}
        for r in self.rooms:
            since = max(start, float((self.state.get(r["id"]) or {}).get("geaendert") or 0))
            clim = hist.get(r["climate"], [])
            temp = series_from_history(hist.get(r["temperature"], [])) if r.get("temperature") \
                else series_from_history(clim, "current_temperature")
            plan = series_from_history(hist.get(r["plan"], [])) if r.get("plan") else None
            samples = sample_room(
                since, end, plan=plan, plan_settle_s=float(cfg.get("plan_settle_min", 90)) * 60,
                active=series_from_history(hist.get(cfg["heating_active"], [])),
                valve=series_from_history(hist.get(r["valve"], [])),
                setpoint=series_from_history(clim, "temperature"),
                temp=temp,
                reference=series_from_history(hist.get(cfg["reference_setpoint"], [])),
                force_open_c=float(cfg["force_open_c"]))
            res = evaluate(samples, float(cfg["min_hours"]))
            if self.ocfg and r.get("address"):
                osamples = self._offset_samples(r, hist, start, end, clim, temp, plan)
                res["_osamples"] = osamples
                res["_setpoint_age"] = last_change_age(series_from_history(clim, "temperature"), end, plan)
                res["_available"] = bool(clim) and clim[-1].get("state") not in ("unavailable", "unknown")
                res["_setpoint"] = _num(series_from_history(clim, "temperature").at(end))
            res["seit"] = dt.datetime.fromtimestamp(since, dt.timezone.utc).isoformat(timespec="seconds")
            results[r["id"]] = res
            if not self.ocfg:
                self.client.publish(f"{self.base}/abgleich/{r['id']}/state",
                                    json.dumps(res, ensure_ascii=False), qos=1, retain=True)
        if self.ocfg:
            self._offset_step(results, token, end)
            for rid, res in results.items():
                for k in [k for k in res if k.startswith("_")]:
                    res.pop(k)
                st = self.state.get(rid) or {}
                res.update({k: st.get(k2) for k, k2 in (("ring_verlauf", "ring_verlauf"), ("soll_pruefung", "soll_pruefung"), ("offset", "offset"), ("offset_start", "offset_start"),
                                                        ("offset_aktion", "aktion"), ("offset_grund", "grund"))})
                self.client.publish(f"{self.base}/abgleich/{rid}/state",
                                    json.dumps(res, ensure_ascii=False), qos=1, retain=True)
        g = overall(results)
        g["zuletzt"] = dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat(timespec="seconds")
        self.client.publish(f"{self.base}/abgleich/gesamt/state",
                            json.dumps(g, ensure_ascii=False), qos=1, retain=True)
        print("evaluated: " + ", ".join(f"{k}={v['empfehlung']}" for k, v in results.items())
              + f" | {g['status']}", flush=True)


    # ----- Offset-Regler ------------------------------------------------- #
    def _offset_samples(self, r, hist, start, end, clim, temp, plan=None):
        """Heating samples since the later of ring change and offset change."""
        st = self.state.get(r["id"]) or {}
        since = max(start, float(st.get("geaendert") or 0), float(st.get("offset_geaendert") or 0))
        return sample_room(
            since, end, plan=plan, plan_settle_s=float(self.cfg.get("plan_settle_min", 90)) * 60,
            active=series_from_history(hist.get(self.cfg["heating_active"], [])),
            valve=series_from_history(hist.get(r["valve"], [])),
            setpoint=series_from_history(clim, "temperature"), temp=temp,
            reference=series_from_history(hist.get(self.cfg["reference_setpoint"], [])),
            force_open_c=float(self.cfg["force_open_c"]))

    def _soll_check(self, r, st, res):
        sp = res.get("_setpoint")
        goal = _num(r.get("soll"))
        force = float(self.cfg["force_open_c"])
        if sp is None:
            txt = "Sollwert unbekannt (Thermostat nicht erreichbar)."
        elif sp >= force:
            txt = f"FEHLER: Thermostat steht auf {sp:g} °C (Zwangs-Offen). Bitte auf die Wunschtemperatur stellen."
        elif goal is not None and abs(sp - goal) > 0.01:
            txt = f"Abweichung: Thermostat {sp:g} °C, Wunsch {goal:g} °C."
        else:
            txt = f"OK: {sp:g} °C" + (f" (Wunsch {goal:g} °C)" if goal is not None else "")
        st["soll_pruefung"] = txt
        log = st.get("ring_log") or []
        st["ring_verlauf"] = "; ".join(
            f"{dt.datetime.fromtimestamp(t).strftime('%d.%m. %H:%M')} {a if a is not None else '?'}→{b:g}"
            for t, a, b in log[-5:]) or "noch keine Änderung dokumentiert"

    def _set_action(self, st, aktion, grund):
        st["aktion"], st["grund"] = aktion, grund

    def _offset_step(self, results, token, now):
        oc = self.ocfg
        live = bool((self.state.get("_offset") or {}).get("aktiv"))
        offsets = {}
        for r in self.rooms:
            if not r.get("address"):
                continue
            st = self.state.setdefault(r["id"], {})
            res = results[r["id"]]
            if r.get("offset_aus"):
                self._soll_check(r, st, res)
                self._set_action(st, "aus", f"Vom Abgleich ausgenommen: {r['offset_aus']}")
                continue
            cur = None
            if res.get("_available"):
                try:
                    cur = read_offset(self.ha_url, token, r)
                except Exception as exc:  # noqa: BLE001
                    print(f"{r['id']}: Offset lesen fehlgeschlagen: {exc!r}", flush=True)
            st["offset_gelesen"] = cur is not None
            if cur is None and res.get("_available"):
                # MASTER not readable: keep the last written value, first value = configured start (0)
                cur = st.get("offset")
                if cur is None:
                    cur = float(r.get("offset_start", 0.0))
            if cur is None:
                self._set_action(st, "warten", "Thermostat nicht erreichbar.")
                continue
            if st.get("offset") is not None and abs(cur - st["offset"]) > 1e-9:
                print(f"{r['id']}: Offset wurde extern auf {cur:+g} geändert (war {st['offset']:+g}), übernommen", flush=True)
            st["offset"] = cur
            st.setdefault("offset_start", cur)
            offsets[r["id"]] = cur
        # emergency: a room with raised offset badly undersupplied -> all rooms back to start
        if live:
            for r in self.rooms:
                rid = r["id"]
                st = self.state.get(rid) or {}
                if rid in offsets and self._frei(r) and emergency_room(
                        results[rid].get("_osamples") or [], offsets[rid], st["offset_start"], oc):
                    print(f"NOTFALL {rid}: > {oc['emergency_k']} K unter Soll bei Offset {offsets[rid]:+g}: alle Räume zurück", flush=True)
                    for q in self.rooms:
                        qs = self.state.get(q["id"]) or {}
                        if q["id"] in offsets and abs(offsets[q["id"]] - qs["offset_start"]) > 1e-9:
                            try:
                                old = qs["offset"]
                                qs["offset"] = write_offset(self.ha_url, token, q, qs["offset_start"],
                                                            float(oc["readback_delay_s"])) or qs["offset"]
                                qs["offset_geaendert"] = now
                                self._protokoll(now, q, old, qs["offset"], f"Notfall: {r['name']} zu kalt")
                            except Exception as exc:  # noqa: BLE001
                                print(f"{q['id']}: Rücksetzen fehlgeschlagen: {exc!r}", flush=True)
                        if q["id"] in offsets:
                            self._set_action(self.state.setdefault(q["id"], {}), "Notfall",
                                             f"Zurückgesetzt, weil {r['name']} zu kalt wurde. Regler ausgeschaltet.")
                    self.state.setdefault("_offset", {})["aktiv"] = False
                    self._pub_switch("offset_regler", False)
                    self._save_state()
                    return
        changes = 0
        for r in self.rooms:
            rid = r["id"]
            if rid not in offsets:
                continue
            st = self.state[rid]
            res = results[rid]
            hist_ch = [c for c in st.get("offset_log", []) if now - c[0] < 86400]
            st["offset_log"] = hist_ch
            since = max(float(st.get("geaendert") or 0), float(st.get("offset_geaendert") or 0))
            hours = (now - since) / 3600 if since else 1e9
            osamples = res.get("_osamples") or []
            ores = evaluate(osamples, float(oc["min_hours"]))
            ores["zwangsoffen"] = res.get("zwangsoffen")
            self._soll_check(r, st, res)
            aktion, new, grund = decide_offset(
                ores, offsets[rid], st["offset_start"], {**oc, "ring_max": room_ring_max(r), "ring_fest": bool(r.get("ring_fest"))}, hours_since_change=hours,
                day_change=sum(abs(c[1]) for c in hist_ch),
                setpoint_age_h=res.get("_setpoint_age"), available=bool(res.get("_available")),
                ring=st.get("stufe"))
            manuell = r.get("manuell") and ha_state(self.ha_url, token, r["manuell"]) == "on"
            if aktion in ("Ring +", "Ring -"):
                pass  # hint only, rings are turned by hand
            elif aktion in ("+", "-") and manuell:
                aktion, grund = "warten", ("Thermostat wurde manuell gedreht (Heizplan pausiert): "
                                           "der Abgleich fasst den Raum nicht an. Vorschlag wäre: " + grund)
            elif aktion in ("+", "-"):
                ok, why = (True, "")
                if live and self._frei(r) and st.get("offset_gelesen") and changes < int(oc["max_changes_per_run"]):
                    ok, why = self._write_allowed(token, now)
                if not live or not self._frei(r):
                    grund = "Vorschlag (automatisch anwenden ist aus): " + grund
                    aktion = f"Vorschlag {aktion}"
                elif not ok:
                    aktion, grund = "warten", why + " Vorschlag: " + grund
                elif not st.get("offset_gelesen"):
                    aktion, grund = "warten", ("Schreiben gesperrt: Offset ist nicht lesbar, ein Schreibvorgang "
                                               "ließe sich nicht bestätigen (homematicip_local meldet Fehler nur im Log).")
                elif changes >= int(oc["max_changes_per_run"]):
                    aktion, grund = "warten", "Pro Durchgang höchstens " + str(oc["max_changes_per_run"]) + " Räume."
                else:
                    try:
                        real = write_offset(self.ha_url, token, r, new, float(oc["readback_delay_s"]))
                    except Exception as exc:  # noqa: BLE001
                        print(f"{rid}: Offset schreiben fehlgeschlagen: {exc!r}", flush=True)
                        self._set_action(st, "Fehler", f"Schreiben fehlgeschlagen: {exc!r}"[:200])
                        continue
                    if real is None or abs(real - new) > 1e-9:
                        self._set_action(st, "Fehler", f"Offset nach Schreiben {real}, erwartet {new:+g}.")
                        continue
                    st["offset_log"].append([now, new - offsets[rid]])
                    st["offset"], st["offset_geaendert"] = real, now
                    self._protokoll(now, r, offsets[rid], real, grund)
                    changes += 1
                    print(f"{rid}: Offset {offsets[rid]:+g} -> {real:+g} ({grund})", flush=True)
            if not st.get("offset_gelesen"):
                grund += " (Offset nicht lesbar: Schätzwert aus letztem Schreibvorgang/Startwert)"
            if manuell and aktion not in ("warten",):
                grund += " (Raum manuell gedreht)"
            self._set_action(st, aktion, grund)
        self._save_state()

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
    good = {"stunden": 20, "empfehlung": "OK", "zwangsoffen": 0, "ventil_mittel": 80, "abweichung": 1.2, "unter_soll": 0}
    kw = dict(hours_since_change=10, day_change=0, setpoint_age_h=None, available=True)
    assert decide_offset(good, 0, 0, {}, **kw)[:2] == ("+", 0.5)
    assert decide_offset(good, 3.5, 0, {}, **kw)[0] == "Ring -"            # offset exhausted -> ring
    assert decide_offset(good, 3.5, 0, {}, ring=5, **kw)[0] == "Ring -"
    assert decide_offset(good, 3.5, 0, {}, ring=1, **kw)[0] == "halten"    # ring already minimal
    assert decide_offset(good, 3.0, 0, {}, **kw)[:2] == ("+", 3.5)         # device limit +3.5
    assert decide_offset(good, 0, 0, {}, **{**kw, "hours_since_change": 2})[0] == "warten"
    assert decide_offset(good, 0, 0, {}, **{**kw, "day_change": 1.0})[0] == "warten"
    assert decide_offset(good, 0, 0, {}, **{**kw, "setpoint_age_h": 1})[0] == "warten"
    assert decide_offset(good, 0, 0, {}, **{**kw, "available": False})[0] == "warten"
    assert decide_offset({**good, "zwangsoffen": 100}, 0, 0, {}, **kw)[0] == "warten"
    cold = {**good, "abweichung": -1.0, "unter_soll": 60, "ventil_mittel": 100}
    assert decide_offset(cold, 1.0, 0, {}, **kw)[:2] == ("-", 0.5)          # take step back
    assert decide_offset(cold, 0, 0, {}, ring=4, **kw)[0] == "Ring +"      # valve open: ring up
    assert decide_offset(cold, 0, 0, {}, ring=8, **kw)[0] == "halten"      # ring maxed: curve/pump
    assert decide_offset(cold, 0, 0, {"ring_max": 6}, ring=6, **kw)[0] == "halten"  # 1-6 valve maxed
    assert room_ring_max({"ring_max": 6}) == 6 and room_ring_max({}) == 8
    assert decide_offset(good, 3.5, 0, {"ring_fest": True}, ring=None, **kw)[0] == "halten"  # no presetting
    assert decide_offset(cold, 0, 0, {"ring_fest": True}, ring=None, **kw)[0] == "halten"
    cold_s = [{"t": t0 + i * 300, "temp": 19.0, "target": 21.0} for i in range(30)]
    assert emergency_room(cold_s, 1.0, 0.0, {}) and not emergency_room(cold_s, 0.0, 0.0, {})
    assert not emergency_room(cold_s[:10], 1.0, 0.0, {})
    assert _find_key({"a": [{"b": {"TEMPERATURE_OFFSET": 1.5}}]}, "TEMPERATURE_OFFSET") == 1.5
    plan = Series([(t0, "off"), (t0 + 3600, "on"), (t0 + 10 * 3600, "off")])
    sp = Series([(t0, 18.0), (t0 + 3600 + 60, 20.0), (t0 + 10 * 3600 + 60, 18.0)])
    pl = sample_room(t0, t0 + 12 * 3600, active=on, valve=hold("50"), setpoint=sp, temp=hold("19"),
                     reference=hold("21"), force_open_c=28, plan=plan)
    assert pl and pl[0]["t"] >= t0 + 3600 + 5400 - 300 and pl[-1]["t"] <= t0 + 10 * 3600, (len(pl),)
    assert all(abs(x["target"] - 20.0) < 1e-9 for x in pl)
    assert last_change_age(sp, t0 + 12 * 3600, plan) is None                    # plan-caused only
    assert last_change_age(Series([(t0, 20.0), (t0 + 5000, 21.0)]), t0 + 9000, plan) is not None  # manual
    msgs = discovery_messages("openv", [{"id": "dario", "name": "Dario", "address": "X"}], True)
    assert any(t.endswith("dario_offset_frei/config") for t, _ in msgs)
    assert any(t.endswith("offset_regler/config") for t, _ in msgs)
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
