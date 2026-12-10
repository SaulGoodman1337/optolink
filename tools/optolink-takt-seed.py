#!/usr/bin/env python3
"""Seed the pump guard's cycle model (takt_model.py) from Home Assistant history.

Reads the recorder history of the splitter entities via the HA REST API, cuts
it into heating burner cycles exactly like the online learner (flame-off ->
pause -> next burn), trains a fresh TaktModell and prints it as JSON in the
format of the retained MQTT topic ``<mqtt_topic>/pump_guard/takt_modell``.

Publish it *before* restarting the splitter with pump_guard 2.x; the guard
only loads the retained model at start-up while it has not learnt anything:

    tools/optolink-takt-seed.py --url http://homeassistant.local:8123 \\
        --token-file /etc/optolink/ha-token --days 10 > /tmp/takt_seed.json
    tools/optolink-takt-seed.py ... --publish   # needs paho + settings_ini

The history has only the pause level that was configured then (Normaldrehzahl,
usually one value), so the seed teaches the context part (setpoint, valves,
outside temperature, Nachlauf); the effect of the level is learnt live.
Read-only towards Home Assistant.
"""
from __future__ import annotations

import argparse
import bisect
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
for cand in (HERE.parent / "config" / "optolink-splitter", Path("/opt/optolink")):
    if (cand / "takt_model.py").exists():
        sys.path.insert(0, str(cand))
        break
import takt_model as tm  # noqa: E402

P = "vitodens_200_wb2a"
E_FLAME = f"binary_sensor.{P}_brenner_flamme"
E_SOLL = f"sensor.{P}_kessel_solltemperatur_effektiv"
E_VALVE = f"sensor.{P}_umschaltventil_stellung"
E_AUSSEN = f"sensor.{P}_aussentemperatur"
E_LOW = f"number.{P}_pumpensteuerung_normaldrehzahl"
E_NACHLAUF = f"number.{P}_pumpensteuerung_nachlauf"
E_NACHLAUF_AKTIV = f"switch.{P}_pumpensteuerung_nachlauf_aktiv"
E_VORBOOST = f"switch.{P}_pumpensteuerung_vorboost_aktiv"
E_GUARD = f"switch.{P}_pumpensteuerung_aktiv"
E_WW = f"binary_sensor.{P}_speicherladepumpe_status"
VALVE_SUFFIX = "_ventil_offnungsgrad"


def fetch(url, token, start, end, entities):
    q = urllib.parse.urlencode({"end_time": end.isoformat().replace("+00:00", "Z"),
                                "filter_entity_id": ",".join(entities)})
    req = urllib.request.Request(
        f"{url.rstrip('/')}/api/history/period/{start.isoformat().replace('+00:00', 'Z')}?{q}"
        "&minimal_response&no_attributes", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.load(r)


def valve_entities(url, token):
    req = urllib.request.Request(f"{url.rstrip('/')}/api/states", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return sorted(s["entity_id"] for s in json.load(r)
                      if s["entity_id"].startswith("sensor.") and s["entity_id"].endswith(VALVE_SUFFIX))


class Step:
    def __init__(self, pts, numeric=True):
        pts = sorted(pts)
        self.t = [p[0] for p in pts]
        self.v = [self._num(p[1]) if numeric else p[1] for p in pts]

    @staticmethod
    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def at(self, t):
        i = bisect.bisect_right(self.t, t) - 1
        return self.v[i] if i >= 0 else None

    def mean(self, a, b):
        i = max(0, bisect.bisect_right(self.t, a) - 1)
        acc = w = 0.0
        while i < len(self.t) and self.t[i] < b:
            t0, t1 = max(a, self.t[i]), (min(b, self.t[i + 1]) if i + 1 < len(self.t) else b)
            if isinstance(self.v[i], float) and t1 > t0:
                acc += self.v[i] * (t1 - t0)
                w += t1 - t0
            i += 1
        return acc / w if w else None

    def any_in(self, a, b, pred):
        return pred(self.at(a)) or any(pred(v) for t, v in zip(self.t, self.v) if a <= t <= b)


def cycles(series, valves):
    def s(eid, numeric=True):
        return Step(series.get(eid, []), numeric)
    flame = sorted(series.get(E_FLAME, []))
    soll, aussen, low, nl = s(E_SOLL), s(E_AUSSEN), s(E_LOW), s(E_NACHLAUF)
    valve, nla, vb, guard, ww = (s(E_VALVE, False), s(E_NACHLAUF_AKTIV, False), s(E_VORBOOST, False),
                                 s(E_GUARD, False), s(E_WW, False))
    trv = [s(e) for e in valves]
    ons = [t for (t, st), (_, sp) in zip(flame[1:], flame[:-1]) if st == "on" and sp == "off"]
    offs = [t for (t, st), (_, sp) in zip(flame[1:], flame[:-1]) if st == "off" and sp == "on"]
    out = []
    for t_off in offs:
        j = bisect.bisect_right(ons, t_off)
        if j >= len(ons):
            break
        t_on = ons[j]
        k = bisect.bisect_right(offs, t_on)
        if k >= len(offs):
            break
        t_off2 = offs[k]
        pause, burn = t_on - t_off, t_off2 - t_on
        if not (0 < pause <= tm.PAUSE_MAX_S and 0 < burn <= tm.BURN_MAX_S):
            continue
        a, b = t_off - 60, t_off2
        if valve.any_in(a, b, lambda v: v is None or "Heizen" not in str(v)):
            continue
        if ww.any_in(a, b, lambda v: v == "on") or guard.any_in(a, b, lambda v: v != "on"):
            continue
        vals = [x for x in (tv.mean(t_off, t_on) for tv in trv) if x is not None]
        ctx = {"soll": soll.mean(t_off - 120, t_off), "ventile": (sum(vals) / len(vals)) if vals else None,
               "aussen": aussen.mean(t_off, t_on),
               "nachlauf_min": (nl.at(t_off) or 0.0) if nla.at(t_off) == "on" else 0.0}
        if ctx["soll"] is None or ctx["soll"] < 20:
            continue
        out.append((ctx, int(low.at(t_off) or 20), vb.at(t_off) == "on", pause, burn))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--publish", action="store_true", help="publish retained via the splitter's MQTT settings")
    ap.add_argument("--settings", default="/opt/optolink")
    args = ap.parse_args(argv)
    token = Path(args.token_file).read_text().strip()
    valves = valve_entities(args.url, token)
    ents = [E_FLAME, E_SOLL, E_VALVE, E_AUSSEN, E_LOW, E_NACHLAUF, E_NACHLAUF_AKTIV, E_VORBOOST, E_GUARD, E_WW] + valves
    series = {}
    now = datetime.now(timezone.utc)
    for d in range(args.days, 0, -1):
        for lst in fetch(args.url, token, now - timedelta(days=d), now - timedelta(days=d - 1), ents):
            if lst:
                eid = lst[0]["entity_id"]
                series.setdefault(eid, []).extend(
                    (datetime.fromisoformat(e["last_changed"]).timestamp(), e["state"]) for e in lst)
    data = cycles(series, valves)
    lerner = tm.TaktLerner()
    for ctx, stufe, vb, pause, burn in data:
        lerner.modell.lerne(ctx, stufe, vb, pause, burn)
    lerner.gelernt = len(data)
    kurz = sum(1 for c in data if c[4] < tm.KURZ_S)
    print(f"# {len(data)} Zyklen, davon {kurz} Kurzbrände, {len(valves)} Ventilsensoren", file=sys.stderr)
    payload = json.dumps(lerner.to_dict(), separators=(",", ":"))
    if not args.publish:
        print(payload)
        return 0
    sys.path.insert(0, args.settings)
    import settings_ini as s  # noqa: E402
    import paho.mqtt.client as paho  # noqa: E402
    try:
        c = paho.Client(paho.CallbackAPIVersion.VERSION2, "olswitch_taktseed")
    except Exception:
        c = paho.Client(client_id="olswitch_taktseed")
    creds = getattr(s, "mqtt_user", None)
    if creds:
        user, _, pwd = str(creds).partition(":")
        c.username_pw_set(user, password=(pwd or None))
    host, _, port = str(s.mqtt_broker).partition(":")
    c.connect(host, int(port or 1883))
    c.loop_start()
    topic = str(getattr(s, "mqtt_topic", "openv")).rstrip("/") + "/pump_guard/takt_modell"
    c.publish(topic, payload, retain=True).wait_for_publish(10)
    c.loop_stop()
    print(f"# veröffentlicht: {topic} ({len(payload)} Bytes)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
