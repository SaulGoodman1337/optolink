"""Tests for the Abgleich-Assistent (tools/optolink-abgleich.py)."""
import importlib.util
from pathlib import Path
import unittest

SRC = Path(__file__).resolve().parents[1] / "tools" / "optolink-abgleich.py"
SPEC = importlib.util.spec_from_file_location("optolink_abgleich", SRC)
ab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ab)
T0 = 1_800_000_000.0


def hold(v):
    return ab.Series([(T0, v)])


def run(valve, setpoint, temp, hours=20, active="on", ref=21):
    s = ab.sample_room(T0, T0 + hours * 3600, active=hold(active), valve=hold(valve),
                       setpoint=hold(setpoint), temp=hold(temp), reference=hold(ref), force_open_c=28)
    return ab.evaluate(s, 12)


class EvaluateTest(unittest.TestCase):
    def test_self_test(self):
        self.assertEqual(ab.self_test(), 0)

    def test_undersupplied(self):
        self.assertEqual(run("100", 21, "20")["empfehlung"], "+1")

    def test_oversupplied(self):
        self.assertEqual(run("5", 20, "21")["empfehlung"], "-1")

    def test_balanced(self):
        e = run("50", 21, "21")
        self.assertEqual(e["empfehlung"], "OK")
        self.assertEqual(e["ventil_mittel"], 50.0)

    def test_forced_open_uses_reference(self):
        e = run("99", 30.5, "20", ref=21)
        self.assertEqual(e["empfehlung"], "+1")
        self.assertEqual(e["zwangsoffen"], 100)

    def test_not_enough_hours(self):
        self.assertEqual(run("50", 21, "21", hours=5)["empfehlung"], "Daten sammeln")

    def test_pump_off_ignored(self):
        self.assertEqual(run("50", 21, "21", active="off")["stunden"], 0)


class OffsetTest(unittest.TestCase):
    kw = dict(hours_since_change=10, day_change=0, setpoint_age_h=None, available=True)
    good = {"stunden": 20, "empfehlung": "OK", "zwangsoffen": 0, "ventil_mittel": 80,
            "abweichung": 1.2, "unter_soll": 0}

    def test_throttle_overheated_room(self):
        self.assertEqual(ab.decide_offset(self.good, 0, 0, {}, **self.kw)[:2], ("+", 0.5))

    def test_unreachable_thermostat_does_nothing(self):
        kw = {**self.kw, "available": False}
        self.assertEqual(ab.decide_offset(self.good, 0, 0, {}, **kw)[0], "warten")

    def test_daily_limit(self):
        kw = {**self.kw, "day_change": 1.0}
        self.assertEqual(ab.decide_offset(self.good, 0, 0, {}, **kw)[0], "warten")

    def test_emergency_needs_raised_offset(self):
        cold = [{"t": T0 + i * 300, "temp": 19.0, "target": 21.0} for i in range(30)]
        self.assertTrue(ab.emergency_room(cold, 1.0, 0.0, {}))
        self.assertFalse(ab.emergency_room(cold, 0.0, 0.0, {}))


if __name__ == "__main__":
    unittest.main()


class StepIntegrationTest(unittest.TestCase):
    """_offset_step with faked Home Assistant: dry run, live write, emergency, no-reach."""

    def make(self, live=True, frei=True, offsets=None):
        svc = object.__new__(ab.Service)
        svc.cfg = {"force_open_c": 28}
        svc.rooms = [{"id": "a", "name": "A", "address": "X1"}, {"id": "b", "name": "B", "address": "X2"}]
        svc.ocfg = {**ab.OFFSET_DEFAULTS, "min_write_gap_s": 0, "readback_delay_s": 0}
        svc.ha_url, svc.base = "http://x", "openv"
        svc.state = {"_offset": {"aktiv": live},
                     "a": {"offset_frei": frei, "stufe": 7.0}, "b": {"offset_frei": frei, "stufe": 7.0}}
        svc.published = []
        svc.client = type("C", (), {"publish": staticmethod(lambda *a, **k: svc.published.append(a))})()
        svc._save_state = lambda: None
        self.dev = dict(offsets or {"X1": 0.0, "X2": 0.0})
        self.writes = []
        self.ha = {"sensor.homematic_sv_dutycycle": "10"}
        ab.ha_state = lambda url, tok, e: self.ha.get(e)
        ab.read_offset = lambda url, tok, room: self.dev.get(room["address"])
        def w(url, tok, room, val, delay=0):
            self.writes.append((room["address"], val)); self.dev[room["address"]] = val
            return val
        ab.write_offset = w
        return svc

    @staticmethod
    def res(dev=1.2, hours=20, avail=True, osamples=None):
        if osamples is None:
            osamples = ab.sample_room(T0, T0 + hours * 3600, active=hold("on"), valve=hold("80"),
                                      setpoint=hold(21.0), temp=hold(str(21.0 + dev)), reference=hold("21"),
                                      force_open_c=28)
        return {"zwangsoffen": 0, "_available": avail, "_osamples": osamples, "_setpoint": 21.0,
                "_setpoint_age": None}

    def test_dry_run_writes_nothing(self):
        svc = self.make(live=False)
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [])
        self.assertTrue(svc.state["a"]["aktion"].startswith("Vorschlag"))

    def test_live_step_and_limit(self):
        svc = self.make()
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [("X1", 0.5), ("X2", 0.5)])
        self.writes.clear()
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0 + 7 * 3600)
        self.assertEqual(self.writes, [("X1", 1.0), ("X2", 1.0)])
        self.writes.clear()   # 1.0 K/day reached
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0 + 14 * 3600)
        self.assertEqual(self.writes, [])

    def test_offset_not_readable_blocks_write(self):
        svc = self.make()
        ab.read_offset = lambda *a: None
        svc._offset_step({"a": self.res(), "b": self.res()}, T0, T0) if False else None
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [])      # unreadable -> never write blind
        self.assertIn("gesperrt", svc.state["a"]["grund"])

    def test_unreachable(self):
        svc = self.make()
        svc._offset_step({"a": self.res(avail=False), "b": self.res(avail=False)}, "t", T0)
        self.assertEqual(self.writes, [])

    def test_emergency_resets_all(self):
        svc = self.make(offsets={"X1": 1.5, "X2": 1.0})
        for k in "ab":
            svc.state[k].update(offset_start=0.0, offset=svc.state.get(k, {}).get("offset"))
        svc.state["a"]["offset_start"] = 0.0
        svc.state["b"]["offset_start"] = 0.0
        cold = [{"t": T0 + i * 300, "temp": 19.0, "target": 21.0} for i in range(30)]
        svc._offset_step({"a": self.res(osamples=cold), "b": self.res()}, "t", T0 + 9000)
        self.assertEqual(sorted(self.writes), [("X1", 0.0), ("X2", 0.0)])
        self.assertFalse(svc.state["_offset"]["aktiv"])

    def test_soll_check(self):
        svc = self.make()
        st = {}
        svc._soll_check({"soll": 21}, st, {"_setpoint": 30.5})
        self.assertTrue(st["soll_pruefung"].startswith("FEHLER"))
        svc._soll_check({"soll": 21}, st, {"_setpoint": 21.0})
        self.assertTrue(st["soll_pruefung"].startswith("OK"))

    def test_duty_cycle_blocks_write(self):
        svc = self.make()
        self.ha["sensor.homematic_sv_dutycycle"] = "55"
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [])
        self.assertIn("Duty Cycle", svc.state["a"]["grund"])

    def test_write_gap_spreads_writes(self):
        svc = self.make()
        svc.ocfg["min_write_gap_s"] = 120
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [("X1", 0.5)])          # second room waits
        self.assertIn("Funk-Schonung", svc.state["b"]["grund"])
        self.assertEqual(len(svc.state["_offset"]["protokoll"]), 1)

    def test_manual_room_untouched(self):
        svc = self.make()
        svc.rooms[0]["manuell"] = "input_boolean.heizplan_a_manuell"
        self.ha["input_boolean.heizplan_a_manuell"] = "on"
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [("X2", 0.5)])
        self.assertIn("manuell", svc.state["a"]["grund"])

    def test_excluded_room(self):
        svc = self.make()
        svc.rooms[0]["offset_aus"] = "Thermostat nicht montiert"
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertEqual(self.writes, [("X2", 0.5)])
        self.assertEqual(svc.state["a"]["aktion"], "aus")

    def test_frei_default_on(self):
        svc = self.make()
        del svc.state["a"]["offset_frei"]
        svc._offset_step({"a": self.res(), "b": self.res()}, "t", T0)
        self.assertIn(("X1", 0.5), self.writes)


class OffsetIndexTest(unittest.TestCase):
    def test_index(self):
        self.assertEqual(ab.offset_to_index(0.0), 7)
        self.assertEqual(ab.offset_to_index(-3.5), 0)
        self.assertEqual(ab.offset_to_index(3.5), 14)
        self.assertEqual(ab.index_to_offset(8), 0.5)
        self.assertEqual(ab.index_to_offset("6"), -0.5)
        self.assertEqual(ab.index_to_offset(1.5), 1.5)     # HmIP float in K
        self.assertIsNone(ab.index_to_offset(None))
        self.assertEqual(ab.index_to_offset(0.0, hmip=True), 0.0)    # HmIP 0 K, not index 0
        self.assertEqual(ab.index_to_offset(2, hmip=True), 2.0)
