#!/usr/bin/env python3
"""Passive B7 night logger for the Vitodens 200 (WB2A).

Reads a fixed set of boiler states from the Home Assistant REST API every
15 s and appends a CSV row whenever any value changed (plus a heartbeat row
every 5 min). It never talks to the Optolink bus, so it cannot add traffic
to the boiler link. Stdlib only. Run with: python3 -I b7_logger.py
"""
import csv
import datetime
import os
import time
import urllib.request

HA = "http://192.0.2.12:8123"
TOKEN_FILE = "/etc/optolink/ha-token"
OUT_DIR = "/var/log/optolink-b7"
INTERVAL_S = 15
HEARTBEAT_S = 300
P = "sensor.vitodens_200_wb2a_"
B = "binary_sensor.vitodens_200_wb2a_"
ENTITIES = [
    P + "aktueller_alarm_fehlercode",
    P + "fehlerhistorie_01_anzeige",
    P + "fehlerhistorie_02_anzeige",
    P + "gfa_fehlerhistorie_01",
    P + "gfa_fehlerhistorie_02",
    P + "aktueller_gfa_fehlerstatus",
    B + "brenner_flamme",
    B + "brenner_startphase",
    B + "brenner_taktsperre_aktiv",
    B + "brenner_wiederanlauf_freigegeben",
    P + "rkr_brennerzustand",
    P + "kesseltemperatur",
    P + "kessel_solltemperatur_effektiv",
    P + "brenner_modulationsgrad",
    P + "brenner_starts",
    P + "gfa_leistungs_ansteuerwert_fein",
    P + "geblaesedrehzahl_gfa_p06",
    P + "pumpensteuerung_zustand",
    P + "pumpensteuerung_kessel_unter_soll",
    P + "sensorstatus_kesseltemperatur_anzeige",
]


def read_token():
    with open(TOKEN_FILE, encoding="ascii") as f:
        return f.read().strip()


def fetch(entity_id, token):
    req = urllib.request.Request(
        f"{HA}/api/states/{entity_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json_state(r.read())
    except Exception as exc:  # keep logging even if HA is briefly unreachable
        return f"ERR:{type(exc).__name__}"


def json_state(raw):
    import json

    return str(json.loads(raw).get("state", ""))


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    last_vals = None
    last_write = 0.0
    while True:
        now = datetime.datetime.now().astimezone()
        try:
            token = read_token()
            vals = [fetch(e, token) for e in ENTITIES]
        except OSError as exc:
            vals = [f"ERR:{type(exc).__name__}"] * len(ENTITIES)
        if vals != last_vals or time.time() - last_write >= HEARTBEAT_S:
            path = os.path.join(OUT_DIR, now.strftime("%Y-%m-%d") + ".csv")
            new_file = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f, delimiter=";")
                if new_file:
                    w.writerow(["ts_local"] + ENTITIES)
                w.writerow([now.isoformat(timespec="seconds")] + vals)
            last_vals = vals
            last_write = time.time()
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
