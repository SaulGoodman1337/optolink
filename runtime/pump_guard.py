"""Fail-safe pump guard for the WB2A / VDensHO1 20C2 (permanent P300 only).

Principle (inverted RAM override, proven live 2026-11-24, Phase 0):
  * E7 (0x27E7, heating-pump minimum speed) is persistently coded to 100 %.
  * The firmware keeps a working copy at physical RAM 0x20A5 and reloads the
    coded value roughly every 2.1-2.7 s.
  * While everything is healthy and no boost is wanted, the guard writes the
    normal minimum (e.g. 30 %) into 0x20A5 each time the firmware restored it.
  * For a boost the guard simply stops (and writes 100 once to be faster).
  * Any failure on our side (HA, MQTT, splitter, container, adapter) means no
    more writes, so the firmware returns to 100 % by itself within ~3 s.

The guard runs inside the splitter's main loop (single serial owner). Each
tick performs at most one Optolink telegram; the only exception is a RAM read
that finds the firmware's reload, which is followed by the repair write right
away. Strict allowlist: Physical_WRITE only 0x20A5 with values {low, 100}, or
(option "E6 mitsenken", 1.6.0) 0x20A4..0x20A5 as one 2-byte write with each byte
in {low, 100};
reads only the addresses below. The coded
E7 value is never written by this module.

Home Assistant interface (MQTT, below <mqtt_topic>/pump_guard):
  enabled/set  ON|OFF        -> enabled/state (retained, restores after restart)
  low/set      20..100       -> low/state
  nachlauf_aktiv/set ON|OFF  -> nachlauf_aktiv/state (default ON)
  nachlauf/set 0..30 minutes -> nachlauf/state (default 3)
  vorboost_aktiv/set ON|OFF  -> vorboost_aktiv/state (default OFF)
  vorboost/set 0..10 K       -> vorboost/state (default 1.0)

The boost follows the normal burner cycle only: DHW, valve not on heating,
start sequence, flame and the optional Nachlauf after the burner stopped.
(v1.2 also boosted during the anti-cycling lock; removed again in 1.3.0 on
the user's request.)

Pre-boost (Vorboost, Phase 3): the guard learns at every burner start how far
the boiler temperature (0x0810) was below the effective setpoint (0x555A) when
the firmware started the burner. It boosts already when the boiler is within
`vorboost` K of that learned threshold, so the pump moves heat out of the
boiler before the burner fires at full power for flame stabilisation.
  status       JSON (retained), zustand = state word, protocol = P300|VS1

Burner curve (Brenner-Kennlinie, optional, 1.4.0): during a heating burn the
pump does not have to run at 100 % all the time. After a start hold
(`kurve_start_s`, full start power) the guard sets the pump minimum from the
headroom to the learned switch-off temperature (boiler temperature at the
last heating burner stops): `kurve_min` % far below, rising linearly over
KURVE_SPAN_K to 100 % at `kurve_voll_k` K before switch-off. DHW, valve not
on heating, unknown/stale temperatures or no learned switch-off -> 100 %.
Less flow while firing means the boiler reaches switch-off sooner, so this is
meant for an A/B comparison and is off by default.
  kurve_aktiv/set ON|OFF, kurve_min/set 20..100 %, kurve_voll_k/set 0..15 K,
  kurve_start_s/set 0..300 s

Flue-gas spread (Abgas-Spreizung, optional, 1.5.0): the WB2A has no return
sensor. While firing, the flue-gas temperature (0x0816, same sensor as 0x0808)
follows the return side of the condensing heat exchanger, so
"boiler - flue gas" serves as a spread proxy (measured ~2 K at 100 % pump).
With `spreizung_aktiv` the burner curve becomes a slow step controller after
the start hold: spread below `spreizung_soll` - 0.5 K -> pump -5 %, above
+0.5 K -> +5 % (every SPREIZ_STEP_S, within kurve_min..100). The switch-off
protection (100 % within kurve_voll_k of the learned switch-off temperature)
stays active. Stale flue-gas value -> 100 %.
  spreizung_aktiv/set ON|OFF, spreizung_soll/set 1..20 K

Coding takeover protection (1.8.0): on 27.11.2026 the firmware twice took the lowered RAM
value over as coding (E7 50 at 08:55, E6+E7 55 at 20:32). Both times the guard had just
written a *changed* lowered value shortly before the next firmware reload. Since 1.8.0 a
changed value is only written right after a visible reload (RAM == 100); and if no reload
is seen for RELOAD_TIMEOUT_S the guard falls back to 100 %, shows GESPERRT "Reload
ausgeblieben" and resumes only when the RAM copies stay 100 for a full reload period (or
reports "E7/E6 codiert X" when the coding really drifted; it never writes codings itself).

E6 mitsenken (1.6.0, default OFF): E7 is only the lower bound; with burner off the
firmware picks ~60-68 % between E7 and E6 (measured 2026-11-27). With e6_aktiv the
guard also lowers the RAM copy of E6 (0x20A4, coded 100, reloaded together with E7)
to the same target, so the pump really runs at the target. Boost/failure: both
return to 100 exactly like E7.
  e6_aktiv/set ON|OFF

External boost (1.7.0): other services on the host can ask for 100 % for a
limited time, e.g. the room control's pump run-on before the night shutdown
switches the heating circuit to "Nur WW". The request expires by itself, so a
crashed requester never keeps the pump high for longer than its last request
(and 100 % is the fail-safe direction anyway). Not retained, no state topic.
  extern/set <seconds 0..1800>[;<Grund>]   (0 ends the request)

Coding self-heal (1.9.0, default ON): on 27.11.2026 the firmware twice took the
lowered RAM value over into the coded E7 (08:55 E7=50, 20:32 E6=E7=55) although
no coding was written. The guard blocks itself then (GESPERRT "E7/E6 codiert X
statt 100"), but the pump stays at X until somebody resets the coding. With
`heilung_aktiv` the guard restores the baseline itself: if that block persists
for HEAL_AFTER_S (a short false alarm clears itself, e.g. 10:39 E6) it asks the
splitter (MQTT listen topic, the same path as the HA number entities) to write
exactly `w;0x27E7;1;100` or `w;0x27E6;1;100`, at most HEAL_MAX_PER_HOUR times per
hour and HEAL_MIN_GAP_S apart. The guard's own coded-value check then releases
the block. Never writes anything else, never while the guard is off. The 1.8.0
reload watchdog ("Reload ausgeblieben") never triggers a coding write by itself;
only a drift it proves ("E7/E6 codiert X") does.
  heilung_aktiv/set ON|OFF, status JSON `heilungen`, `heilung_letzte`

Local persistence (2.1.0): until 2.0.0 the settings and the learnt model lived only as
retained MQTT messages. On 20.12.2026 the broker lost them; the guard restarted with its
defaults (switched off, pump at 100 % for 26 h) and the model of 658 cycles was gone.
Since 2.1.0 every accepted setting is also written to STATE_DIR/state.json and the
model to STATE_DIR/takt_modell.json (atomic replace). At start the files are loaded
first; a value known from the file wins over a retained state message and is published
again as retained state, so the broker heals itself. Settings the file does not know yet
are still restored from the broker (and then stored). Persistence is only active when
the directory exists and is writable; any file error is logged and never stops the guard.
"""
from __future__ import annotations

import json
import os
import threading
import time

try:  # 2.0.0: learning cycle detection; the guard works without it
    import takt_model
except Exception:  # pragma: no cover - missing/broken module only disables learning
    takt_model = None

VERSION = "2.1.0"

STATE_DIR_DEFAULT = "/var/lib/optolink-pump-guard"   # settings.pump_guard_state_dir overrides

RAM_E6_ADDR, RAM_E7_ADDR = 0x20A4, 0x20A5      # RAM copies of E6 (max) and E7 (min)
# 1.6.0: read only these 2 bytes (was a 32-byte block from 0x20A0): the telegram is
# ~3x shorter, so the 100 % restored by each firmware reload is replaced faster
RAM_E6_OFFSET, RAM_E7_OFFSET = 0, 1
HIGH = 100
LOW_MIN, LOW_MAX = 20, 100
NACHLAUF_MAX_MIN = 30
EXTERN_MAX_S = 1800            # longest external boost one request may ask for
HEAL_AFTER_S = 20.0            # coded value must stay wrong this long before it is rewritten
HEAL_MIN_GAP_S = 60.0          # between two heal writes (the guard re-verifies in between)
HEAL_MAX_PER_HOUR = 3
HEAL_WRITES = {"E7": "w;0x27E7;1;100", "E6": "w;0x27E6;1;100"}   # the only commands ever sent
VORBOOST_MAX_K = 10.0
VORBOOST_HYST_K = 0.5          # release the pre-boost only 0.5 K below its trigger
START_MARGIN_DEFAULT_K = 4.0   # coding plug "Einschaltdifferenz" 4 K until learned
START_MARGIN_ALPHA = 0.3       # EMA weight of each observed burner start
KURVE_SPAN_K = 5.0             # linear ramp width below the full-speed point
SPREIZ_STEP_S = 20.0           # flue gas reacts slowly: one 5-% step per 20 s at most
SPREIZ_DEADBAND_K = 0.5
KURVE_STEP = 5                 # pump value granularity (fewer distinct writes)
AUS_ALPHA = 0.3                # EMA weight of each observed switch-off temperature
START_LOOKBACK_S = (3.0, 20.0) # use temperatures 3..20 s before the start: the firmware
                               # drops the effective setpoint (e.g. 16.5) at the start

READ_GFA = (0x01, 0x55D3, 9)     # byte5: 0x20 flame, 0x40 lockout; bytes6/7 GG1 sequence
READ_WW = (0x01, 0x650A, 1)      # 1 = DHW charging active
READ_VALVE = (0x01, 0x0A10, 1)   # 1 = heating
READ_FAULT = (0x01, 0x5738, 1)   # 0 = no fault
READ_E7 = (0x01, 0x27E7, 1)      # heating-pump minimum; NOTE: reads the active RAM copy
                                 # (0x20A5), so it is only meaningful while not lowering
READ_E6 = (0x01, 0x27E6, 1)      # heating-pump maximum (1.6.0); like 0x27E7 it mirrors the
                                 # RAM copy (0x20A4), so it is only read while E6 is not lowered
READ_KESSEL = (0x01, 0x0810, 2)  # boiler temperature, int16 LE / 10
READ_SOLL = (0x01, 0x555A, 2)    # effective boiler setpoint, int16 LE / 10
READ_ABGAS = (0x01, 0x0816, 2)   # flue-gas temperature (== 0x0808), int16 LE / 10
READ_AUSSEN = (0x01, 0x0800, 2)  # outside temperature, int16 LE / 10 (2.0.0, learning context)
READ_RAM = (0x03, RAM_E6_ADDR, 2)
ALLOWED_READS = {READ_GFA, READ_WW, READ_VALVE, READ_FAULT, READ_E7, READ_E6, READ_KESSEL, READ_SOLL, READ_ABGAS,
                 READ_AUSSEN, READ_RAM}

STATE_PERIOD_S = 1.0       # every state key once per second (round robin)
SLOW_PERIOD_S = 10.0       # fault + coded E7, each once per period
TEMP_PERIOD_S = 2.0        # boiler temperature + setpoint, each once per period
TEMP_STALE_S = 10.0        # older -> no pre-boost (lowering itself is not blocked)
RAM_PERIOD_S = 0.1         # RAM supervision while lowering (in practice: every tick)
RAM_QUIET_S = 1.4          # firmware reload seen 1.7-2.7 s after a write: no reads before
RAM_OK_PERIOD_S = 0.25     # 1.6.0: only once the reload is overdue, leave room for state reads
RAM_OVERDUE_S = 3.0        # (27.11.2026 the firmware once delayed its reload to ~5.5 s and
                           # back-to-back RAM reads starved the state reads -> GESPERRT);
                           # inside the normal reload window poll every tick, so the 100 %
                           # restored by the firmware is replaced as fast as possible
STALE_S = 5.0              # state older than this -> no lowering
RELOAD_TIMEOUT_S = 5.0     # 1.8.0: no visible firmware reload for this long while lowering ->
                           # suspect that the firmware took over the lowered value as coding
RELOAD_PERIOD_MAX_S = 3.0  # firmware reload period 1.7-2.7 s (measured)
TAKT_BLOCK_S = 60.0        # 2.0.0: guard not in control for longer -> the cycle is not learnt
TICK_GAP_S = 1.0           # a longer gap between ticks (fan window, link loss) restarts the
                           # reload watchdog

ABGESENKT, BOOST, AUS, GESPERRT, FEHLER = "ABGESENKT", "BOOST", "AUS", "GESPERRT", "FEHLER"
KENNLINIE = "KENNLINIE"    # lowered to the burner curve value while firing
LOWERING = (ABGESENKT, KENNLINIE)


class GuardLogic:
    """Pure decision logic (no I/O), unit-testable."""

    def __init__(self):
        self.enabled = False
        self.low = 30
        self.nachlauf_aktiv = True
        self.heilung_aktiv = True
        self.extern_until = None       # monotonic deadline of an external boost request
        self.extern_reason = "Extern"
        self.nachlauf_s = 180.0
        self.flame = self.lockout = False
        self.sequence = False
        self.ww = None
        self.valve = None
        self.fault = None
        self.stall_t = None                # 1.8.0: reload watchdog fired at this time
        self.e7 = None
        self.e6 = None                     # coded E6 (1.6.0): proven by read or firmware reload
        self.ts = {}
        self.burner_last_active = None
        self.error = None
        # pre-boost (Vorboost): boost already when the boiler is close to its start threshold
        self.vorboost_aktiv = False
        self.vorboost_k = 1.0              # K before the learned start threshold
        self.kessel = None
        self.soll = None
        self.start_margin = START_MARGIN_DEFAULT_K   # learned (soll - kessel) at burner starts
        self.start_margins = []            # last observed values (for HA/diagnosis)
        self.vorboost_active = False
        self.starts = 0
        # burner curve (Brenner-Kennlinie)
        self.kurve_aktiv = False
        self.e6_aktiv = False              # 1.6.0: also lower the RAM copy of E6 (max)
        self.kurve_min = 60
        self.kurve_voll_k = 3.0
        self.kurve_start_s = 60.0
        self.aus_temp = None               # learned boiler temperature at heating burner stop
        self.aus_werte = []
        self.flame_since = None
        self.kurve_wert = None             # last computed curve value (diagnosis)
        # flue-gas spread controller (Abgas-Spreizung)
        self.spreizung_aktiv = False
        self.spreizung_soll = 5.0
        self.abgas = None
        self._sp_val = HIGH
        self._sp_last = None
        self._kessel_flame = None
        self._prev_flame = None
        self._prev_burner = None
        self._temp_hist = []               # (t, kessel, soll) for the start lookback
        # 2.0.0 learning cycle detection (takt_model.py)
        self.takt = takt_model.TaktLerner() if takt_model is not None else None
        self.aussen = None                 # outside temperature 0x0800
        self.ventile = None                # mean radiator valve opening (HA, %)
        self.soll_stabil = None            # setpoint outside the start sequence (context)
        self._takt_start_ok = False        # current burn began as a clean heating start
        self._takt_block_s = 0.0           # seconds the guard was not in control this cycle
        self._takt_last_t = None

    def update(self, key, value, now):
        if key == "gfa":
            b = value
            self.flame = bool(b[5] & 0x20)
            self.lockout = bool(b[5] & 0x40)
            self.sequence = bool(b[6] or b[7])
            burner = self.flame or self.sequence
            if self.flame and not self._prev_flame:
                self.flame_since = now
                self._sp_val, self._sp_last = HIGH, None
                self._kessel_flame = None
            elif not self.flame and self._prev_flame:
                self._learn_stop(now)
                self._takt_flame_off(now)
                self.flame_since = None
            self._prev_flame = self.flame
            if burner and self._prev_burner is False:
                self._learn_start(now)
                self._takt_burner_start(now)
            self._prev_burner = burner
            if burner:
                self.burner_last_active = now
        elif key in ("kessel", "soll", "abgas", "aussen"):
            v = int.from_bytes(bytes(value[:2]), "little", signed=True) / 10.0
            if not (-40.0 if key == "aussen" else -20.0) <= v <= 110.0:
                return          # implausible: ignore, goes stale -> no pre-boost
            setattr(self, key, v)
            if key in ("abgas", "aussen"):
                self.ts[key] = now
                return
            if key == "soll" and not self.sequence and v >= 20.0 and (
                    not self.flame or (self.flame_since is not None and now - self.flame_since > 60.0)):
                self.soll_stabil = v    # the firmware drops 0x555A (e.g. 16.5) during the start
            if key == "kessel" and self.flame:
                # peak boiler temperature of this burn = switch-off point
                if self._kessel_flame is None or v >= self._kessel_flame[1]:
                    self._kessel_flame = (now, v)
            if self.kessel is not None and self.soll is not None:
                self._temp_hist = [h for h in self._temp_hist if now - h[0] <= START_LOOKBACK_S[1]]
                self._temp_hist.append((now, self.kessel, self.soll))
        elif key == "ww":
            self.ww = value[0]
            if self.ww and self.takt is not None:
                self.takt.verwerfen()           # DHW inside a cycle: not a heating cycle
        elif key == "valve":
            self.valve = value[0]
            if self.valve != 1 and self.takt is not None:
                self.takt.verwerfen()
        elif key == "fault":
            self.fault = value[0]
        elif key == "e7":
            self.e7 = value[0]
        elif key == "e6":
            self.e6 = value[0]
        else:
            raise KeyError(key)
        self.ts[key] = now

    def _learn_start(self, now):
        """A burner start began: remember how far below the setpoint the boiler was."""
        self.starts += 1
        if self.ww or self.valve != 1:
            return
        before = [h for h in self._temp_hist
                  if START_LOOKBACK_S[0] <= now - h[0] <= START_LOOKBACK_S[1]]
        if not before:
            return
        _, kessel, soll = before[-1]
        margin = round(soll - kessel, 1)
        if not 0.0 <= margin <= 30.0:
            return
        self.start_margins = (self.start_margins + [margin])[-10:]
        self.start_margin = round((1 - START_MARGIN_ALPHA) * self.start_margin
                                  + START_MARGIN_ALPHA * margin, 2)

    def _learn_stop(self, now):
        """Heating burner stopped: remember the boiler temperature (switch-off point)."""
        if self.ww or self.valve != 1 or self._kessel_flame is None:
            return
        t_k, k_flame = self._kessel_flame
        if now - t_k > 60.0:
            return      # no recent boiler value from this burn
        if self.flame_since is None or now - self.flame_since < self.kurve_start_s:
            return      # very short burns are dominated by the start phase
        k = round(k_flame, 1)
        self.aus_werte = (self.aus_werte + [k])[-10:]
        self.aus_temp = k if self.aus_temp is None else round(
            (1 - AUS_ALPHA) * self.aus_temp + AUS_ALPHA * k, 2)

    # ---- 2.0.0 learning cycle detection ------------------------------------
    def takt_kontext(self, now):
        ventile = self.ventile
        if ventile is not None and now - self.ts.get("ventile", -1e9) > takt_model.CTX_STALE_S:
            ventile = None
        return {"soll": self.soll_stabil, "ventile": ventile, "aussen": self.aussen,
                "nachlauf_min": (self.nachlauf_s / 60.0 if self.nachlauf_aktiv else 0.0)}

    def _takt_heizbetrieb(self):
        return not self.ww and self.valve == 1

    def _takt_burner_start(self, now):
        if self.takt is None:
            return
        self._takt_start_ok = self._takt_heizbetrieb()
        if self._takt_start_ok:
            self.takt.heiz_start(now)
        else:
            self.takt.verwerfen()

    def _takt_flame_off(self, now):
        if self.takt is None:
            return
        clean = (self._takt_start_ok and self._takt_heizbetrieb() and self.flame_since is not None
                 and self._takt_block_s <= TAKT_BLOCK_S)
        if not clean:
            self.takt.verwerfen()
        else:
            self.takt.heiz_aus(now, now - self.flame_since, self.takt_kontext(now),
                               self.low, self.vorboost_aktiv)
        self._takt_start_ok = False
        self._takt_block_s = 0.0

    def takt_tick(self, now, state):
        """Count the seconds the guard is not in control (off, blocked, error)."""
        if self.takt is None:
            return
        if self._takt_last_t is not None and state in (AUS, GESPERRT, FEHLER):
            self._takt_block_s += max(0.0, min(5.0, now - self._takt_last_t))
            if self._takt_block_s > TAKT_BLOCK_S:
                self.takt.verwerfen()
        self._takt_last_t = now

    def _lerner_aktiv(self):
        return self.takt is not None and self.takt.aktiv and self.takt.aktion is not None

    def pause_stufe(self):
        """Pump level for the burner pause: the learnt action or the fixed `low`."""
        if self._lerner_aktiv():
            return max(LOW_MIN, min(HIGH, int(self.takt.aktion[0])))
        return self.low

    def takt_status(self, now):
        tk = self.takt
        tk.aktualisiere(self.takt_kontext(now))     # prediction for the current conditions
        st = tk.erkennung.zustand(now)
        emp = tk.empfehlung()
        st.update({
            "regler_aktiv": tk.aktiv, "gelernt": tk.gelernt, "verworfen": tk.verworfen,
            "aktion_stufe": tk.aktion[0] if tk.aktion else None,
            "aktion_vorboost": tk.aktion[1] if tk.aktion else None,
            "empfehlung_stufe": emp["stufe"] if emp else None,
            "empfehlung_vorboost": emp["vorboost"] if emp else None,
            "prognose_starts_h": emp["starts_h"] if emp else None,
            "taktrisiko": round(100 * emp["p_kurz"]) if emp else None,
            "kontext": tk.ctx, "letzter_zyklus": tk.letzter,
            "tabelle": [{k: p[k] for k in ("stufe", "vorboost", "starts_h", "p_kurz", "unsicherheit")}
                        for p in tk.tabelle],
            "risiko_soll": tk.risiko_soll(), "stufe_min": tk.stufe_min, "stufe_max": tk.stufe_max,
            "schwelle_starts": tk.erkennung.takt_starts, "version": VERSION,
            "timestamp": int(time.time())})
        return st

    def spreizung(self, now):
        """Boiler - flue gas (K), or None when unknown/stale."""
        if self.kessel is None or self.abgas is None:
            return None
        for k in ("kessel", "abgas"):
            if k not in self.ts or now - self.ts[k] > TEMP_STALE_S:
                return None
        return round(self.kessel - self.abgas, 1)

    def kurve(self, now):
        """Pump value for the burner curve, or None (-> 100 %)."""
        self.kurve_wert = None
        if not (self.kurve_aktiv or self.spreizung_aktiv) or not self.flame or self.flame_since is None:
            return None
        if now - self.flame_since < self.kurve_start_s:
            return None
        if "kessel" not in self.ts or now - self.ts["kessel"] > TEMP_STALE_S or self.kessel is None:
            return None
        if self.spreizung_aktiv:
            return self._spreiz_regler(now)
        if self.aus_temp is None:
            return None
        headroom = self.aus_temp - self.kessel
        if headroom <= self.kurve_voll_k:
            return None
        frac = min(1.0, (headroom - self.kurve_voll_k) / KURVE_SPAN_K)
        v = HIGH - frac * (HIGH - self.kurve_min)
        v = int(-(-v // KURVE_STEP) * KURVE_STEP)      # round up to the step
        v = max(LOW_MIN, min(HIGH, v))
        if v >= HIGH:
            return None
        self.kurve_wert = v
        return v

    def _spreiz_regler(self, now):
        sp = self.spreizung(now)
        if sp is None:
            self._sp_val, self._sp_last = HIGH, None
            return None
        if self.aus_temp is not None and self.aus_temp - self.kessel <= self.kurve_voll_k:
            self._sp_val, self._sp_last = HIGH, now      # switch-off protection
            return None
        if self._sp_last is None or now - self._sp_last >= SPREIZ_STEP_S:
            if sp < self.spreizung_soll - SPREIZ_DEADBAND_K:
                self._sp_val -= KURVE_STEP              # spread too small: less flow
            elif sp > self.spreizung_soll + SPREIZ_DEADBAND_K:
                self._sp_val += KURVE_STEP              # spread too large: more flow
            self._sp_val = max(max(LOW_MIN, self.kurve_min), min(HIGH, self._sp_val))
            self._sp_last = now
        if self._sp_val >= HIGH:
            return None
        self.kurve_wert = self._sp_val
        return self._sp_val

    def temps_fresh(self, now):
        return all(k in self.ts and now - self.ts[k] <= TEMP_STALE_S for k in ("kessel", "soll")) \
            and self.kessel is not None and self.soll is not None

    def vorboost(self, now):
        """True when the boiler is within `vorboost_k` of the learned start threshold."""
        aktiv = self.takt.aktion[1] if self._lerner_aktiv() else self.vorboost_aktiv
        if not aktiv or self.vorboost_k <= 0 or not self.temps_fresh(now):
            self.vorboost_active = False
            return False
        below = self.soll - self.kessel            # grows while the boiler cools down
        trigger = self.start_margin - self.vorboost_k
        if self.vorboost_active:
            self.vorboost_active = below >= trigger - VORBOOST_HYST_K
        else:
            self.vorboost_active = below >= trigger
        return self.vorboost_active

    def fresh(self, now):
        need = {"gfa": STALE_S, "ww": STALE_S, "valve": STALE_S,
                "fault": 3 * SLOW_PERIOD_S, "e7": 3 * SLOW_PERIOD_S}
        return all(k in self.ts and now - self.ts[k] <= lim for k, lim in need.items())

    def decide(self, now):
        """Return (state, reason). Only ABGESENKT (`low`) and KENNLINIE (`kurve_wert`) lower."""
        if self.error:
            return FEHLER, self.error
        if not self.enabled:
            return AUS, "ausgeschaltet"
        if not self.fresh(now):
            return GESPERRT, "Zustand unbekannt"
        if self.e7 != HIGH:
            return GESPERRT, f"E7 codiert {self.e7} statt 100"
        if self.e6 is not None and self.e6 != HIGH:
            # 27.11.2026 the coded E7 once took over the lowered RAM value by itself;
            # the same must never go unnoticed for E6 (maximum)
            return GESPERRT, f"E6 codiert {self.e6} statt 100"
        if self.stall_t is not None:
            # the firmware stopped reloading while we held a lowered value: the coded value may
            # have taken it over. Stay at 100 % until the RAM copies stay 100 for longer than
            # one reload period (PumpGuard clears stall_t).
            return GESPERRT, "Reload ausgeblieben"
        if self.fault or self.lockout:
            return GESPERRT, "Stoerung"
        if self.extern_until is not None and now < self.extern_until:
            return BOOST, self.extern_reason
        if self.ww:
            return BOOST, "Warmwasser"
        if self.valve != 1:
            return BOOST, "Ventil nicht Heizen"
        if self.flame:
            v = self.kurve(now)
            if v is not None:
                if self.spreizung_aktiv:
                    return KENNLINIE, f"Abgas-Spreizung {v} %"
                return KENNLINIE, f"Brenner-Kennlinie {v} %"
            return BOOST, "Flamme"
        if self.sequence:
            return BOOST, "Startsequenz"
        if self.nachlauf_aktiv and self.burner_last_active is not None \
                and now - self.burner_last_active < self.nachlauf_s:
            return BOOST, "Nachlauf"
        if self.vorboost(now):
            return BOOST, "Vorboost"
        if self._lerner_aktiv():
            stufe = self.pause_stufe()
            if stufe >= HIGH:
                return BOOST, "Lernstufe 100"
            return ABGESENKT, f"Lernstufe {stufe} %"
        if self.low >= HIGH:
            return BOOST, "Normalwert 100"
        return ABGESENKT, "Normalbetrieb"


def _parse_bool(payload):
    return payload.upper() in ("ON", "1", "TRUE", "EIN")


class Param:
    """One configurable value: MQTT ``<name>/set`` -> attribute -> retained ``<name>/state``.

    kind: bool | int | float1 (0.1 resolution) | minutes (stored as seconds) | seconds
    (stored as float seconds, shown as int). `attr` may be dotted ("takt.aktiv").
    """

    def __init__(self, name, attr, kind, lo=None, hi=None):
        self.name, self.attr, self.kind, self.lo, self.hi = name, attr, kind, lo, hi

    def parse(self, payload):
        """-> (stored value, state text) or None when invalid/out of range."""
        if self.kind == "bool":
            v = _parse_bool(payload)
            return v, ("ON" if v else "OFF")
        if self.kind in ("int", "seconds"):
            v = int(float(payload))
        elif self.kind == "float1":
            v = round(float(payload), 1)
        else:                                        # minutes
            v = float(payload)
        if not self.lo <= v <= self.hi:
            return None
        if self.kind == "seconds":
            return float(v), str(v)
        if self.kind == "minutes":
            return v * 60.0, str(int(v) if v == int(v) else v)
        return v, str(v)


PARAMS = {p.name: p for p in (
    Param("enabled", "enabled", "bool"),
    Param("low", "low", "int", LOW_MIN, LOW_MAX),
    Param("nachlauf_aktiv", "nachlauf_aktiv", "bool"),
    Param("nachlauf", "nachlauf_s", "minutes", 0, NACHLAUF_MAX_MIN),
    Param("vorboost_aktiv", "vorboost_aktiv", "bool"),
    Param("vorboost", "vorboost_k", "float1", 0, VORBOOST_MAX_K),
    Param("kurve_aktiv", "kurve_aktiv", "bool"),
    Param("kurve_min", "kurve_min", "int", LOW_MIN, LOW_MAX),
    Param("kurve_voll_k", "kurve_voll_k", "float1", 0, 15),
    Param("kurve_start_s", "kurve_start_s", "seconds", 0, 300),
    Param("spreizung_aktiv", "spreizung_aktiv", "bool"),
    Param("spreizung_soll", "spreizung_soll", "float1", 1, 20),
    Param("e6_aktiv", "e6_aktiv", "bool"),
    Param("heilung_aktiv", "heilung_aktiv", "bool"),
    # 2.0.0: learning cycle detection / controller (takt_model.py)
    Param("takt_aktiv", "takt.aktiv", "bool"),
    Param("takt_min", "takt.stufe_min", "int", LOW_MIN, LOW_MAX),
    Param("takt_max", "takt.stufe_max", "int", LOW_MIN, LOW_MAX),
    Param("takt_schwelle", "takt.erkennung.takt_starts", "int", 2, 12),
)}
TAKT_PARAMS = ("takt_aktiv", "takt_min", "takt_max", "takt_schwelle")


class PumpGuard:
    """Serial side. `do_request(fc, addr, n, data) -> (rc, addr, data)`."""

    def __init__(self, settings, logger, do_request, mqtt_factory=None, boost_after_start=True):
        self.settings = settings
        # after a (re)start the burner history is unknown: treat it as "just active" so the
        # Nachlauf boost covers a pause that was already running (fail-safe direction)
        self._boost_after_start = boost_after_start
        self.log = logger
        self.do_request = do_request
        self.logic = GuardLogic()
        self.base = str(getattr(settings, "mqtt_topic", "openv")).rstrip("/") + "/pump_guard"
        self.active = not getattr(settings, "vs1protocol", True)
        self.next_state = self.next_slow = self.next_ram = self.next_temp = 0.0
        self.rr_state = self.rr_slow = self.rr_temp = 0
        self.ram = None
        self.ram_e6 = None
        self.last_low_written = None
        self.last_e6_written = None
        self.last_repair_t = 0.0
        self.reload_seen_t = None
        self.last_tick_t = None
        self.write100_t = None
        self.next_stall_read = 0.0
        self.repairs = 0
        self.writes = 0
        self.block_since = None        # (which, since) while "E7/E6 codiert X statt 100" blocks
        self.heal_times = []           # monotonic times of heal writes (last hour)
        self.heal_count = 0
        self.heal_last = None          # wall-clock time of the last heal
        self._target = None
        self.last_pub = 0.0
        self.last_state = None
        self.last_takt_pub = 0.0
        self.last_takt_save = 0.0
        self.takt_loaded = False       # retained model restored (or nothing to restore)
        self.lock = threading.Lock()
        self.client = None
        self.state_dir = getattr(settings, "pump_guard_state_dir", STATE_DIR_DEFAULT)
        self.saved = {}                # name -> state text known from the local file
        self._load_files()
        if mqtt_factory is None and getattr(settings, "mqtt_broker", None):
            mqtt_factory = self._paho_client
        if mqtt_factory is not None:
            try:
                self._mqtt(mqtt_factory)
            except Exception as exc:  # never break the splitter
                self.log.warning(f"pump_guard: MQTT setup failed: {exc}")
        self.log.info(f"pump_guard {VERSION}: {'aktiv (P300)' if self.active else 'inaktiv (VS1)'}"
                      f"{'' if self.logic.takt is not None else ', Takt-Lernen nicht verfügbar'}")

    # ---- local persistence (2.1.0) -------------------------------------
    def _file(self, name):
        """Path below the state directory, or None while persistence is not available."""
        d = self.state_dir
        if not d or not os.path.isdir(d):
            return None
        return os.path.join(d, name)

    @staticmethod
    def _write_json(path, obj, sync):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, separators=(",", ":"), sort_keys=True)
            if sync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)

    def _load_files(self):
        """Settings and model from disk (before MQTT). Invalid entries are skipped."""
        path = self._file("state.json")
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    stored = json.load(f).get("params", {})
                for name, text in stored.items():
                    param = PARAMS.get(name)
                    if param is None or (name in TAKT_PARAMS and self.logic.takt is None):
                        continue
                    try:
                        parsed = param.parse(str(text))
                    except (TypeError, ValueError):
                        parsed = None
                    if parsed is None:
                        continue
                    self._set_attr(param.attr, parsed[0])
                    self.saved[name] = parsed[1]
                self.log.info(f"pump_guard: Einstellungen aus Datei geladen ({len(self.saved)} Werte)")
            except Exception as exc:
                self.log.warning(f"pump_guard: Einstellungsdatei nicht geladen: {exc}")
        path = self._file("takt_modell.json")
        if path and os.path.exists(path) and self.logic.takt is not None:
            try:
                with open(path, encoding="utf-8") as f:
                    self.logic.takt.load(json.load(f))
                self.log.info(f"pump_guard: Taktmodell aus Datei geladen ({self.logic.takt.gelernt} Zyklen)")
            except Exception as exc:
                self.log.warning(f"pump_guard: Taktmodell-Datei nicht geladen: {exc}")

    def _save_param(self, name, out):
        self.saved[name] = out
        path = self._file("state.json")
        if path is None:
            return
        try:
            self._write_json(path, {"version": 1, "params": self.saved}, sync=True)
        except Exception as exc:
            self.log.warning(f"pump_guard: Einstellungen nicht gespeichert: {exc}")

    # ---- MQTT -----------------------------------------------------------
    def _paho_client(self):
        import paho.mqtt.client as paho
        s = self.settings
        cid = "olswitch_pumpguard_" + str(s.mqtt_topic).replace("/", "").replace(" ", "")
        try:
            c = paho.Client(paho.CallbackAPIVersion.VERSION2, cid)
        except Exception:
            c = paho.Client(client_id=cid)
        creds = getattr(s, "mqtt_user", None)
        if creds is not None and str(creds).strip():
            user, _, pwd = str(creds).strip().partition(":")
            c.username_pw_set(user, password=(pwd or None))
        if getattr(s, "mqtt_tls_enable", False):
            import ssl
            skip = bool(getattr(s, "mqtt_tls_skip_verify", False))
            c.tls_set(ca_certs=getattr(s, "mqtt_tls_ca_certs", None),
                      certfile=getattr(s, "mqtt_tls_certfile", None),
                      keyfile=getattr(s, "mqtt_tls_keyfile", None),
                      cert_reqs=(ssl.CERT_NONE if skip else ssl.CERT_REQUIRED))
            c.tls_insecure_set(skip)
        c.on_connect = self._on_connect
        host, _, port = str(s.mqtt_broker).partition(":")
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        c.connect_async(host, int(port or 1883))
        c.loop_start()
        return c

    def _mqtt(self, factory):
        c = factory()
        if c is None:
            raise RuntimeError("no MQTT client")
        c.on_message = self._on_message
        self.client = c
        if getattr(c, "on_connect", None) is None:
            self._on_connect(c, None, None, 0)

    def _params(self):
        return [n for n in PARAMS if self.logic.takt is not None or n not in TAKT_PARAMS]

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        topics = self._params()
        subs = ([(f"{self.base}/{t}/set", 0) for t in topics]
                + [(f"{self.base}/{t}/state", 0) for t in topics]
                + [(f"{self.base}/extern/set", 0)])
        if self.logic.takt is not None:
            subs += [(f"{self.base}/ventile/set", 0), (f"{self.base}/takt_modell", 0)]
        client.subscribe(subs)
        client.publish(f"{self.base}/protocol", "P300" if self.active else "VS1", retain=True)
        if self._file("state.json"):
            for name, out in list(self.saved.items()):   # heal a broker that lost its retained state
                client.publish(f"{self.base}/{name}/state", out, retain=True)
        self.last_state = None  # republish status after (re)connect
        if not self.active:
            self._publish_status(AUS, "nur im P300-Betrieb", force=True)

    def _set_attr(self, dotted, value):
        obj = self.logic
        *path, last = dotted.split(".")
        for p in path:
            obj = getattr(obj, p)
        setattr(obj, last, value)

    def _on_message(self, client, userdata, msg):
        try:
            payload = msg.payload.decode(errors="replace").strip()
            topic = msg.topic[len(self.base) + 1:]
            if topic == "takt_modell":
                self._load_takt(payload)
                return
            name, kind = topic.split("/", 1)
            if kind == "state" and not msg.retain:
                return  # our own echo; only retained state restores config
            if kind not in ("set", "state"):
                return
            if name == "extern":
                if kind == "set" and not msg.retain:
                    self.request_extern(payload)
                return
            if name == "ventile":
                if kind == "set":
                    self.set_ventile(payload)
                return
            param = PARAMS.get(name)
            if param is None or (name in TAKT_PARAMS and self.logic.takt is None):
                return
            if kind == "state" and name in self.saved and self._file("state.json"):
                return  # 2.1.0: the local file is authoritative for values it knows
            parsed = param.parse(payload)
            if parsed is None:
                return
            value, out = parsed
            with self.lock:
                if name == "enabled" and value and not self.logic.enabled:
                    self.logic.error = None  # switching on acknowledges an error
                self._set_attr(param.attr, value)
            if kind == "set":
                client.publish(f"{self.base}/{name}/state", out, retain=True)
            self._save_param(name, out)
        except Exception as exc:
            self.log.warning(f"pump_guard: bad message {msg.topic}: {exc}")

    def set_ventile(self, payload, now=None):
        """Mean opening of the radiator valves (HA automation, %); empty/unknown clears it."""
        now = time.monotonic() if now is None else now
        try:
            v = float(payload)
        except ValueError:
            v = None
        with self.lock:
            if v is None or not 0.0 <= v <= 100.0:
                self.logic.ventile = None
            else:
                self.logic.ventile = round(v, 1)
                self.logic.ts["ventile"] = now

    def _load_takt(self, payload):
        """Restore the learnt model from the retained topic (once, before learning starts)."""
        if self.logic.takt is None or self.takt_loaded or not payload:
            self.takt_loaded = True
            return
        try:
            data = json.loads(payload)
            with self.lock:
                if self.logic.takt.gelernt == 0:
                    self.logic.takt.load(data)
                    self.log.info(f"pump_guard: Taktmodell geladen ({self.logic.takt.gelernt} Zyklen)")
        except Exception as exc:
            self.log.warning(f"pump_guard: Taktmodell nicht geladen: {exc}")
        self.takt_loaded = True

    def request_extern(self, payload, now=None):
        """External boost request ``<seconds>[;<reason>]``; 0 ends it."""
        now = time.monotonic() if now is None else now
        secs, _, reason = payload.partition(";")
        v = float(secs)
        if not 0 <= v <= EXTERN_MAX_S:
            self.log.warning(f"pump_guard: extern {payload!r} out of range")
            return
        reason = reason.strip()[:60] or "Extern"
        with self.lock:
            if v == 0:
                self.logic.extern_until = None
            else:
                self.logic.extern_until = now + v
                self.logic.extern_reason = reason

    def _heal(self, state, reason, now):
        """Restore a coded E7/E6 the firmware took over from the lowered RAM value."""
        which = reason[:2] if state == GESPERRT and reason.startswith(("E7 codiert", "E6 codiert")) else None
        # while the 1.8.0 stall check verifies, the reason alternates between the proven drift
        # and "Reload ausgeblieben" (its 100 write makes 0x27E7 read 100 for a moment): that
        # keeps the drift episode alive, every other state ends it
        episode = which is not None or (state == GESPERRT and reason == "Reload ausgeblieben")
        if not episode or not self.logic.enabled or not self.logic.heilung_aktiv:
            self.block_since = None
            return
        if which is None:
            return                      # no fresh proof right now: never write on a stall alone
        if self.block_since is None or self.block_since[0] != which:
            self.block_since = (which, now)
            return
        if now - self.block_since[1] < HEAL_AFTER_S:
            return
        self.heal_times = [t for t in self.heal_times if now - t < 3600.0]
        if len(self.heal_times) >= HEAL_MAX_PER_HOUR or (
                self.heal_times and now - self.heal_times[-1] < HEAL_MIN_GAP_S):
            return
        topic = getattr(self.settings, "mqtt_listen", None)
        if self.client is None or not topic:
            return
        cmd = HEAL_WRITES[which]
        self.client.publish(topic, cmd)
        self.heal_times.append(now)
        self.heal_count += 1
        self.heal_last = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.log.warning(f"pump_guard: {reason} seit {now - self.block_since[1]:.0f} s -> "
                         f"Codierung zurückgesetzt ({cmd})")

    def _status(self, state, reason, now):
        lg = self.logic
        return {"state": state, "reason": reason, "ram_e7": self.ram, "ram_e6": self.ram_e6,
                "e6_aktiv": lg.e6_aktiv, "low": lg.low, "pause_stufe": lg.pause_stufe(),
                "nachlauf_min": round(lg.nachlauf_s / 60.0, 1),
                "enabled": lg.enabled, "repairs": self.repairs, "writes": self.writes,
                "flame": lg.flame, "sequence": lg.sequence, "lockout": lg.lockout,
                "ww": lg.ww, "valve": lg.valve, "e7": lg.e7, "e6": lg.e6, "fault": lg.fault,
                "vorboost_k": lg.vorboost_k, "vorboost": lg.vorboost_active,
                "vorboost_aktiv": lg.vorboost_aktiv, "nachlauf_aktiv": lg.nachlauf_aktiv,
                "kurve_aktiv": lg.kurve_aktiv, "kurve_min": lg.kurve_min,
                "spreizung_aktiv": lg.spreizung_aktiv, "spreizung_soll": lg.spreizung_soll,
                "abgas": lg.abgas, "spreizung": lg.spreizung(now),
                "kurve_voll_k": lg.kurve_voll_k, "kurve_start_s": lg.kurve_start_s,
                "kurve_wert": lg.kurve_wert, "aus_temp": lg.aus_temp, "aus_werte": lg.aus_werte,
                "kessel": lg.kessel, "soll": lg.soll, "aussen": lg.aussen,
                "unter_soll": (round(lg.soll - lg.kessel, 1)
                               if lg.kessel is not None and lg.soll is not None else None),
                "start_schwelle": lg.start_margin, "start_werte": lg.start_margins,
                "starts": lg.starts,
                "heilung_aktiv": lg.heilung_aktiv, "heilungen": self.heal_count,
                "heilung_letzte": self.heal_last,
                "extern_s": (round(lg.extern_until - now) if lg.extern_until is not None
                             and now < lg.extern_until else 0),
                "protocol": "P300" if self.active else "VS1", "version": VERSION,
                "timestamp": int(time.time())}

    def _publish_status(self, state, reason, now=None, force=False):
        now = time.monotonic() if now is None else now
        changed = (state, reason) != self.last_state
        if not (force or changed or now - self.last_pub >= 10):
            return
        if changed and self.last_state is not None:
            self.log.info(f"pump_guard: {state} ({reason})")
        self.last_state = (state, reason)
        self.last_pub = now
        if self.client is None:
            return
        try:
            self.client.publish(f"{self.base}/status", json.dumps(self._status(state, reason, now)),
                                retain=True)
            self.client.publish(f"{self.base}/zustand", state, retain=True)
        except Exception:
            pass

    def _publish_takt(self, now):
        """Cycle detection/model status (every 30 s) and the learnt model (after learning)."""
        tk = self.logic.takt
        if tk is None or self.client is None:
            return
        try:
            if now - self.last_takt_pub >= 30.0:
                self.last_takt_pub = now
                with self.lock:
                    status = self.logic.takt_status(now)
                self.client.publish(f"{self.base}/takt", json.dumps(status), retain=True)
            if tk.dirty and now - self.last_takt_save >= 60.0:
                self.last_takt_save = now
                with self.lock:
                    tk.dirty = False
                    modell = tk.to_dict()
                    data = json.dumps(modell, separators=(",", ":"))
                self.client.publish(f"{self.base}/takt_modell", data, retain=True)
                path = self._file("takt_modell.json")
                if path:
                    self._write_json(path, modell, sync=False)
        except Exception as exc:
            self.log.warning(f"pump_guard: Takt-Status nicht gesendet: {exc}")

    # ---- serial ---------------------------------------------------------
    def _read(self, spec):
        if spec not in ALLOWED_READS:
            raise RuntimeError(f"blocked read {spec}")
        fc, addr, n = spec
        rc, _, data = self.do_request(fc, addr, n, b"")
        if rc != 0x01 or data is None or len(data) != n:
            return rc, None
        return rc, bytes(data)

    def _allowed(self, value):
        return value == HIGH or (value == self._target and LOW_MIN <= value < HIGH)

    def _write_ram(self, value, e6=None):
        """E7 only, or (e6 given) E6+E7 as one 2-byte write at 0x20A4."""
        if not self._allowed(value) or (e6 is not None and not self._allowed(e6)):
            raise RuntimeError(f"blocked RAM value {value}/{e6}")
        if e6 is None:
            rc, _, _ = self.do_request(0x04, RAM_E7_ADDR, 1, bytes([value]))
        else:
            rc, _, _ = self.do_request(0x04, RAM_E6_ADDR, 2, bytes([e6, value]))
        self.writes += 1
        return rc

    def tick(self, now=None):
        """Do at most one telegram. Returns retcode or None if nothing was sent.

        Order of the phases (the first one that sends a telegram ends the tick):
          release   leaving a lowered state: write 100 once (faster boost)
          verify    after a reload stall: prove by RAM reads that the codings are 100
          ram       while lowering: read the RAM copies and repair a firmware reload
          slow      fault / coded E7 / coded E6 / outside temperature
          temp      boiler temperature, setpoint, flue gas
          state     GFA (flame/sequence), DHW, valve
        """
        if not self.active:
            return None
        now = time.monotonic() if now is None else now
        try:
            with self.lock:
                if self._boost_after_start:
                    self._boost_after_start = False
                    if self.logic.burner_last_active is None:
                        self.logic.burner_last_active = now
                state, reason = self.logic.decide(now)
                self.logic.takt_tick(now, state)
                low = self.logic.kurve_wert if state == KENNLINIE else self.logic.pause_stufe()
                self._target = low
                # E6 is only lowered once its coded 100 is proven
                e6_aktiv = self.logic.e6_aktiv and self.logic.e6 == HIGH
            self._heal(state, reason, now)
            self._publish_status(state, reason, now)
            self._publish_takt(now)
            lowering = state in LOWERING
            if self._reload_watchdog(lowering, now):
                return None
            if not lowering:
                for phase in (self._phase_release, self._phase_verify):
                    rc = phase(now)
                    if rc is not _IDLE:
                        return rc
            elif now >= self.next_ram:
                return self._phase_ram(now, low, e6_aktiv)
            for phase in (self._phase_slow, self._phase_temp, self._phase_state):
                rc = phase(now, lowering)
                if rc is not _IDLE:
                    return rc
            return None
        except Exception as exc:
            with self.lock:
                self.logic.error = f"Ausnahme: {exc}"
            self.log.warning(f"pump_guard: {exc}")
            return None

    def _reload_watchdog(self, lowering, now):
        """1.8.0: True when the firmware reload stayed away too long (tick ends, 100 %)."""
        gap = self.last_tick_t is not None and now - self.last_tick_t > TICK_GAP_S
        self.last_tick_t = now
        if not lowering:
            self.reload_seen_t = None
        elif self.reload_seen_t is None or gap:
            self.reload_seen_t = now        # (re)start the reload watchdog
        elif now - self.reload_seen_t > RELOAD_TIMEOUT_S:
            # reloads are visible while the RAM copy differs from the coded value. If none
            # is seen any more, the coded value may have taken over our lowered value
            # (27.11.2026, twice): fall back to 100 % and verify by RAM reads.
            with self.lock:
                self.logic.stall_t = now
            self.log.warning("pump_guard: keine Firmware-Reload-Rückladung sichtbar, "
                             "100 % und Prüfung der Codierung")
            return True
        return False

    def _phase_release(self, now):
        """Leaving ABGESENKT/KENNLINIE: write 100 once right away (faster boost)."""
        if self.ram in (None, HIGH) and self.ram_e6 in (None, HIGH):
            return _IDLE
        both = self.ram_e6 not in (None, HIGH)
        rc = self._write_ram(HIGH, HIGH if both else None)
        if rc == 0x01:
            self.ram = HIGH
            self.write100_t = now
            if both:
                self.ram_e6 = HIGH
        else:
            self.ram = None     # unknown; the firmware reload restores 100 anyway
            self.ram_e6 = None
        return rc

    def _phase_verify(self, now):
        """After a reload stall: verify with RAM reads that the coded values are 100 again."""
        if self.logic.stall_t is None or now < self.next_stall_read:
            return _IDLE
        self.next_stall_read = now + 0.5
        rc, data = self._read(READ_RAM)
        if data is None:
            return rc
        ram, ram6 = data[RAM_E7_OFFSET], data[RAM_E6_OFFSET]
        self.ram, self.ram_e6 = ram, ram6
        if ram == HIGH and ram6 == HIGH:
            if self.write100_t is None:
                self.write100_t = now       # RAM is 100: time one full reload period
            elif now - self.write100_t >= RELOAD_PERIOD_MAX_S:
                with self.lock:
                    self.logic.update("e7", bytes([HIGH]), now)
                    self.logic.update("e6", bytes([HIGH]), now)
                    self.logic.stall_t = None
                self.write100_t = None
            return rc
        if self.write100_t is None or now - self.write100_t < 1.0:
            rc = self._write_ram(HIGH, HIGH)      # our 100 did not land (yet)
            self.write100_t = now
            return rc
        # a reload brought a different value although we wrote 100: coded value drifted
        with self.lock:
            self.logic.update("e7", bytes([ram]), now)
            self.logic.update("e6", bytes([ram6]), now)
        self.next_stall_read = now + 1.0
        return rc

    def _phase_ram(self, now, low, e6_aktiv):
        """While lowering: read the RAM copies and repair in the same tick
        (read + write back-to-back, exactly like the Phase-0 probe)."""
        self.next_ram = now + RAM_PERIOD_S
        rc, data = self._read(READ_RAM)
        if data is None:
            return rc
        ram = data[RAM_E7_OFFSET]
        ram6 = data[RAM_E6_OFFSET]
        prev, self.ram = self.ram, ram
        self.ram_e6 = ram6
        want6 = low if e6_aktiv else HIGH
        if ram == low and ram6 == want6:
            if now - self.last_repair_t > RAM_OVERDUE_S:
                self.next_ram = now + RAM_OK_PERIOD_S
            return rc
        # E6 is only touched with the option on, or to undo a leftover lowered E6
        ok7 = ram in (HIGH, low, self.last_low_written)
        ok6 = ram6 in (HIGH, low, self.last_e6_written)
        if ok7 and ok6 and ram != HIGH:
            # 1.8.0: the RAM still holds a lowered value from before (target changed,
            # E6 option toggled). Do NOT write now: 27.11.2026 both coding takeovers
            # followed a value-change write that landed just before a firmware reload.
            # Wait for the next visible reload and write right after it.
            return rc
        if not (ok7 and ok6):
            self.logic.error = f"unerwarteter RAM-Wert {ram}/{ram6}"
            return rc
        # ram == HIGH: the firmware reload restored 100 -> proof that E7 is coded 100;
        # E6 is reloaded in the same moment, so ram6 is the coded E6
        self.reload_seen_t = now
        with self.lock:
            self.logic.update("e7", bytes([HIGH]), now)
            if prev not in (None, HIGH) and self.last_e6_written is not None:
                self.logic.update("e6", bytes([ram6]), now)
        if ram6 != HIGH and prev not in (None, HIGH) and self.last_e6_written is not None:
            return rc       # E6 drifted: decide() blocks on the next tick
        if prev not in (None, HIGH):
            self.repairs += 1
        pair = e6_aktiv or ram6 != HIGH
        rc = self._write_ram(low, want6 if pair else None)
        if rc == 0x01:
            self.ram, self.last_low_written = low, low
            if pair:
                self.ram_e6 = want6
                if want6 != HIGH:
                    self.last_e6_written = want6
            self.next_ram = now + RAM_QUIET_S
            self.last_repair_t = now
        return rc

    def _phase_slow(self, now, lowering):
        if now < self.next_slow:
            return _IDLE
        self.next_slow = now + SLOW_PERIOD_S / 2
        # 0x27E7 mirrors the RAM copy: while lowering it would read `low`,
        # so the coded value is then proven by the reload to 100 instead.
        slot = self.rr_slow % 8
        self.rr_slow += 1
        if slot in (1, 5) and not lowering and self.ram in (None, HIGH):
            return self._read_update(READ_E7, "e7", now)
        if slot in (3, 7) and self.ram_e6 in (None, HIGH):
            return self._read_update(READ_E6, "e6", now)
        if slot == 6:
            return self._read_update(READ_AUSSEN, "aussen", now)
        return self._read_update(READ_FAULT, "fault", now)

    def _phase_temp(self, now, lowering):
        """Boiler temperature / setpoint / flue gas (pre-boost, learning, curve)."""
        if now < self.next_temp:
            return _IDLE
        self.next_temp = now + TEMP_PERIOD_S / 3
        spec, key = ((READ_KESSEL, "kessel"), (READ_SOLL, "soll"),
                     (READ_ABGAS, "abgas"))[self.rr_temp % 3]
        self.rr_temp += 1
        return self._read_update(spec, key, now)

    def _phase_state(self, now, lowering):
        """Fast state reads (round robin)."""
        if now < self.next_state:
            return _IDLE
        self.next_state = now + STATE_PERIOD_S / 3
        spec, key = ((READ_GFA, "gfa"), (READ_WW, "ww"), (READ_VALVE, "valve"))[self.rr_state % 3]
        self.rr_state += 1
        return self._read_update(spec, key, now)

    def _read_update(self, spec, key, now):
        rc, data = self._read(spec)
        if data is not None:
            with self.lock:
                self.logic.update(key, data, now)
        return rc

    def reset_link(self, do_request=None):
        """Called after a serial re-open: RAM state unknown, keep config."""
        if do_request is not None:
            self.do_request = do_request
        self.ram = None
        self.ram_e6 = None
        self.last_low_written = None
        self.last_e6_written = None
        self.next_ram = self.next_slow = self.next_state = self.next_temp = 0.0
        with self.lock:
            self.logic.ts = {}
            self.logic.error = None
            if self.logic.takt is not None:
                self.logic.takt.verwerfen()      # a link gap breaks the running cycle


_IDLE = object()     # phase sentinel: nothing to send in this phase
_guard = None


def get(settings, logger, do_request, mqtt_factory=None):
    """Module singleton; survives splitter-internal restarts of the main loop."""
    global _guard
    if _guard is None:
        _guard = PumpGuard(settings, logger, do_request, mqtt_factory)
    else:
        _guard.reset_link(do_request)
    return _guard
