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
