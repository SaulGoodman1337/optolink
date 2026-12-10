"""Tests for the Heizkurven-Assistent (tools/optolink-heizkurve.py)."""
import datetime as dt
import importlib.util
import json
import os
import tempfile
from pathlib import Path
import unittest

SRC = Path(__file__).resolve().parents[1] / "tools" / "optolink-heizkurve.py"
SPEC = importlib.util.spec_from_file_location("optolink_heizkurve", SRC)
hk = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hk)
CFG = {**hk.DEFAULTS, "_c5": 30.0, "_c6": 50.0}


class FormulaTest(unittest.TestCase):
    def test_self_test(self):
        self.assertEqual(hk.self_test(), 0)

    def test_viessmann_matches_live_sample(self):
        # live 2026-12-10: AT ged. 6.5, RT 22, 0.8/+3 -> Vorlaufsoll 39.3 (Gerät rundet ~0.2 tiefer)
        self.assertAlmostEqual(hk.viessmann_vl(6.5, 22, 0.8, 3), 39.49, delta=0.05)

    def test_niveau_is_parallel_shift(self):
        a = hk.viessmann_vl(0, 21, 1.0, 0)
        b = hk.viessmann_vl(0, 21, 1.0, 4)
        self.assertAlmostEqual(b - a, 4.0)

    def test_demand_zero_above_heizgrenze(self):
        m = {"heizgrenze": 16, "k": 2, "exponent": 1.3}
        self.assertEqual(hk.demand_vl(18, 21, m), 21)
        self.assertGreater(hk.demand_vl(-10, 21, m), hk.demand_vl(0, 21, m))


class LearningTest(unittest.TestCase):
    def setUp(self):
        self.hours = hk.synthetic_hours()

    def test_damping(self):
        self.assertAlmostEqual(hk.fit_damping(self.hours)["tau"], 14, delta=2)

    def test_signature(self):
        sig = hk.energy_signature(hk.daily_gas(self.hours))
        self.assertAlmostEqual(sig["heizgrenze"], 17, delta=1)
        self.assertAlmostEqual(sig["grundlast"], 0.9, delta=0.2)

    def test_steeper_house_gives_steeper_curve(self):
        flat = hk.analyse(hk.synthetic_hours(k=1.6), CFG, {"target": 21.0})["optimum"]
        steep = hk.analyse(hk.synthetic_hours(k=2.8), CFG, {"target": 21.0})["optimum"]
        self.assertGreater(steep["neigung"], flat["neigung"])

    def test_boost_and_kamin_hours_excluded(self):
        hours = [dict(h, kamin=True) for h in self.hours]
        res = hk.analyse(hours, CFG, {"target": 21.0})
        self.assertEqual(res["konfidenz"], "keine")
        self.assertEqual(res["punkte"], [])

    def test_clamped_hours_excluded(self):
        hours = [dict(h, vl=30.0) if h.get("vl") else h for h in self.hours]
        self.assertEqual(hk.analyse(hours, CFG, {"target": 21.0})["punkte"], [])

    def test_no_phase_data_means_no_points(self):
        hours = [dict(h, day=None) for h in self.hours]
        self.assertEqual(hk.analyse(hours, CFG, {"target": 21.0})["konfidenz"], "keine")


class BuildHoursTest(unittest.TestCase):
    def test_hour_aggregation(self):
        t0 = 1_800_000_000 - 1_800_000_000 % 3600
        S = hk.Series
        ent = hk.DEFAULT_ENTITIES
        series = {
            ent["aussen"]: S([(t0 - 10, "4.0"), (t0 + 1800, "6.0")]),
            ent["aussen_gedaempft"]: S([(t0 - 10, "5.0")]),
            ent["raum"]: S([(t0 - 10, "20.5"), (t0 + 3000, "20.9")]),
            ent["vorlaufsoll"]: S([(t0 - 10, "40.0")]),
            ent["raumsoll_aktuell"]: S([(t0 - 10, "21.0")]),
            ent["raumziel"]: S([(t0 - 10, "21")]),
            ent["pumpe"]: S([(t0 - 10, "on"), (t0 + 2700, "off")]),
            ent["phase"]: S([(t0 - 10, "Tag (Normal)")]),
            ent["regelstatus"]: S([(t0 - 10, "Aktiv")]),
            ent["neigung"]: S([(t0 - 10, "0.8")]),
            ent["niveau"]: S([(t0 - 10, "3")]),
            ent["gas"]: S([(t0 - 10, "100.00"), (t0 + 3500, "100.25")]),
        }
        hrs = hk.build_hours(series, ent, t0, t0 + 3600, CFG)
        self.assertEqual(len(hrs), 1)
        h = hrs[0]
        self.assertEqual(h["ta"], 5.0)
        self.assertEqual(h["pump"], 0.75)
        self.assertEqual(h["vl"], 40.0)
        self.assertEqual(h["day"], 1.0)
        self.assertFalse(h["boost"])
        self.assertAlmostEqual(h["gas"], 0.25)
        self.assertEqual((h["ti0"], h["ti1"]), (20.5, 20.9))
        self.assertAlmostEqual(h["rest"], 40.0 - hk.viessmann_vl(5.0, 21.0, 0.8, 3), places=2)

    def test_import_statistics(self):
        ent = hk.DEFAULT_ENTITIES
        t0 = 1_800_000_000 - 1_800_000_000 % 3600
        data = {"result": {
            ent["aussen"]: [{"start": (t0 + i * 3600) * 1000, "mean": 3.0} for i in range(3)],
            ent["gas"]: [{"start": (t0 + i * 3600) * 1000, "sum": 10 + 0.2 * i} for i in range(3)],
        }}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            with open(p, "w") as fh:
                json.dump(data, fh)
            rows = hk.import_statistics(p, ent)
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[0]["gas"])
        self.assertAlmostEqual(rows[1]["gas"], 0.2)
        merged = hk.merge_hours([dict(rows[1], quelle=None, ta=9.0)], rows, 400, t0 + 7200)
        self.assertEqual([r["ta"] for r in merged if r["t"] == t0 + 3600], [9.0])  # Detail gewinnt


class PlanTest(unittest.TestCase):
    def test_warm_front_lowers_niveau(self):
        m = {"heizgrenze": 17, "k": 2.18, "exponent": 1.3}
        now = 1_800_000_000
        fc = [{"t": now + h * 3600, "temp": 10.0} for h in range(48)]
        rows = hk.plan(fc, ta_h0=0.0, tad0=0.0, tau_house=6, tau_fw=14, fw_bias=0, target=21,
                       neigung=0.8, niveau=3, rest=0, model=m, cfg=CFG, tag=set(range(24)), now=now)
        # Haus reagiert schneller als der Kessel: Bedarf sinkt schneller als die Kurve
        self.assertLess(rows[12]["vl_bedarf"] - rows[12]["vl_kurve"], rows[0]["vl_bedarf"] - rows[0]["vl_kurve"])

    def test_day_window_and_gas(self):
        rows = [{"t": i, "tag": i in (2, 3, 4), "vl_kurve": 40, "vl_bedarf": 42, "ta": 0.0} for i in range(30)]
        win = hk.next_day_window(rows)
        self.assertEqual([r["t"] for r in win], [2, 3, 4])
        rec = hk.niveau_empfehlung(rows, 3, CFG)
        self.assertEqual(rec["niveau"], 5)
        sig = {"grundlast": 1.0, "k": 0.3, "heizgrenze": 17}
        self.assertAlmostEqual(hk.gas_prognose(rows, sig), 1.0 + 0.3 * 17)

    def test_day_hours_from_archive(self):
        base = dt.datetime(2026, 12, 1, 0, 0).timestamp()
        hours = [{"t": base + i * 3600, "day": 1.0 if 6 <= (i % 24) < 20 else 0.0} for i in range(24 * 7)]
        self.assertEqual(hk.day_hours(hours), set(range(6, 20)))


TAKT_ATTRS = {"kontext": {"soll": 39.2, "ventile": 40.4, "aussen": 8.2},
              "risiko_soll": [{"p_kurz": 0.504, "soll": 35.2, "starts_h": 4.56},
                              {"p_kurz": 0.37, "soll": 37.2, "starts_h": 3.69},
                              {"p_kurz": 0.254, "soll": 39.2, "starts_h": 2.98},
                              {"p_kurz": 0.165, "soll": 41.2, "starts_h": 2.41},
                              {"p_kurz": 0.103, "soll": 43.2, "starts_h": 1.95}]}


class TaktTest(unittest.TestCase):
    """Taktrisiko aus dem Pumpenwächter (Live-Format vom 10.12.2026)."""

    def setUp(self):
        self.tab = hk.takt_tabelle(TAKT_ATTRS)
        self.soll = hk.takt_soll_jetzt(TAKT_ATTRS)

    def fn(self, d):
        return hk.takt_risiko(self.tab, self.soll + d)

    def test_interpolation(self):
        self.assertAlmostEqual(self.fn(0)["p_kurz"], 0.254)
        self.assertAlmostEqual(self.fn(-1)["p_kurz"], (0.254 + 0.37) / 2)
        self.assertAlmostEqual(self.fn(-6)["p_kurz"], 0.504)  # Randwert
        self.assertTrue(self.fn(-6)["rand"])

    def test_missing_data(self):
        self.assertEqual(hk.takt_tabelle({}), [])
        self.assertIsNone(hk.takt_risiko([], 39.0))
        self.assertIsNone(hk.takt_soll_jetzt({"kontext": {}}))

    def test_auto_blocks_lowering_when_risky(self):
        acfg = {**hk.DEFAULTS["auto"], "max_takt_risiko": 0.3}
        at5 = dt.datetime(2026, 12, 10, 5, 0)
        d = hk.decide_auto(now_local=at5, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=3,
                           opt=None, niv_rec={"niveau": -1}, blockers=[], takt=self.fn)
        self.assertTrue(str(d).startswith("Taktrisiko"), d)  # -1 K -> 31 % > 30 %
        acfg["max_takt_risiko"] = 0.4
        d = hk.decide_auto(now_local=at5, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=3,
                           opt=None, niv_rec={"niveau": -1}, blockers=[], takt=self.fn)
        self.assertEqual(d, ("niveau", 2.0))
        # Anheben ist nie gesperrt, fehlende Takt-Daten sperren nicht
        d = hk.decide_auto(now_local=at5, state={}, acfg={**acfg, "max_takt_risiko": 0.1}, konf="gut",
                           neigung=0.8, niveau=3, opt=None, niv_rec={"niveau": 6}, blockers=[], takt=self.fn)
        self.assertEqual(d, ("niveau", 4.0))
        d = hk.decide_auto(now_local=at5, state={}, acfg=acfg, konf="gut", neigung=0.8, niveau=3,
                           opt=None, niv_rec={"niveau": -1}, blockers=[], takt=lambda _d: None)
        self.assertEqual(d, ("niveau", 2.0))


class ConfigTest(unittest.TestCase):
    def test_example_config_loads(self):
        p = Path(__file__).resolve().parents[1] / "config" / "optolink-splitter" / "heizkurve.example.json"
        cfg = hk.load_config(str(p))
        self.assertEqual(cfg["auto"]["min_konfidenz"], "mittel")
        self.assertIn("aussen", cfg["entities"])

    def test_write_locked_by_default(self):
        p = Path(__file__).resolve().parents[1] / "config" / "optolink-splitter" / "heizkurve.example.json"
        cfg = hk.load_config(str(p))
        self.assertIs(cfg["auto"]["schreiben_erlaubt"], False)
        self.assertFalse(hk.write_allowed(cfg))
        self.assertTrue(hk.write_allowed({"auto": {"schreiben_erlaubt": True}}))
        self.assertFalse(hk.write_allowed({"auto": {"schreiben_erlaubt": "true"}}))  # nur echtes true

    def test_write_coding_refuses_when_locked(self):
        from types import SimpleNamespace
        sent = []
        fake = SimpleNamespace(cfg={"auto": {"schreiben_erlaubt": False}}, base="openv", state={},
                               client=SimpleNamespace(publish=lambda *a, **k: sent.append(a)))
        self.assertFalse(hk.Service.write_coding(fake, "niveau", 1.0))
        self.assertEqual(sent, [])
        self.assertNotIn("schreibzugriffe", fake.state)

    def test_switch_needs_write_availability(self):
        msgs = dict(hk.discovery_messages("openv"))
        sw = msgs["homeassistant/switch/optolink_heizkurve/automatik/config"]
        self.assertEqual(sw["availability_mode"], "all")
        self.assertIn({"topic": "openv/heizkurve/schreiben"}, sw["availability"])
        self.assertNotIn("availability_topic", sw)

    def test_missing_weather_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            with open(p, "w") as fh:
                json.dump({}, fh)
            with self.assertRaises(ValueError):
                hk.load_config(p)


if __name__ == "__main__":
    unittest.main()
