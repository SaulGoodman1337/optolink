#!/opt/optolink/venv/bin/python
"""Heizkurven-Assistent: lernt das Haus und schlägt Neigung/Niveau vor.

Der WB2A berechnet das Vorlaufsoll des Heizkreises A1/M1 aus der *gedämpften*
Außentemperatur nach der Viessmann-Kennlinie (am Gerät verifiziert, Rest
-0,22 +/- 0,08 K über 1800 Stichproben)::

    DAR = AT_gedämpft - RT_soll
    VL  = RT_soll + Niveau - Neigung * DAR * (1.4347 + 0.021*DAR + 247.9e-6*DAR²)

begrenzt auf C5 (Vorlauf min) und C6 (Vorlauf max). Dieser Dienst lernt aus
den Daten, die Home Assistant ohnehin hat, welches Vorlaufsoll das Haus
wirklich braucht, und leitet daraus die passende Kennlinie ab:

1. *Stundenarchiv* (``/var/lib/optolink-heizkurve/archiv.json``): aus der
   HA-Historie (5-min-Raster) je Stunde Außentemperatur, gedämpfte
   Außentemperatur, Raumtemperatur der Raumregelung, Vorlaufsoll bei laufender
   Heizkreispumpe, Raumsoll, Phase (Tag/Nacht), Morgenboost, Kamin, Gas. Das
   Archiv wächst über die Recorder-Aufbewahrung von HA hinaus (``archive_days``).
2. *Kessel-Dämpfung*: Zeitkonstante, mit der die Firmware die Außentemperatur
   glättet (Tiefpass erster Ordnung, Gitter 2..48 h).
3. *Energiesignatur* aus dem Gaszähler: Tagesgas = Grundlast (Warmwasser) +
   k * max(0, Heizgrenze - Außentemperatur). Liefert die Heizgrenze.
4. *Bedarfspunkte*: zusammenhängende Tagphasen-Blöcke (>= 3 h, Pumpe an, kein
   Morgenboost, kein Kamin, Vorlaufsoll nicht an C5/C6). Pro Block::

       VL_bedarf = VL_mittel + G * (Raumziel - Raum_mittel) - Raumtrend / a

   G = dVL/dRaum aus dem Bedarfsmodell, a = Heizkoeffizient aus dem
   Auskühlverhalten (Stunden mit Pumpe aus: dT/dt = -b (Ti - Ta) + c) und dem
   stationären Gleichgewicht. Die Korrektur gleicht aus, dass die Raumregelung
   den Raum nicht exakt auf dem Ziel hält.
5. *Bedarfskennlinie* (Heizkörper-Physik, Exponent n ~ 1,3)::

       VL_bedarf(Ta) = Raumziel + K * max(0, Heizgrenze - Ta_haus)^(1/n)

   K per Kleinste-Quadrate, Heizgrenze per Gittersuche mit der Energiesignatur
   als Vorwissen, Ta_haus = Außentemperatur durch die gelernte Hauszeitkonstante
   geglättet (Gitter, nur wenn klar besser als die Kesseldämpfung).
6. *Optimale Kennlinie*: Gittersuche Neigung 0,2..3,5 (0,1) x Niveau -13..40
   (1 K), die die Bedarfskennlinie zwischen Norm-Außentemperatur und Heizgrenze
   am besten trifft (mit C5/C6-Begrenzung und gelerntem Kennlinienrest).
7. *Prognose*: Stundenvorhersage der HA-Wetter-Entität (``weather.get_forecasts``),
   je Vorlaufzeit gelernter Prognosefehler (Vergleich mit dem Kesselfühler) wird
   abgezogen. Damit werden die gedämpfte Außentemperatur des Kessels und die
   Hauswirkung für 48 h vorausgerechnet: Vorlaufsoll nach aktueller Kennlinie vs.
   Bedarf. Daraus die *Niveau-Empfehlung für die nächste Tagphase* (bei
   aktueller Neigung) und eine Gasprognose aus der Energiesignatur.

Automatik (Schalter ``Automatik``, Standard AUS, nur auf ausdrücklichen
Wunsch einschalten): schreibt höchstens einmal täglich (``niveau_uhrzeit``) das
Niveau D4 und höchstens einmal pro Woche (``neigung_wochentag``) die Neigung D3
in kleinen Schritten über die vorhandenen ``/set``-Topics des Splitters, nur in
den Grenzen von ``auto`` in der Konfiguration, nur bei ausreichender Konfidenz,
mit Rücklesen über Home Assistant. Rücklesefehler schalten die Automatik ab.
D3/D4 sind Codieradressen (EEPROM), deshalb die knappen Budgets; jede
Schreibaktion wird gezählt. Beim ersten Einschalten werden die Ausgangswerte
gespeichert; der Taster ``Ausgangswerte wiederherstellen`` schreibt sie zurück.

Ohne Automatik liest der Dienst nur (HA-REST) und veröffentlicht MQTT-Discovery
unter ``<mqtt_topic>/heizkurve/*`` (Gerät "Heizkurven-Assistent").

Konfiguration ``/etc/optolink/heizkurve.json`` (alle Schlüssel optional außer
``weather``; Vorlage ``config/optolink-splitter/heizkurve.example.json``).
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request

CONFIG_FILE = os.environ.get("OPTOLINK_HEIZKURVE_CONFIG", "/etc/optolink/heizkurve.json")
STATE_DIR = os.environ.get("OPTOLINK_HEIZKURVE_STATE_DIR", "/var/lib/optolink-heizkurve")
TOKEN_FILE = "/etc/optolink/ha-token"
APP_DIR = "/opt/optolink"
VERSION = "1.2.1"

P = "vitodens_200_wb2a_"
DEFAULT_ENTITIES = {
    "aussen": f"sensor.{P}aussentemperatur",
    "aussen_gedaempft": f"sensor.{P}aussentemperatur_gedaempft",
    "raum": f"sensor.{P}raumregelung_raumtemperatur",
    "raumsoll_aktuell": f"sensor.{P}heizkreis_m1_raumsolltemperatur_aktuell",
    "raumziel": f"sensor.{P}raumregelung_basis_sollwert",
    "raumziel_ersatz": f"number.{P}heizkreis_m1_raumsolltemperatur_normal",
    "vorlaufsoll": f"sensor.{P}heizkreis_m1_vorlaufsolltemperatur",
    "pumpe": f"binary_sensor.{P}heizkreis_m1_pumpe_ausgang",
    "phase": f"sensor.{P}raumregelung_phase",
    "regelstatus": f"sensor.{P}raumregelung_status",
    "neigung": f"number.{P}heizkreis_m1_heizkennlinie_neigung_d3_einstellung",
    "niveau": f"number.{P}heizkreis_m1_heizkennlinie_niveau_d4_einstellung",
    "vorlauf_min": f"number.{P}heizkreis_m1_vorlauf_min_c5_einstellung",
    "vorlauf_max": f"number.{P}heizkreis_m1_vorlauf_max_c6_einstellung",
    "betriebsart": f"select.{P}heizkreis_m1_betriebsart",
    "kamin": "input_boolean.kaminangeheizt",
    "gas": "sensor.gaszahler_gas_volumen",
}
DEFAULTS = {
    "weather": None,
    "entities": {},
    "interval_minutes": 15,
    "archive_days": 400,
    "seed_days": 10,
    "norm_aussen": -12.0,
    "heizkoerper_exponent": 1.3,
    "day_phase_text": "tag",
    "boost_text": "boost",
    "block_min_hours": 3,
    "block_skip_hours": 2,
    "ha_url": None,
    # Taktrisiko-Prognose des Pumpenwächters (Attribut risiko_soll); bewusst nicht in "entities",
    # damit die großen Attribute nicht in die Historienabfrage geraten.
    "takt_entity": f"sensor.{P}pumpensteuerung_takt_zustand",
    "auto": {
        "niveau_min": -5, "niveau_max": 10,
        "neigung_min": 0.5, "neigung_max": 1.6,
        "niveau_uhrzeit": "04:30", "neigung_wochentag": 6,
        "max_niveau_schritt": 1, "neigung_schritt": 0.1,
        "min_konfidenz": "mittel",
        # Niveau nur senken, wenn der Pumpenwächter für das neue Vorlaufsoll höchstens diesen Anteil
        # Kurzbrände (< 2 min) erwartet; ohne Takt-Daten gilt keine Sperre.
        "max_takt_risiko": 0.4,
        # Harte Sperre: ohne "schreiben_erlaubt": true schreibt der Dienst nie D3/D4,
        # der Automatik-Schalter ist in HA nicht verfügbar (Daniel 10.12.2026: nur lernen + vorschlagen).
        "schreiben_erlaubt": False,
    },
}
KONFIDENZ = {"keine": 0, "gering": 1, "mittel": 2, "gut": 3}
SAMPLE_S = 300
RETRY_S = 120


# --------------------------------------------------------------------------- #
# Kennlinie und Physik (rein, testbar)
# --------------------------------------------------------------------------- #
def viessmann_vl(tad: float, rs: float, neigung: float, niveau: float) -> float:
    """Vorlaufsoll der Viessmann-Kennlinie (ohne C5/C6-Begrenzung)."""
    dar = tad - rs
    return rs + niveau - neigung * dar * (1.4347 + 0.021 * dar + 247.9e-6 * dar * dar)


def clamp(v: float, lo: float | None, hi: float | None) -> float:
    if lo is not None and v < lo:
        return lo
    if hi is not None and v > hi:
        return hi
    return v


def lowpass(prev: float | None, x: float, dt_h: float, tau_h: float) -> float:
    if prev is None or tau_h <= 0:
        return x
    return prev + (1.0 - math.exp(-dt_h / tau_h)) * (x - prev)


def demand_vl(ta_h: float, target: float, model: dict) -> float:
    """Benötigtes Vorlaufsoll nach der gelernten Bedarfskennlinie."""
    x = max(0.0, model["heizgrenze"] - ta_h)
    return target + model["k"] * x ** (1.0 / model["exponent"])


def demand_gain(ta_h: float, target: float, model: dict | None) -> float:
    """G = dVL/dRaumziel (Heizgrenze verschiebt sich mit dem Raumziel)."""
    if not model:
        return 2.0
    x = max(0.5, model["heizgrenze"] - ta_h)
    n = model["exponent"]
    return clamp(1.0 + model["k"] / n * x ** (1.0 / n - 1.0), 1.0, 4.0)


def _lsq(rows: list[list[float]], ys: list[float], ws: list[float] | None = None) -> list[float] | None:
    """Gewichtete kleinste Quadrate per Normalgleichung (kleine Systeme)."""
    if not rows:
        return None
    n = len(rows[0])
    m = [[0.0] * n for _ in range(n)]
    b = [0.0] * n
    for i, r in enumerate(rows):
        w = ws[i] if ws else 1.0
        for j in range(n):
            b[j] += w * r[j] * ys[i]
            for k in range(n):
                m[j][k] += w * r[j] * r[k]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        b[c], b[p] = b[p], b[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                for k in range(c, n):
                    m[r][k] -= f * m[c][k]
                b[r] -= f * b[c]
    return [b[i] / m[i][i] for i in range(n)]


def lowpass_series(hours: list[dict], key: str, tau_h: float) -> list[float | None]:
    out, y, last_t = [], None, None
    for h in hours:
        x = h.get(key)
        if x is None:
            out.append(y)
            continue
        dt_h = 1.0 if last_t is None else max(1.0, (h["t"] - last_t) / 3600.0)
        if dt_h > 12:
            y = None
        y = lowpass(y, x, dt_h, tau_h)
        last_t = h["t"]
        out.append(y)
    return out


def fit_damping(hours: list[dict], taus=None) -> dict | None:
    """Zeitkonstante der gedämpften Außentemperatur des Kessels."""
    taus = taus or [2, 3, 4, 6, 8, 10, 12, 14, 16, 18, 20, 24, 30, 36, 48]
    best = None
    for tau in taus:
        lp = lowpass_series(hours, "ta", tau)
        err = [h["tad"] - y for i, (h, y) in enumerate(zip(hours, lp))
               if i >= 2 * tau and y is not None and h.get("tad") is not None]
        if len(err) < 48:
            continue
        bias = sum(err) / len(err)
        rmse = math.sqrt(sum((e - bias) ** 2 for e in err) / len(err))
        if best is None or rmse < best["rmse"]:
            best = {"tau": float(tau), "bias": bias, "rmse": rmse, "n": len(err)}
    return best


def daily_gas(hours: list[dict], tz_offset_fn=None) -> list[dict]:
    days: dict[str, list[dict]] = {}
    for h in hours:
        key = dt.datetime.fromtimestamp(h["t"]).strftime("%Y-%m-%d")
        days.setdefault(key, []).append(h)
    out = []
    for key, hs in sorted(days.items()):
        gas = [h.get("gas") for h in hs]
        ta = [h["ta"] for h in hs if h.get("ta") is not None]
        if len(hs) < 22 or any(g is None for g in gas) or len(ta) < 20:
            continue
        total = sum(gas)
        if not 0 <= total < 50:
            continue
        out.append({"tag": key, "ta": sum(ta) / len(ta), "gas": total})
    return out


def energy_signature(days: list[dict]) -> dict | None:
    """Tagesgas = Grundlast + k * max(0, Heizgrenze - Ta)."""
    if len(days) < 10:
        return None
    tas = [d["ta"] for d in days]
    if max(tas) - min(tas) < 4:
        return None
    best = None
    for thg10 in range(80, 241, 5):
        thg = thg10 / 10.0
        xs = [max(0.0, thg - d["ta"]) for d in days]
        ys = [d["gas"] for d in days]
        sol = _lsq([[x, 1.0] for x in xs], ys)
        if not sol or sol[0] <= 0:
            continue
        k, base = sol
        if base < 0:
            base = 0.0
            k = sum(x * y for x, y in zip(xs, ys)) / max(1e-9, sum(x * x for x in xs))
        sse = sum((y - base - k * x) ** 2 for x, y in zip(xs, ys))
        if best is None or sse < best[0]:
            best = (sse, thg, k, base)
    if not best:
        return None
    sse, thg, k, base = best
    return {"heizgrenze": thg, "k": k, "grundlast": base, "tage": len(days),
            "rmse": math.sqrt(sse / len(days))}


def cooling_fit(hours: list[dict], ta_h: list[float | None]) -> dict | None:
    """Auskühlen bei Pumpe aus: dTi/dt = -b (Ti - Ta_haus) + c (1/h)."""
    rows, ys = [], []
    for i in range(1, len(hours)):
        h, prev = hours[i], hours[i - 1]
        if h.get("pump") is None or h["pump"] > 0.0 or prev.get("pump") is None or prev["pump"] > 0.0:
            continue
        if h.get("kamin") or h.get("ti0") is None or h.get("ti1") is None or ta_h[i] is None:
            continue
        ti = (h["ti0"] + h["ti1"]) / 2
        rows.append([-(ti - ta_h[i]), 1.0])
        ys.append(h["ti1"] - h["ti0"])
    if len(rows) < 12:
        return None
    sol = _lsq(rows, ys)
    if not sol or not 0.001 < sol[0] < 0.2:
        return None
    return {"b": sol[0], "c": sol[1], "n": len(rows)}


def demand_points(hours: list[dict], ta_h: list[float | None], cfg: dict,
                  model: dict | None = None, cool: dict | None = None) -> list[dict]:
    """Zusammenhängende Tagphasen-Blöcke -> Bedarfspunkte (Ta_haus, VL_bedarf)."""
    c5, c6 = cfg.get("_c5"), cfg.get("_c6")
    minh, skip = int(cfg["block_min_hours"]), int(cfg["block_skip_hours"])
    blocks, cur, since_day = [], [], 0
    for i, h in enumerate(hours):
        day = (h.get("day") or 0) >= 0.99
        since_day = since_day + 1 if day else 0
        ok = (day and since_day > skip and not h.get("boost") and not h.get("kamin")
              and (h.get("pump") or 0) >= 0.9 and h.get("vl") is not None and h.get("ti0") is not None
              and h.get("ti1") is not None and h.get("target") is not None and ta_h[i] is not None
              and (c5 is None or h["vl"] > c5 + 0.5) and (c6 is None or h["vl"] < c6 - 0.5))
        if ok and cur and h["t"] - hours[cur[-1]]["t"] > 3600:  # Lücke beendet den Block
            blocks.append(cur)
            cur = []
        if ok:
            cur.append(i)
        elif cur:
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)
    pts = []
    for blk in blocks:
        if len(blk) < minh:
            continue
        hs = [hours[i] for i in blk]
        n = len(hs)
        vl = sum(h["vl"] for h in hs) / n
        ti = sum((h["ti0"] + h["ti1"]) / 2 for h in hs) / n
        target = sum(h["target"] for h in hs) / n
        tah = sum(ta_h[i] for i in blk) / n
        tad = [h["tad"] for h in hs if h.get("tad") is not None]
        rate = (hs[-1]["ti1"] - hs[0]["ti0"]) / n           # K/h
        g = demand_gain(tah, target, model)
        corr = g * (target - ti)
        a = None
        if cool:
            # stationär: a (VL - Ti) = b (Ti - Ta) - c + Trend
            a = (cool["b"] * (ti - tah) - cool["c"] + rate) / max(1.0, vl - ti)
            if a and a > 0.002:
                corr -= rate / a
            else:
                a = None
        corr = clamp(corr, -6.0, 6.0)
        pts.append({"t": hs[0]["t"], "stunden": n, "ta_h": tah, "tad": sum(tad) / len(tad) if tad else None,
                    "vl": vl, "ti": ti, "ziel": target, "trend": rate, "a": a,
                    "vl_bedarf": vl + corr, "korrektur": corr})
    return pts


def fit_demand(points: list[dict], target: float, exponent: float,
               prior: float | None, prior_sd: float = 1.5) -> dict | None:
    """K und Heizgrenze der Bedarfskennlinie (Gitter + geschlossene Lösung)."""
    if not points:
        return None
    if prior is None:
        prior, prior_sd = target - 4.0, 3.0
    tmax = max(p["ta_h"] for p in points)
    best = None
    lo = max(int(math.ceil((tmax + 0.5) * 4)), 32)
    for q in range(lo, 4 * 25 + 1):
        thg = q / 4.0
        xs = [max(0.0, thg - p["ta_h"]) ** (1.0 / exponent) for p in points]
        ys = [p["vl_bedarf"] - p["ziel"] for p in points]
        ws = [p["stunden"] for p in points]
        den = sum(w * x * x for w, x in zip(ws, xs))
        if den <= 0:
            continue
        k = sum(w * x * y for w, x, y in zip(ws, xs, ys)) / den
        if k <= 0:
            continue
        mse = sum(w * (y - k * x) ** 2 for w, x, y in zip(ws, xs, ys)) / sum(ws)
        obj = mse + ((thg - prior) / prior_sd) ** 2
        if best is None or obj < best[0]:
            best = (obj, thg, k, mse)
    if not best:
        return None
    _, thg, k, mse = best
    return {"heizgrenze": thg, "k": k, "exponent": exponent, "rmse": math.sqrt(mse),
            "punkte": len(points), "ziel": target}


def konfidenz(points: list[dict], model: dict | None) -> str:
    if not points or not model:
        return "keine"
    span = max(p["ta_h"] for p in points) - min(p["ta_h"] for p in points)
    if len(points) >= 7 and span >= 6 and model["rmse"] < 1.5:
        return "gut"
    if len(points) >= 3 and span >= 2.5 and model["rmse"] < 2.5:
        return "mittel"
    return "gering"


def fit_viessmann(model: dict, target: float, cfg: dict, rest: float = 0.0,
                  neigungen=None, niveaus=None) -> dict:
    """Neigung/Niveau, die die Bedarfskennlinie am besten treffen."""
    c5, c6 = cfg.get("_c5"), cfg.get("_c6")
    lo = float(cfg["norm_aussen"])
    hi = min(model["heizgrenze"] - 1.0, 18.0)
    grid = []
    t = lo
    while t <= hi + 1e-9:
        need = clamp(demand_vl(t, target, model), c5, c6)
        # Gewicht: Bereich, in dem die meisten Heizstunden liegen, doppelt
        w = 2.0 if -5.0 <= t <= 10.0 else 1.0
        grid.append((t, need, w))
        t += 1.0
    neigungen = neigungen or [x / 10.0 for x in range(2, 36)]
    niveaus = niveaus or list(range(-13, 41))
    best = None
    for n in neigungen:
        for niv in niveaus:
            sse = 0.0
            for ta, need, w in grid:
                vl = clamp(viessmann_vl(ta, target, n, niv) + rest, c5, c6)
                sse += w * (vl - need) ** 2
            if best is None or sse < best[0] - 1e-9:
                best = (sse, n, niv)
    sse, n, niv = best
    wsum = sum(g[2] for g in grid)
    return {"neigung": n, "niveau": niv, "rmse": math.sqrt(sse / wsum) if wsum else 0.0,
            "ta_von": lo, "ta_bis": hi}


def curve_table(target, n_now, niv_now, n_opt, niv_opt, model, cfg, rest=0.0):
    c5, c6 = cfg.get("_c5"), cfg.get("_c6")
    out = []
    for ta in range(-15, 21, 1):
        row = {"ta": ta,
               "aktuell": round(clamp(viessmann_vl(ta, target, n_now, niv_now) + rest, c5, c6), 1)}
        if n_opt is not None:
            row["empfohlen"] = round(clamp(viessmann_vl(ta, target, n_opt, niv_opt) + rest, c5, c6), 1)
        if model:
            row["bedarf"] = round(clamp(demand_vl(ta, target, model), c5, c6), 1)
        out.append(row)
    return out


# --------------------------------------------------------------------------- #
# Prognose
# --------------------------------------------------------------------------- #
LEAD_BUCKETS = ((0, 6), (6, 12), (12, 24), (24, 48))


def lead_bucket(lead_h: float) -> str | None:
    for lo, hi in LEAD_BUCKETS:
        if lo <= lead_h < hi:
            return f"{lo}-{hi}"
    return None


def update_forecast_bias(state: dict, hours: list[dict], now: float, alpha: float = 0.05) -> None:
    """Vergleicht gespeicherte Prognosen mit dem Kesselfühler (Stundenmittel)."""
    pend = state.setdefault("fc_pending", [])
    bias = state.setdefault("fc_bias", {})
    by_t = {h["t"]: h for h in hours}
    keep = []
    for issued, target_t, temp in pend:
        h = by_t.get(target_t)
        if h is not None and h.get("ta") is not None:
            b = lead_bucket((target_t - issued) / 3600.0)
            if b:
                e = temp - h["ta"]
                old = bias.get(b)
                bias[b] = {"bias": e if old is None else old["bias"] + alpha * (e - old["bias"]),
                           "n": 1 if old is None else old["n"] + 1}
        elif target_t > now - 3 * 3600:
            keep.append([issued, target_t, temp])
    state["fc_pending"] = keep[-400:]


def remember_forecast(state: dict, forecast: list[dict], now: float) -> None:
    issued = int(now // 3600 * 3600)
    have = {(p[0], p[1]) for p in state.setdefault("fc_pending", [])}
    for f in forecast:
        tt = int(f["t"] // 3600 * 3600)
        lead = (tt - issued) / 3600.0
        if lead in (3, 6, 9, 12, 18, 24, 36) and (issued, tt) not in have:
            state["fc_pending"].append([issued, tt, f["temp"]])


def corrected_forecast(forecast: list[dict], state: dict, now: float) -> list[dict]:
    bias = state.get("fc_bias") or {}
    out = []
    for f in forecast:
        b = bias.get(lead_bucket(max(0.0, (f["t"] - now) / 3600.0)) or "")
        corr = b["bias"] if b and b.get("n", 0) >= 5 else 0.0
        out.append({**f, "temp_korr": f["temp"] - corr})
    return out


def day_hours(hours: list[dict], days: int = 7) -> set[int]:
    """Lokale Stunden, in denen in den letzten Tagen die Tagphase lief."""
    if not hours:
        return set(range(6, 20))
    cut = hours[-1]["t"] - days * 86400
    cnt: dict[int, list[int]] = {}
    for h in hours:
        if h["t"] < cut or h.get("day") is None:
            continue
        hr = dt.datetime.fromtimestamp(h["t"]).hour
        c = cnt.setdefault(hr, [0, 0])
        c[0] += 1 if h["day"] >= 0.5 else 0
        c[1] += 1
    out = {hr for hr, (d, n) in cnt.items() if n and d / n >= 0.5}
    return out or set(range(6, 20))


def plan(forecast: list[dict], *, ta_h0: float, tad0: float, tau_house: float, tau_fw: float,
         fw_bias: float, target: float, neigung: float, niveau: float, rest: float,
         model: dict | None, cfg: dict, tag: set[int], now: float) -> list[dict]:
    """48-h-Vorschau: gedämpfte AT des Kessels, Vorlaufsoll und Bedarf."""
    c5, c6 = cfg.get("_c5"), cfg.get("_c6")
    out, tah, tad_lp = [], ta_h0, tad0 - fw_bias
    last = now
    for f in sorted(forecast, key=lambda x: x["t"]):
        if f["t"] <= now - 1800:
            continue
        dt_h = max(0.0, (f["t"] - last) / 3600.0)
        last = f["t"]
        ta = f.get("temp_korr", f["temp"])
        tah = lowpass(tah, ta, dt_h, tau_house)
        tad_lp = lowpass(tad_lp, ta, dt_h, tau_fw)
        tad = tad_lp + fw_bias
        vl = clamp(viessmann_vl(tad, target, neigung, niveau) + rest, c5, c6)
        row = {"t": int(f["t"]), "ta": round(ta, 1), "ta_haus": round(tah, 1), "ta_kessel": round(tad, 1),
               "vl_kurve": round(vl, 1), "tag": dt.datetime.fromtimestamp(f["t"]).hour in tag}
        if model:
            row["vl_bedarf"] = round(clamp(demand_vl(tah, target, model), c5, c6), 1)
        if f.get("wolken") is not None:
            row["wolken"] = f["wolken"]
        out.append(row)
    return out


def next_day_window(rows: list[dict]) -> list[dict]:
    """Zeilen der nächsten zusammenhängenden Tagphase (läuft sie gerade: Rest davon)."""
    out = []
    for r in rows:
        if r["tag"]:
            out.append(r)
        elif out:
            break
    return out


def niveau_empfehlung(rows: list[dict], niveau: float, cfg: dict) -> dict | None:
    win = [r for r in next_day_window(rows) if "vl_bedarf" in r]
    c5 = cfg.get("_c5")
    # nur Stunden, in denen nicht beide Werte an C5 kleben (dort wirkt das Niveau nicht)
    eff = [r for r in win if not (c5 is not None and r["vl_kurve"] <= c5 + 0.05 and r["vl_bedarf"] <= c5 + 0.05)]
    if not eff:
        return None
    delta = sum(r["vl_bedarf"] - r["vl_kurve"] for r in eff) / len(eff)
    return {"delta": delta, "niveau": int(round(niveau + delta)), "stunden": len(eff),
            "von": win[0]["t"], "bis": win[-1]["t"]}


def gas_prognose(rows: list[dict], sig: dict | None, hours: int = 24) -> float | None:
    if not sig or not rows:
        return None
    sel = rows[:hours]
    if len(sel) < hours // 2:
        return None
    ta = sum(r["ta"] for r in sel) / len(sel)
    return (sig["grundlast"] + sig["k"] * max(0.0, sig["heizgrenze"] - ta)) * len(sel) / 24.0


# --------------------------------------------------------------------------- #
# Automatik (Entscheidung rein, Ausführung im Dienst)
# --------------------------------------------------------------------------- #
# Taktrisiko (Pumpenwächter openv/pump_guard/takt -> risiko_soll)
# --------------------------------------------------------------------------- #
def takt_tabelle(attrs: dict | None) -> list[dict]:
    """Sortierte Stützpunkte [{soll, p_kurz, starts_h}] aus den Attributen des Takt-Sensors."""
    out = []
    for e in (attrs or {}).get("risiko_soll") or []:
        try:
            out.append({"soll": float(e["soll"]), "p_kurz": float(e["p_kurz"]),
                        "starts_h": float(e.get("starts_h") or 0.0)})
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out, key=lambda e: e["soll"])


def takt_risiko(tab: list[dict], soll: float | None) -> dict | None:
    """Linear interpoliertes Taktrisiko für ein Vorlaufsoll; außerhalb der Stützpunkte Randwert."""
    if not tab or soll is None:
        return None
    if soll <= tab[0]["soll"] or len(tab) == 1:
        e = tab[0] if soll <= tab[0]["soll"] else tab[-1]
        return {"p_kurz": e["p_kurz"], "starts_h": e["starts_h"], "rand": soll < tab[0]["soll"] - 0.5}
    if soll >= tab[-1]["soll"]:
        e = tab[-1]
        return {"p_kurz": e["p_kurz"], "starts_h": e["starts_h"], "rand": soll > e["soll"] + 0.5}
    for a, b in zip(tab, tab[1:]):
        if a["soll"] <= soll <= b["soll"]:
            f = (soll - a["soll"]) / ((b["soll"] - a["soll"]) or 1.0)
            return {"p_kurz": a["p_kurz"] + f * (b["p_kurz"] - a["p_kurz"]),
                    "starts_h": a["starts_h"] + f * (b["starts_h"] - a["starts_h"]), "rand": False}
    return None


def takt_soll_jetzt(attrs: dict | None) -> float | None:
    return _num(((attrs or {}).get("kontext") or {}).get("soll"))


# --------------------------------------------------------------------------- #
def parse_hhmm(text: str) -> int:
    hh, mm = str(text).split(":")
    return int(hh) * 60 + int(mm)


def decide_auto(*, now_local: dt.datetime, state: dict, acfg: dict, konf: str,
                neigung: float | None, niveau: float | None, opt: dict | None,
                niv_rec: dict | None, blockers: list[str],
                takt=None) -> tuple[str, float] | None | str:
    """Gibt ("niveau"|"neigung", Wert), einen Grund-Text (warten) oder None zurück."""
    if blockers:
        return "gesperrt: " + ", ".join(blockers)
    if KONFIDENZ.get(konf, 0) < KONFIDENZ.get(acfg["min_konfidenz"], 2):
        return f"Konfidenz {konf} zu gering"
    minute = now_local.hour * 60 + now_local.minute
    if minute < parse_hhmm(acfg["niveau_uhrzeit"]):
        return "wartet auf Uhrzeit"
    today = now_local.strftime("%Y-%m-%d")
    week = now_local.strftime("%G-W%V")
    if (opt and neigung is not None and now_local.weekday() == int(acfg["neigung_wochentag"])
            and state.get("auto_neigung_woche") != week and konf == "gut"):
        step = float(acfg["neigung_schritt"])
        diff = opt["neigung"] - neigung
        if abs(diff) >= step - 1e-9:
            new = round(clamp(neigung + math.copysign(step, diff),
                              float(acfg["neigung_min"]), float(acfg["neigung_max"])), 1)
            if abs(new - neigung) >= 0.05:
                return ("neigung", new)
    if niv_rec and niveau is not None and state.get("auto_niveau_tag") != today:
        diff = niv_rec["niveau"] - niveau
        if abs(diff) >= 1:
            st = int(acfg["max_niveau_schritt"])
            new = int(clamp(niveau + max(-st, min(st, diff)), int(acfg["niveau_min"]), int(acfg["niveau_max"])))
            if new < int(niveau) and takt is not None:
                # takt(delta_vl) -> {"p_kurz": ...} oder None (keine Daten = keine Sperre)
                r = takt(new - niveau)
                lim = float(acfg.get("max_takt_risiko", 0.4))
                if r is not None and r["p_kurz"] > lim:
                    return f"Taktrisiko {r['p_kurz'] * 100:.0f} % > {lim * 100:.0f} %, Niveau bleibt"
            if new != int(niveau):
                return ("niveau", float(new))
        return "Niveau passt"
    return "heute bereits geprüft"


# --------------------------------------------------------------------------- #
# Stundenarchiv aus der HA-Historie
# --------------------------------------------------------------------------- #
def _ts(text: str) -> float:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _num(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class Series:
    def __init__(self, points: list[tuple[float, str]]):
        self.points = sorted(points)
        self.times = [p[0] for p in self.points]

    def at(self, t: float):
        i = bisect.bisect_right(self.times, t) - 1
        return self.points[i][1] if i >= 0 else None

    def num(self, t: float) -> float | None:
        return _num(self.at(t))


def series_from_rows(rows: list[dict]) -> Series:
    pts = []
    for r in rows:
        stamp = r.get("last_changed") or r.get("last_updated")
        if stamp:
            pts.append((_ts(stamp), str(r.get("state"))))
    return Series(pts)


def build_hours(series: dict[str, Series], ent: dict, start: float, end: float, cfg: dict) -> list[dict]:
    """Volle Stunden [start, end) aus 5-min-Stichproben."""
    empty = Series([])
    s = {k: series.get(v, empty) for k, v in ent.items()}
    day_txt, boost_txt = cfg["day_phase_text"].lower(), cfg["boost_text"].lower()
    c5 = cfg.get("_c5")
    out = []
    t = start - start % 3600
    if t < start:
        t += 3600
    while t + 3600 <= end:
        samples = [t + SAMPLE_S / 2 + k * SAMPLE_S for k in range(3600 // SAMPLE_S)]
        ta = [x for x in (s["aussen"].num(p) for p in samples) if x is not None]
        if not ta:
            t += 3600
            continue
        tad = [x for x in (s["aussen_gedaempft"].num(p) for p in samples) if x is not None]
        pumps = [s["pumpe"].at(p) for p in samples]
        pumps = [x for x in pumps if x in ("on", "off")]
        vls, rests, rss, tgts = [], [], [], []
        for p in samples:
            vl = s["vorlaufsoll"].num(p)
            rs = s["raumsoll_aktuell"].num(p)
            if rs is not None:
                rss.append(rs)
            tg = s["raumziel"].num(p)
            if tg is None:
                tg = s["raumziel_ersatz"].num(p)
            if tg is not None:
                tgts.append(tg)
            if vl is not None and vl > 0 and s["pumpe"].at(p) == "on":
                vls.append(vl)
            n, niv, td = s["neigung"].num(p), s["niveau"].num(p), s["aussen_gedaempft"].num(p)
            if (vl is not None and rs is not None and rs >= 15 and None not in (n, niv, td)
                    and vl > (c5 if c5 is not None else 20) + 1):
                rests.append(vl - viessmann_vl(td, rs, n, niv))
        phases = [str(s["phase"].at(p) or "") for p in samples]
        known = [x for x in phases if x and x not in ("None", "unknown", "unavailable")]
        stat = [str(s["regelstatus"].at(p) or "").lower() for p in samples]
        g0, g1 = s["gas"].num(t), s["gas"].num(t + 3600)
        gas = g1 - g0 if g0 is not None and g1 is not None and 0 <= g1 - g0 < 5 else None
        ti0, ti1 = s["raum"].num(t), s["raum"].num(t + 3600)
        rec = {
            "t": int(t),
            "ta": round(sum(ta) / len(ta), 2),
            "tad": round(sum(tad) / len(tad), 2) if tad else None,
            "ti0": ti0, "ti1": ti1,
            "vl": round(sum(vls) / len(vls), 2) if vls else None,
            "pump": round(sum(1 for x in pumps if x == "on") / len(pumps), 2) if pumps else None,
            "rs": round(sum(rss) / len(rss), 2) if rss else None,
            "target": round(sum(tgts) / len(tgts), 2) if tgts else None,
            "day": round(sum(1 for x in known if day_txt in x.lower()) / len(known), 2) if known else None,
            "boost": any(boost_txt in x for x in stat),
            "kamin": any(s["kamin"].at(p) == "on" for p in samples),
            "gas": round(gas, 3) if gas is not None else None,
            "neigung": s["neigung"].num(t + 1800), "niveau": s["niveau"].num(t + 1800),
            "rest": round(sum(rests) / len(rests), 3) if rests else None,
        }
        out.append(rec)
        t += 3600
    return out


def import_statistics(path: str, ent: dict) -> list[dict]:
    """Stundenarchiv aus einem recorder/statistics_during_period-Export (nur
    Außentemperatur, gedämpfte AT, Raum, Gas; keine Phase/Pumpe -> keine
    Bedarfspunkte, aber Energiesignatur und Kesseldämpfung)."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data = data.get("result", data)

    def col(eid, key):
        return {int(r["start"] // 1000 if r["start"] > 1e11 else r["start"]): r.get(key)
                for r in data.get(eid, []) if isinstance(r.get("start"), (int, float))}
    ta, tad = col(ent["aussen"], "mean"), col(ent["aussen_gedaempft"], "mean")
    ti, gas = col(ent["raum"], "mean"), col(ent["gas"], "sum")
    out = []
    for t in sorted(ta):
        if ta[t] is None:
            continue
        # Statistik-"sum" der Stunde t ist der Stand am Stundenende
        g, prev = gas.get(t), gas.get(t - 3600)
        d = g - prev if g is not None and prev is not None and 0 <= g - prev < 5 else None
        out.append({"t": t, "ta": round(ta[t], 2), "tad": None if tad.get(t) is None else round(tad[t], 2),
                    "ti0": ti.get(t), "ti1": ti.get(t + 3600), "vl": None, "pump": None, "rs": None,
                    "target": None, "day": None, "boost": False, "kamin": False,
                    "gas": None if d is None else round(d, 3), "neigung": None, "niveau": None,
                    "rest": None, "quelle": "statistik"})
    return out


def merge_hours(archive: list[dict], new: list[dict], keep_days: float, now: float) -> list[dict]:
    by_t = {h["t"]: h for h in archive}
    for h in new:
        old = by_t.get(h["t"])
        # Detaildaten ersetzen Statistikzeilen, nie umgekehrt
        if old is None or old.get("quelle") == "statistik" or h.get("quelle") != "statistik":
            by_t[h["t"]] = h
    cut = now - keep_days * 86400
    return [by_t[t] for t in sorted(by_t) if t >= cut]


# --------------------------------------------------------------------------- #
# Gesamtauswertung
# --------------------------------------------------------------------------- #
def analyse(hours: list[dict], cfg: dict, cur: dict) -> dict:
    """Lernt alles aus dem Archiv. cur: aktuelle Werte (neigung, niveau, target ...)."""
    res: dict = {"stunden": len(hours)}
    fw = fit_damping(hours) or {"tau": 14.0, "bias": 0.0, "rmse": None, "n": 0}
    res["daempfung"] = fw
    sig = energy_signature(daily_gas(hours))
    res["signatur"] = sig
    target = cur.get("target") or 21.0
    exponent = float(cfg["heizkoerper_exponent"])
    prior = sig["heizgrenze"] if sig else None
    recent = [h["rest"] for h in hours[-24 * 7:] if h.get("rest") is not None]
    rest = sorted(recent)[len(recent) // 2] if recent else 0.0
    res["kurve_rest"] = rest

    def evaluate(tau: float):
        ta_h = lowpass_series(hours, "ta", tau)
        cool = cooling_fit(hours, ta_h)
        model, pts = None, []
        for _ in range(3):  # G hängt vom Modell ab -> kurz iterieren
            pts = demand_points(hours, ta_h, cfg, model, cool)
            m2 = fit_demand(pts, target, exponent, prior)
            if not m2:
                break
            model = m2
        return ta_h, cool, model, pts

    base = evaluate(fw["tau"])
    best_tau, best = fw["tau"], base
    for tau in (0.0, 3.0, 6.0, 12.0, 24.0, 36.0, 48.0):
        if abs(tau - fw["tau"]) < 0.5:
            continue
        cand = evaluate(tau)
        # nur bei klar besserem Fit (sonst bleibt die Kesseldämpfung als Hauswirkung)
        if cand[2] and best[2] and cand[2]["punkte"] == best[2]["punkte"] \
                and cand[2]["rmse"] < 0.85 * best[2]["rmse"] and best[2]["rmse"] - cand[2]["rmse"] >= 0.2:
            best_tau, best = tau, cand
    ta_h, cool, model, pts = best
    res.update(hauszeitkonstante=best_tau, auskuehlung=cool, modell=model, punkte=pts,
               ta_haus=ta_h[-1] if ta_h else None)
    res["konfidenz"] = konfidenz(pts, model)
    if model:
        res["optimum"] = fit_viessmann(model, target, cfg, rest)
    return res


# --------------------------------------------------------------------------- #
# Home Assistant / MQTT
# --------------------------------------------------------------------------- #
def read_token() -> str:
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    path = os.path.join(cred, "ha-token") if cred else TOKEN_FILE
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


class HA:
    def __init__(self, url: str, token: str):
        self.url, self.token = url.rstrip("/"), token

    def _req(self, path: str, data=None, timeout=120):
        req = urllib.request.Request(self.url + path, method="POST" if data is not None else "GET",
                                     data=None if data is None else json.dumps(data).encode(),
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)

    def state(self, eid: str):
        try:
            return self._req("/api/states/" + eid, timeout=30)
        except Exception:
            return None

    def history(self, entities: list[str], start: float, end: float) -> dict[str, list[dict]]:
        iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")
        q = {"filter_entity_id": ",".join(entities), "end_time": iso(end),
             "minimal_response": "", "no_attributes": "", "significant_changes_only": "0"}
        data = self._req(f"/api/history/period/{urllib.parse.quote(iso(start))}?" + urllib.parse.urlencode(q),
                         timeout=300)
        out: dict[str, list[dict]] = {}
        for rows in data:
            if rows:
                eid = rows[0].get("entity_id")
                out[eid] = rows
        return out

    def forecast(self, entity: str) -> list[dict]:
        data = self._req("/api/services/weather/get_forecasts?return_response",
                         {"entity_id": entity, "type": "hourly"}, timeout=60)
        resp = (data.get("service_response") or {}).get(entity) or {}
        out = []
        for f in resp.get("forecast") or []:
            temp = _num(f.get("temperature"))
            if temp is None or not f.get("datetime"):
                continue
            out.append({"t": _ts(f["datetime"]), "temp": temp, "wolken": _num(f.get("cloud_coverage"))})
        return out


DEVICE = {"identifiers": ["optolink_heizkurve"], "name": "Heizkurven-Assistent",
          "manufacturer": "optolink-splitter", "model": "Heizkurven-Assistent", "sw_version": VERSION}
SENSORS = [
    # key, name, extra
    ("status", "Status", {"icon": "mdi:chart-bell-curve-cumulative"}),
    ("begruendung", "Begründung", {"icon": "mdi:text-box-outline"}),
    ("konfidenz", "Konfidenz", {"icon": "mdi:check-decagram-outline"}),
    ("neigung_aktuell", "Neigung aktuell", {"icon": "mdi:slope-uphill"}),
    ("niveau_aktuell", "Niveau aktuell", {"unit_of_measurement": "K", "icon": "mdi:arrow-up-down"}),
    ("neigung_empfohlen", "Neigung empfohlen", {"icon": "mdi:slope-uphill"}),
    ("niveau_empfohlen", "Niveau empfohlen", {"unit_of_measurement": "K", "icon": "mdi:arrow-up-down"}),
    ("niveau_tag", "Niveau nächste Tagphase", {"unit_of_measurement": "K", "icon": "mdi:weather-partly-cloudy"}),
    ("niveau_tag_delta", "Niveau-Abweichung nächste Tagphase", {"unit_of_measurement": "K", "icon": "mdi:delta",
                                                                  "state_class": "measurement"}),
    ("vl_kurve_jetzt", "Vorlaufsoll Kurve jetzt", {"unit_of_measurement": "°C", "device_class": "temperature",
                                                    "state_class": "measurement"}),
    ("vl_bedarf_jetzt", "Vorlauf Bedarf jetzt", {"unit_of_measurement": "°C", "device_class": "temperature",
                                                  "state_class": "measurement"}),
    ("abweichung_jetzt", "Kurve minus Bedarf", {"unit_of_measurement": "K", "state_class": "measurement",
                                                "icon": "mdi:plus-minus-variant"}),
    ("vl_prognose_6h", "Vorlaufsoll in 6 h", {"unit_of_measurement": "°C", "device_class": "temperature"}),
    ("vl_prognose_12h", "Vorlaufsoll in 12 h", {"unit_of_measurement": "°C", "device_class": "temperature"}),
    ("vl_prognose_24h", "Vorlaufsoll in 24 h", {"unit_of_measurement": "°C", "device_class": "temperature"}),
    ("bedarf_prognose_24h", "Vorlauf Bedarf in 24 h", {"unit_of_measurement": "°C", "device_class": "temperature"}),
    ("ta_min_24h", "Außen Prognose Min 24 h", {"unit_of_measurement": "°C", "device_class": "temperature"}),
    ("ta_max_24h", "Außen Prognose Max 24 h", {"unit_of_measurement": "°C", "device_class": "temperature"}),
    ("ta_haus", "Außentemperatur Hauswirkung", {"unit_of_measurement": "°C", "device_class": "temperature",
                                                "state_class": "measurement"}),
    ("heizgrenze", "Heizgrenze", {"unit_of_measurement": "°C", "device_class": "temperature",
                                  "icon": "mdi:thermometer-off"}),
    ("hauszeitkonstante", "Hauszeitkonstante", {"unit_of_measurement": "h", "icon": "mdi:home-clock-outline"}),
    ("kessel_daempfung", "Kessel-Dämpfung Außentemperatur", {"unit_of_measurement": "h", "icon": "mdi:timer-sand"}),
    ("auskuehlung", "Auskühlrate je K", {"unit_of_measurement": "%/h", "icon": "mdi:home-thermometer-outline"}),
    ("gas_prognose_24h", "Gasprognose 24 h", {"unit_of_measurement": "m³", "device_class": "gas",
                                             "icon": "mdi:fire"}),
    ("prognosefehler", "Prognosefehler 0-6 h", {"unit_of_measurement": "K", "icon": "mdi:weather-cloudy-alert"}),
    ("punkte", "Bedarfspunkte", {"icon": "mdi:counter"}),
    ("ta_spanne", "Außentemperatur-Spanne der Daten", {"unit_of_measurement": "K", "icon": "mdi:arrow-expand-horizontal"}),
    ("rmse", "Modellfehler", {"unit_of_measurement": "K", "icon": "mdi:sigma"}),
    ("schreibzugriffe", "Schreibzugriffe D3/D4", {"icon": "mdi:chip", "state_class": "total_increasing"}),
    ("takt_risiko_jetzt", "Taktrisiko jetzt (Kurzbrände)", {"unit_of_measurement": "%", "icon": "mdi:sine-wave"}),
    ("takt_risiko_empfehlung", "Taktrisiko mit Empfehlung", {"unit_of_measurement": "%", "icon": "mdi:sine-wave"}),
    ("takt_risiko_tag", "Taktrisiko nächste Tagphase", {"unit_of_measurement": "%", "icon": "mdi:sine-wave"}),
    ("takt_starts_jetzt", "Brennerstarts jetzt", {"unit_of_measurement": "1/h", "icon": "mdi:fire-circle"}),
    ("takt_starts_empfehlung", "Brennerstarts mit Empfehlung", {"unit_of_measurement": "1/h", "icon": "mdi:fire-circle"}),
    ("letzte_aktion", "Letzte Aktion", {"icon": "mdi:history"}),
    ("automatik_info", "Automatik", {"icon": "mdi:robot-outline"}),
]


def write_allowed(cfg: dict) -> bool:
    return (cfg.get("auto") or {}).get("schreiben_erlaubt") is True


def discovery_messages(base: str) -> list[tuple[str, dict]]:
    avail = f"{base}/heizkurve/availability"
    # Schalter/Taster nur verfügbar, wenn Schreiben per Config erlaubt ist
    write_avail = {"availability": [{"topic": avail}, {"topic": f"{base}/heizkurve/schreiben"}],
                   "availability_mode": "all"}
    out = []
    for key, name, extra in SENSORS:
        cfg = {"name": name, "unique_id": f"optolink_heizkurve_{key}",
               "default_entity_id": f"sensor.heizkurve_{key}",
               "state_topic": f"{base}/heizkurve/state",
               "value_template": "{{ value_json.%s if value_json.%s is defined and value_json.%s is not none else None }}"
                                 % (key, key, key),
               "availability_topic": avail, "device": DEVICE}
        cfg.update(extra)
        out.append((f"homeassistant/sensor/optolink_heizkurve/{key}/config", cfg))
    for key, name, icon in (("kurve", "Kennlinien-Vergleich", "mdi:chart-line"),
                            ("prognose", "Prognose 48 h", "mdi:chart-timeline-variant")):
        out.append((f"homeassistant/sensor/optolink_heizkurve/{key}/config", {
            "name": name, "unique_id": f"optolink_heizkurve_{key}", "default_entity_id": f"sensor.heizkurve_{key}",
            "state_topic": f"{base}/heizkurve/{key}", "value_template": "{{ value_json.stand }}",
            "json_attributes_topic": f"{base}/heizkurve/{key}", "icon": icon,
            "availability_topic": avail, "device": DEVICE}))
    out.append(("homeassistant/switch/optolink_heizkurve/automatik/config", {
        "name": "Automatik (schreibt Niveau/Neigung)", "unique_id": "optolink_heizkurve_automatik",
        "default_entity_id": "switch.heizkurve_automatik",
        "state_topic": f"{base}/heizkurve/automatik", "command_topic": f"{base}/heizkurve/automatik/set",
        "payload_on": "ON", "payload_off": "OFF", "icon": "mdi:robot", "entity_category": "config",
        **write_avail, "device": DEVICE}))
    out.append(("homeassistant/button/optolink_heizkurve/wiederherstellen/config", {
        "name": "Ausgangswerte wiederherstellen", "unique_id": "optolink_heizkurve_wiederherstellen",
        "default_entity_id": "button.heizkurve_wiederherstellen",
        "command_topic": f"{base}/heizkurve/wiederherstellen/set", "payload_press": "PRESS",
        "icon": "mdi:backup-restore", "entity_category": "config",
        **write_avail, "device": DEVICE}))
    return out


def load_config(path: str = CONFIG_FILE) -> dict:
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    cfg = {**DEFAULTS, **raw}
    cfg["auto"] = {**DEFAULTS["auto"], **(raw.get("auto") or {})}
    cfg["entities"] = {**DEFAULT_ENTITIES, **(raw.get("entities") or {})}
    if not cfg.get("weather"):
        raise ValueError("'weather' (z. B. weather.home) fehlt in der Konfiguration")
    for key in ("niveau_min", "niveau_max"):
        if not -13 <= int(cfg["auto"][key]) <= 40:
            raise ValueError(f"auto.{key} außerhalb -13..40")
    for key in ("neigung_min", "neigung_max"):
        if not 0.2 <= float(cfg["auto"][key]) <= 3.5:
            raise ValueError(f"auto.{key} außerhalb 0.2..3.5")
    if not isinstance(cfg["auto"]["schreiben_erlaubt"], bool):
        raise ValueError("auto.schreiben_erlaubt muss true/false sein")
    if not 0.0 < float(cfg["auto"]["max_takt_risiko"]) <= 1.0:
        raise ValueError("auto.max_takt_risiko außerhalb 0..1")
    if cfg["auto"]["min_konfidenz"] not in KONFIDENZ:
        raise ValueError("auto.min_konfidenz muss gering/mittel/gut sein")
    return cfg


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
                         client_id=f"optolink-heizkurve-{os.getpid()}")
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


def _r(v, nd=1):
    return None if v is None else round(v, nd)


class Service:
    def __init__(self, cfg: dict, mqtt_enabled: bool = True):
        self.cfg = cfg
        self.ent = cfg["entities"]
        self.state_file = os.path.join(STATE_DIR, "state.json")
        self.archive_file = os.path.join(STATE_DIR, "archiv.json")
        self.state = self._load(self.state_file, {})
        self.archive = self._load(self.archive_file, [])
        self.takt_tab, self.takt_soll = [], None
        self.wake = threading.Event()
        self.base = "openv"
        self.client = None
        host = "homeassistant"
        if mqtt_enabled:
            self.settings = _load_settings()
            self.base = str(getattr(self.settings, "mqtt_topic", "openv")).rstrip("/")
            self.client, host, port = _make_client(self.settings)
            self.client.will_set(f"{self.base}/heizkurve/availability", "offline", qos=1, retain=True)
            self.client.on_connect = self._on_connect
            self.client.on_message = self._on_message
            self.client.connect_async(host, port, keepalive=60)
            self.client.loop_start()
        self.ha = HA(cfg.get("ha_url") or f"http://{host}:8123", read_token())
        self.pending_action: str | None = None

    # ---------------------------------------------------------------- state
    @staticmethod
    def _load(path, default):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return default

    def _save(self, path, data):
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        os.replace(tmp, path)

    def publish(self, topic: str, payload, retain: bool = True):
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False)
        if self.client:
            self.client.publish(f"{self.base}/heizkurve/{topic}", payload, qos=1, retain=retain)
        else:
            print(f"{self.base}/heizkurve/{topic}", payload[:2000])

    # ---------------------------------------------------------------- mqtt
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        for topic, payload in discovery_messages(self.base):
            client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
        client.publish(f"{self.base}/heizkurve/availability", "online", qos=1, retain=True)
        client.subscribe(f"{self.base}/heizkurve/automatik/set", qos=1)
        client.subscribe(f"{self.base}/heizkurve/wiederherstellen/set", qos=1)
        if not write_allowed(self.cfg):
            self.state["automatik"] = False
        self.publish("schreiben", "online" if write_allowed(self.cfg) else "offline")
        self.publish("automatik", "ON" if self.state.get("automatik") else "OFF")
        print(f"MQTT verbunden ({reason_code}), Discovery veröffentlicht", flush=True)
        self.wake.set()

    def _on_message(self, client, userdata, msg):
        payload = msg.payload.decode(errors="replace").strip().upper()
        if not write_allowed(self.cfg) and msg.topic.endswith(("/automatik/set", "/wiederherstellen/set")):
            self.state["automatik"] = False
            self.publish("automatik", "OFF")
            print(f"{msg.topic} ignoriert: Schreiben per Config gesperrt", flush=True)
            return
        if msg.topic.endswith("/automatik/set"):
            on = payload == "ON"
            self.state["automatik"] = on
            if on and not self.state.get("ausgangswerte"):
                self.pending_action = "ausgangswerte"
            self._save(self.state_file, self.state)
            self.publish("automatik", "ON" if on else "OFF")
            print(f"Automatik -> {'EIN' if on else 'AUS'}", flush=True)
            self.wake.set()
        elif msg.topic.endswith("/wiederherstellen/set"):
            self.pending_action = "wiederherstellen"
            self.wake.set()

    # ---------------------------------------------------------------- data
    def current(self) -> dict:
        def num(key):
            s = self.ha.state(self.ent[key])
            return _num(s["state"]) if s else None

        def txt(key):
            s = self.ha.state(self.ent[key])
            return s["state"] if s else None
        target = num("raumziel")
        if target is None or not 10 <= target <= 30:
            target = num("raumziel_ersatz")
        return {"ta": num("aussen"), "tad": num("aussen_gedaempft"), "neigung": num("neigung"),
                "niveau": num("niveau"), "c5": num("vorlauf_min"), "c6": num("vorlauf_max"),
                "target": target, "betriebsart": txt("betriebsart"), "kamin": txt("kamin"),
                "raum": num("raum")}

    def update_archive(self, now: float):
        last = self.archive[-1]["t"] + 3600 if self.archive and self.archive[-1].get("quelle") != "statistik" else None
        start = max(last or 0, now - float(self.cfg["seed_days"]) * 86400)
        start -= start % 3600
        if now - start < 3600 + 120:
            return 0
        entities = sorted(set(self.ent.values()))
        new = []
        chunk = 86400
        t = start
        while t < now - 3600:
            end = min(now, t + chunk)
            hist = self.ha.history(entities, t - 900, end)
            series = {eid: series_from_rows(rows) for eid, rows in hist.items()}
            new += build_hours(series, self.ent, t, end, self.cfg)
            t = end - end % 3600
            if end >= now:
                break
        self.archive = merge_hours(self.archive, new, float(self.cfg["archive_days"]), now)
        self._save(self.archive_file, self.archive)
        return len(new)

    # ---------------------------------------------------------------- run
    def run_once(self, now: float | None = None) -> dict:
        now = now or time.time()
        added = self.update_archive(now)
        cur = self.current()
        self.cfg["_c5"], self.cfg["_c6"] = cur["c5"], cur["c6"]
        res = analyse(self.archive, self.cfg, cur)
        self.read_takt()
        try:
            fc_raw = self.ha.forecast(self.cfg["weather"])
        except Exception as exc:  # Wetterdienst kurz weg: ohne Prognose weiter
            print(f"Prognose nicht verfügbar: {exc}", flush=True)
            fc_raw = []
        update_forecast_bias(self.state, self.archive, now)
        remember_forecast(self.state, fc_raw, now)
        fc = corrected_forecast(fc_raw, self.state, now)
        target = cur["target"] or 21.0
        n, niv = cur["neigung"], cur["niveau"]
        rows, rec = [], None
        if fc and n is not None and niv is not None and cur["tad"] is not None:
            rows = plan(fc, ta_h0=res.get("ta_haus") if res.get("ta_haus") is not None else (cur["ta"] or fc[0]["temp"]),
                        tad0=cur["tad"], tau_house=res["hauszeitkonstante"], tau_fw=res["daempfung"]["tau"],
                        fw_bias=res["daempfung"]["bias"], target=target, neigung=n, niveau=niv,
                        rest=res["kurve_rest"], model=res.get("modell"), cfg=self.cfg,
                        tag=day_hours(self.archive), now=now)
            rec = niveau_empfehlung(rows, niv, self.cfg) if res.get("modell") else None
        state = self.compose(res, cur, rows, rec, now)
        self.automatik(state, res, cur, rec, now)
        state["letzte_aktion"] = self.state.get("letzte_aktion", "–")
        state["schreibzugriffe"] = int(self.state.get("schreibzugriffe", 0))
        self.publish("state", state)
        opt = res.get("optimum") or {}
        if n is not None and niv is not None:
            self.publish("kurve", {"stand": time.strftime("%Y-%m-%d %H:%M"), "ziel": target,
                                   "aktuell": {"neigung": n, "niveau": niv},
                                   "empfohlen": {"neigung": opt.get("neigung"), "niveau": opt.get("niveau")},
                                   "punkte": [{"ta": round(p["ta_h"], 1), "vl": round(p["vl_bedarf"], 1),
                                               "h": p["stunden"]} for p in res.get("punkte", [])[-40:]],
                                   "tabelle": curve_table(target, n, niv, opt.get("neigung"), opt.get("niveau"),
                                                          res.get("modell"), self.cfg, res["kurve_rest"])})
        self.publish("prognose", {"stand": time.strftime("%Y-%m-%d %H:%M"), "stunden": rows[:48]})
        self._save(self.state_file, self.state)
        print(f"Auswertung: {added} neue Stunden, {state['status']} / {state['begruendung']}", flush=True)
        return state

    def read_takt(self):
        """Taktrisiko-Tabelle des Pumpenwächters; fehlt sie, bleibt alles ohne Takt-Nebenbedingung."""
        self.takt_tab, self.takt_soll = [], None
        eid = self.cfg.get("takt_entity")
        if not eid:
            return
        try:
            st = self.ha.state(eid)
        except Exception as exc:
            print(f"Takt-Sensor nicht lesbar: {exc}", flush=True)
            return
        attrs = (st or {}).get("attributes") or {}
        self.takt_tab, self.takt_soll = takt_tabelle(attrs), takt_soll_jetzt(attrs)

    def takt_fn(self, delta_vl: float) -> dict | None:
        if not self.takt_tab or self.takt_soll is None:
            return None
        lo, hi = self.cfg.get("_c5"), self.cfg.get("_c6")
        return takt_risiko(self.takt_tab, clamp(self.takt_soll + delta_vl, lo, hi))

    def compose(self, res: dict, cur: dict, rows: list[dict], rec: dict | None, now: float) -> dict:
        model, opt, konf = res.get("modell"), res.get("optimum"), res["konfidenz"]
        n, niv = cur["neigung"], cur["niveau"]
        pts = res.get("punkte") or []
        span = (max(p["ta_h"] for p in pts) - min(p["ta_h"] for p in pts)) if pts else None
        s = {"neigung_aktuell": n, "niveau_aktuell": niv, "konfidenz": konf,
             "heizgrenze": _r(model["heizgrenze"]) if model else _r((res.get("signatur") or {}).get("heizgrenze")),
             "hauszeitkonstante": _r(res["hauszeitkonstante"], 0),
             "kessel_daempfung": _r(res["daempfung"]["tau"], 0),
             "auskuehlung": _r(res["auskuehlung"]["b"] * 100, 2) if res.get("auskuehlung") else None,
             "ta_haus": _r(res.get("ta_haus")), "punkte": len(pts), "ta_spanne": _r(span),
             "rmse": _r(model["rmse"], 2) if model else None,
             "kurve_rest": _r(res["kurve_rest"], 2), "version": VERSION}
        if opt:
            s.update(neigung_empfohlen=opt["neigung"], niveau_empfohlen=opt["niveau"])
        if rows:
            r0 = rows[0]
            s["vl_kurve_jetzt"] = r0["vl_kurve"]
            if "vl_bedarf" in r0:
                s["vl_bedarf_jetzt"] = r0["vl_bedarf"]
                s["abweichung_jetzt"] = _r(r0["vl_kurve"] - r0["vl_bedarf"])
            for hh in (6, 12, 24):
                if len(rows) > hh:
                    s[f"vl_prognose_{hh}h"] = rows[hh]["vl_kurve"]
            if len(rows) > 24 and "vl_bedarf" in rows[24]:
                s["bedarf_prognose_24h"] = rows[24]["vl_bedarf"]
            s["ta_min_24h"] = min(r["ta"] for r in rows[:24])
            s["ta_max_24h"] = max(r["ta"] for r in rows[:24])
            s["gas_prognose_24h"] = _r(gas_prognose(rows, res.get("signatur")), 2)
        b = (self.state.get("fc_bias") or {}).get("0-6")
        s["prognosefehler"] = _r(b["bias"], 2) if b else None
        if rec:
            s["niveau_tag"] = rec["niveau"]
            s["niveau_tag_delta"] = _r(rec["delta"])
        # Taktrisiko: jetzt, mit Empfehlung, mit Niveau der nächsten Tagphase
        t_now = self.takt_fn(0.0)
        t_opt = t_tag = None
        if t_now:
            s["takt_risiko_jetzt"] = _r(t_now["p_kurz"] * 100, 0)
            s["takt_starts_jetzt"] = _r(t_now["starts_h"], 1)
            if opt and n is not None and niv is not None and cur.get("tad") is not None:
                rs = cur.get("target") or 21.0
                d_opt = (viessmann_vl(cur["tad"], rs, opt["neigung"], opt["niveau"])
                         - viessmann_vl(cur["tad"], rs, n, niv))
                t_opt = self.takt_fn(d_opt)
            if rec and niv is not None:
                t_tag = self.takt_fn(rec["niveau"] - niv)
            if t_opt:
                s["takt_risiko_empfehlung"] = _r(t_opt["p_kurz"] * 100, 0)
                s["takt_starts_empfehlung"] = _r(t_opt["starts_h"], 1)
            if t_tag:
                s["takt_risiko_tag"] = _r(t_tag["p_kurz"] * 100, 0)
        # Status / Begründung (kurz, HA-Zustände max. 255 Zeichen)
        if konf == "keine":
            s["status"] = "Daten sammeln"
            s["begruendung"] = (f"{len(pts)} Bedarfsblöcke (Tagphase, Pumpe an, >= {self.cfg['block_min_hours']} h); "
                                "Raumregelung-Historie nötig")
        elif opt and n is not None and niv is not None:
            dn, dv = opt["neigung"] - n, opt["niveau"] - niv
            if abs(dn) < 0.05 and abs(dv) < 1:
                s["status"] = "Kennlinie passt"
            else:
                s["status"] = f"Vorschlag Neigung {opt['neigung']:.1f} / Niveau {opt['niveau']:+d}"
            txt = f"Bedarf aus {len(pts)} Blöcken, Ta-Spanne {span:.1f} K, Fehler {model['rmse']:.1f} K"
            if rec:
                txt += f"; nächste Tagphase {rec['delta']:+.1f} K -> Niveau {rec['niveau']:+d}"
            if t_opt and t_now:
                txt += f"; Taktrisiko {t_now['p_kurz'] * 100:.0f} -> {t_opt['p_kurz'] * 100:.0f} %"
            s["begruendung"] = txt[:250]
        else:
            s["status"] = "unvollständig"
            s["begruendung"] = "Neigung/Niveau in HA nicht lesbar"
        s["stand"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        return s

    # ---------------------------------------------------------------- automatik
    def write_coding(self, key: str, value: float) -> bool:
        """Schreibt D3/D4 über das /set-Topic des Splitters und liest über HA zurück."""
        topic = {"neigung": "heizkreis_m1_heizkennlinie_neigung_d3",
                 "niveau": "heizkreis_m1_heizkennlinie_niveau_d4"}[key]
        payload = f"{value:.1f}" if key == "neigung" else str(int(value))
        if not write_allowed(self.cfg):
            print(f"GESPERRT: {key} {payload} nicht geschrieben (auto.schreiben_erlaubt=false)", flush=True)
            return False
        if not self.client:
            print(f"TROCKEN: {self.base}/{topic}/set {payload}")
            return False
        self.client.publish(f"{self.base}/{topic}/set", payload, qos=1, retain=False)
        self.state["schreibzugriffe"] = int(self.state.get("schreibzugriffe", 0)) + 1
        for _ in range(24):
            time.sleep(5)
            s = self.ha.state(self.ent[key])
            v = _num(s["state"]) if s else None
            if v is not None and abs(v - value) < 0.05:
                return True
        return False

    def automatik(self, s: dict, res: dict, cur: dict, rec: dict | None, now: float):
        acfg = self.cfg["auto"]
        local = dt.datetime.fromtimestamp(now)
        stamp = local.strftime("%d.%m. %H:%M")
        if not write_allowed(self.cfg):
            self.pending_action = None
            self.state["automatik"] = False
            s["automatik_info"] = "gesperrt: nur lernen und vorschlagen"
            return
        if self.pending_action == "ausgangswerte":
            if cur["neigung"] is not None and cur["niveau"] is not None:
                self.state["ausgangswerte"] = {"neigung": cur["neigung"], "niveau": cur["niveau"], "seit": stamp}
            self.pending_action = None
        if self.pending_action == "wiederherstellen":
            self.pending_action = None
            aw = self.state.get("ausgangswerte")
            if aw:
                self.state["automatik"] = False
                self.publish("automatik", "OFF")
                ok = True
                if cur["neigung"] is not None and abs(cur["neigung"] - aw["neigung"]) >= 0.05:
                    ok &= self.write_coding("neigung", aw["neigung"])
                if cur["niveau"] is not None and int(cur["niveau"]) != int(aw["niveau"]):
                    ok &= self.write_coding("niveau", aw["niveau"])
                self.state["letzte_aktion"] = (f"{stamp} Ausgangswerte {aw['neigung']:.1f}/{int(aw['niveau']):+d} "
                                               + ("wiederhergestellt" if ok else "FEHLER Rücklesen"))
            else:
                self.state["letzte_aktion"] = f"{stamp} keine Ausgangswerte gespeichert"
        if not self.state.get("automatik"):
            s["automatik_info"] = "aus (nur Vorschlag)"
            return
        blockers = []
        if cur.get("kamin") == "on":
            blockers.append("Kamin")
        if cur.get("betriebsart") and "heiz" not in str(cur["betriebsart"]).lower():
            blockers.append(f"Betriebsart {cur['betriebsart']}")
        if cur["neigung"] is None or cur["niveau"] is None:
            blockers.append("D3/D4 unbekannt")
        d = decide_auto(now_local=local, state=self.state, acfg=acfg, konf=res["konfidenz"],
                        neigung=cur["neigung"], niveau=cur["niveau"], opt=res.get("optimum"),
                        niv_rec=rec, blockers=blockers, takt=self.takt_fn)
        if isinstance(d, tuple):
            key, value = d
            old = cur[key]
            ok = self.write_coding(key, value)
            fmt = (lambda v: f"{v:.1f}") if key == "neigung" else (lambda v: f"{int(v):+d}")
            if ok:
                self.state["letzte_aktion"] = f"{stamp} {key.capitalize()} {fmt(old)} -> {fmt(value)}"
            else:
                self.state["automatik"] = False
                self.publish("automatik", "OFF")
                self.state["letzte_aktion"] = (f"{stamp} {key.capitalize()} {fmt(old)} -> {fmt(value)}: "
                                               "Rücklesen fehlgeschlagen, Automatik AUS")
            self.state["auto_niveau_tag"] = local.strftime("%Y-%m-%d")
            if key == "neigung":
                self.state["auto_neigung_woche"] = local.strftime("%G-W%V")
            s["automatik_info"] = "ein: " + self.state["letzte_aktion"]
        else:
            if d in ("Niveau passt",):
                self.state["auto_niveau_tag"] = local.strftime("%Y-%m-%d")
            s["automatik_info"] = f"ein: {d}"

    def run(self):
        interval = max(5, int(self.cfg["interval_minutes"])) * 60
        while True:
            ok = False
            try:
                ok = self.run_once().get("status") not in ("unvollständig", "Fehler")
            except Exception as exc:
                print(f"FEHLER: {exc!r}", flush=True)
                self.publish("state", {"status": "Fehler", "begruendung": str(exc)[:240],
                                       "stand": time.strftime("%Y-%m-%d %H:%M")})
            self.wake.clear()
            # HA kurz weg (Neustart): nach 2 min erneut statt erst nach dem vollen Intervall
            self.wake.wait(interval if ok else min(interval, RETRY_S))
            time.sleep(2)


# --------------------------------------------------------------------------- #
# Selbsttest mit synthetischem Haus
# --------------------------------------------------------------------------- #
def synthetic_hours(days: int = 21, *, heizgrenze: float = 17.0, k: float = 2.18, target: float = 21.0,
                    tau: float = 14.0, b: float = 0.017, t0: float = 1_796_000_400.0,
                    neigung: float = 0.8, niveau: float = 3.0) -> list[dict]:
    model = {"heizgrenze": heizgrenze, "k": k, "exponent": 1.3}
    out, tad, ti = [], None, target
    t0 = t0 - t0 % 3600
    for i in range(days * 24):
        t = t0 + i * 3600
        hr = dt.datetime.fromtimestamp(t).hour
        mean = 19.0 - 23.0 * i / (days * 24)
        ta = mean + 3.0 * math.sin((hr - 9) / 24 * 2 * math.pi)
        tad = lowpass(tad, ta, 1.0, tau)
        day = 6 <= hr < 20
        rec = {"t": int(t), "ta": round(ta, 2), "tad": round(tad, 2), "rs": target, "target": target,
               "day": 1.0 if day else 0.0, "boost": hr == 6, "kamin": False,
               "neigung": neigung, "niveau": niveau, "rest": -0.2,
               "gas": round((0.9 + 0.29 * max(0.0, heizgrenze - mean)) / 24, 4)}
        if day:
            dev = 0.3 * math.sin(i / 5.0)
            ti0 = target + dev
            ti1 = target + 0.3 * math.sin((i + 1) / 5.0)
            g = demand_gain(tad, target, model)
            vl = demand_vl(tad, target, model) + g * ((ti0 + ti1) / 2 - target) \
                + (ti1 - ti0) / 0.016
            rec.update(ti0=round(ti0, 2), ti1=round(ti1, 2), vl=round(vl, 2), pump=1.0)
            ti = ti1
        else:
            ti1 = ti - b * (ti - tad) + 0.01
            rec.update(ti0=round(ti, 2), ti1=round(ti1, 2), vl=None, pump=0.0)
            ti = ti1
        out.append(rec)
    return out


def self_test() -> int:
    # Formel: am Gerät 2026-12-10 abgelesen: AT ged. 6.5, RT 22, 0.8/+3 -> 39.3 (Rest ~ -0.2)
    assert abs(viessmann_vl(6.5, 22, 0.8, 3) - 39.49) < 0.05, viessmann_vl(6.5, 22, 0.8, 3)
    assert abs(viessmann_vl(21, 21, 1.4, 0) - 21) < 1e-9
    cfg = {**DEFAULTS, "_c5": 30.0, "_c6": 50.0}
    hours = synthetic_hours()
    fw = fit_damping(hours)
    assert fw and abs(fw["tau"] - 14) <= 2, fw
    sig = energy_signature(daily_gas(hours))
    assert sig and abs(sig["heizgrenze"] - 17) <= 1.0 and abs(sig["k"] - 0.29) < 0.05, sig
    res = analyse(hours, cfg, {"target": 21.0})
    m = res["modell"]
    assert m and abs(m["heizgrenze"] - 17) <= 1.0, m
    assert abs(demand_vl(0, 21, m) - demand_vl(0, 21, {"heizgrenze": 17, "k": 2.18, "exponent": 1.3})) < 1.0, m
    assert res["konfidenz"] in ("mittel", "gut"), res["konfidenz"]
    opt = res["optimum"]
    assert 0.5 <= opt["neigung"] <= 1.4 and opt["rmse"] < 1.5, opt
    assert res["auskuehlung"] and abs(res["auskuehlung"]["b"] - 0.017) < 0.006, res["auskuehlung"]
    # Prognose: Kälteeinbruch -> Niveau rauf
    now = hours[-1]["t"] + 3600
    fc = [{"t": now + h * 3600, "temp": -8.0} for h in range(48)]
    rows = plan(fc, ta_h0=res["ta_haus"], tad0=hours[-1]["tad"], tau_house=14, tau_fw=14, fw_bias=0,
                target=21, neigung=opt["neigung"], niveau=opt["niveau"], rest=-0.2, model=m, cfg=cfg,
                tag=set(range(6, 20)), now=now)
    assert len(rows) == 48 and rows[-1]["ta_kessel"] < rows[0]["ta_kessel"]
    rec = niveau_empfehlung(rows, opt["niveau"], cfg)
    assert rec is not None
    # Automatik-Entscheidungen
    acfg = DEFAULTS["auto"]
    at5 = dt.datetime(2026, 12, 10, 5, 0)
    assert decide_auto(now_local=at5, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=3,
                       opt={"neigung": 0.8, "niveau": 3}, niv_rec={"niveau": 6}, blockers=[]) == ("niveau", 4.0)
    assert decide_auto(now_local=at5, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=9,
                       opt=None, niv_rec={"niveau": 15}, blockers=[]) == ("niveau", 10.0)  # Grenze 10
    assert decide_auto(now_local=at5, state={"auto_niveau_tag": "2026-12-10"}, acfg=acfg, konf="gut",
                       neigung=0.8, niveau=3, opt=None, niv_rec={"niveau": 6}, blockers=[]) == "heute bereits geprüft"
    assert str(decide_auto(now_local=at5, state={}, acfg=acfg, konf="gering", neigung=0.8, niveau=3,
                           opt=None, niv_rec={"niveau": 6}, blockers=[])).startswith("Konfidenz")
    assert str(decide_auto(now_local=at5, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=3,
                           opt=None, niv_rec={"niveau": 6}, blockers=["Kamin"])).startswith("gesperrt")
    assert decide_auto(now_local=dt.datetime(2026, 12, 10, 3, 0), state={}, acfg=acfg, konf="gut",
                       neigung=0.8, niveau=3, opt=None, niv_rec={"niveau": 6}, blockers=[]) == "wartet auf Uhrzeit"
    sun = dt.datetime(2026, 12, 13, 5, 0)  # Sonntag (weekday 6)
    assert decide_auto(now_local=sun, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=3,
                       opt={"neigung": 1.1, "niveau": 0}, niv_rec={"niveau": 3}, blockers=[]) == ("neigung", 0.9)
    assert decide_auto(now_local=sun, state={}, acfg=acfg, konf="mittel", neigung=0.8, niveau=3,
                       opt={"neigung": 1.1, "niveau": 0}, niv_rec={"niveau": 3}, blockers=[]) == "Niveau passt"
    # Prognosefehler lernen
    st: dict = {}
    hrs = [{"t": 1_800_000_000 + i * 3600, "ta": 5.0} for i in range(30)]
    for i in range(20):
        remember_forecast(st, [{"t": hrs[i]["t"] + 6 * 3600, "temp": 6.0}], hrs[i]["t"])
    update_forecast_bias(st, hrs, hrs[-1]["t"])
    assert abs(st["fc_bias"]["6-12"]["bias"] - 1.0) < 1e-6 and st["fc_bias"]["6-12"]["n"] == 20, st["fc_bias"]
    cf = corrected_forecast([{"t": hrs[-1]["t"] + 7 * 3600, "temp": 3.0}], st, hrs[-1]["t"])
    assert abs(cf[0]["temp_korr"] - 2.0) < 1e-6
    msgs = discovery_messages("openv")
    assert any(t.endswith("/automatik/config") for t, _ in msgs)
    assert any(t.endswith("/kurve/config") for t, _ in msgs)
    print("optolink-heizkurve self-test OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--self-test", action="store_true", help="Selbsttest und Ende")
    parser.add_argument("--once", action="store_true", help="eine Auswertung ohne MQTT ausgeben (schreibt nie)")
    parser.add_argument("--import-statistics", metavar="DATEI",
                        help="recorder/statistics_during_period-Export ins Archiv übernehmen")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not os.path.exists(CONFIG_FILE):
        print(f"{CONFIG_FILE} fehlt; nichts zu tun", flush=True)
        return 0
    cfg = load_config()
    if args.import_statistics:
        svc = Service.__new__(Service)
        svc.archive_file = os.path.join(STATE_DIR, "archiv.json")
        svc.archive = Service._load(svc.archive_file, [])
        rows = import_statistics(args.import_statistics, cfg["entities"])
        svc.archive = merge_hours(svc.archive, rows, float(cfg["archive_days"]), time.time())
        Service._save(svc, svc.archive_file, svc.archive)
        print(f"{len(rows)} Statistikstunden übernommen, Archiv {len(svc.archive)} Stunden")
        return 0
    if args.once:
        svc = Service(cfg, mqtt_enabled=False)
        svc.state["automatik"] = False      # --once schreibt nie
        out = svc.run_once()
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    service = Service(cfg)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    service.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
