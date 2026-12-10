"""Learning cycle detection (takt_model.py) and its use in the pump guard."""
import importlib.util
import json
import logging
import math
from pathlib import Path
import random
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "config/optolink-splitter"))
sys.path.insert(0, str(ROOT / "tests"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tm = _load("takt_model", ROOT / "config/optolink-splitter/takt_model.py")
sys.modules["takt_model"] = tm
pg = _load("pump_guard_takt", ROOT / "config/optolink-splitter/pump_guard.py")
tpg = _load("test_pump_guard_helpers", ROOT / "tests/test_pump_guard.py")

CTX = {"soll": 38.0, "ventile": 40.0, "aussen": 4.0, "nachlauf_min": 1.0}


class RlsTest(unittest.TestCase):
    def test_recovers_linear_relation(self):
        rnd = random.Random(1)
        r = tm.RLS(dim=3, lam=1.0, p0=100.0, p_max=1e6)
        for _ in range(400):
            x = [1.0, rnd.uniform(-1, 1), rnd.uniform(-1, 1)]
            r.update(x, 2.0 + 0.5 * x[1] - 1.5 * x[2] + rnd.gauss(0, 0.01))
        for got, want in zip(r.theta, (2.0, 0.5, -1.5)):
            self.assertAlmostEqual(got, want, places=2)
        self.assertLess(r.sigma2(), 0.02)

    def test_covariance_capped_and_symmetric(self):
        r = tm.RLS(dim=3, lam=0.9, p0=1.0, p_max=5.0)
        for _ in range(200):                       # only the first feature is excited
            r.update([1.0, 0.0, 0.0], 1.0)
        for i in range(3):
            self.assertLessEqual(r.P[i][i], 5.0 + 1e-9)
            for j in range(3):
                self.assertAlmostEqual(r.P[i][j], r.P[j][i])

    def test_roundtrip(self):
        m = tm.TaktModell()
        m.lerne(CTX, 40, False, 600, 300)
        m2 = tm.TaktModell()
        m2.load(json.loads(json.dumps(m.to_dict())))
        self.assertEqual(m2.prognose(CTX, 60, True), m.prognose(CTX, 60, True))
        bad = m.to_dict()
        bad["features"] = bad["features"][:-1]
        with self.assertRaises(ValueError):
            m2.load(bad)


class LogitTest(unittest.TestCase):
    def test_learns_probability(self):
        rnd = random.Random(2)
        lg = tm.OnlineLogit(dim=2, lam=1.0, p0=10.0, p_max=1e6)
        for _ in range(2000):
            x1 = rnd.uniform(-1, 1)
            y = 1.0 if rnd.random() < 1 / (1 + math.exp(-3 * x1)) else 0.0
            lg.update([1.0, x1], y)
        self.assertGreater(lg.prob([1.0, 1.0]), 0.85)
        self.assertLess(lg.prob([1.0, -1.0]), 0.15)
        self.assertAlmostEqual(lg.prob([1.0, 0.0]), 0.5, delta=0.1)


class ErkennungTest(unittest.TestCase):
    def test_states(self):
        e = tm.TaktErkennung(takt_starts=4)
        self.assertEqual(e.zustand(0.0)["zustand"], "Kein Heizbetrieb")
        t = 0.0
        for _ in range(2):                     # normal: long burns, 2 starts/h
            e.start(t)
            e.brand(t + 400, 400)
            t += 1800
        self.assertEqual(e.zustand(t)["zustand"], "Ruhig")
        for _ in range(8):                     # start trap: 35 s burns every ~5 min
            e.start(t)
            e.brand(t + 35, 35)
            t += 290
        z = e.zustand(t)
        self.assertEqual(z["zustand"], "Takten")
        self.assertGreaterEqual(z["starts_h"], 8)
        self.assertGreaterEqual(z["kurz_anteil"], 0.5)


def simulate(lerner, periode_fn, n, ctx_fn, rnd):
    """Drive TaktLerner with a synthetic boiler whose cycle depends on the action."""
    t = 0.0
    lerner.heiz_start(t)
    lerner.heiz_aus(t + 300, 300, ctx_fn(0), 20, False)
    t += 300
    for i in range(n):
        ctx = lerner._offen[1]
        stufe, vb = lerner._offen[2], lerner._offen[3]
        pause, burn = periode_fn(ctx, stufe, vb, rnd)
        t += pause
        lerner.heiz_start(t)
        t += burn
        lerner.heiz_aus(t, burn, ctx_fn(i + 1), 20, False)
    return t


class LernerTest(unittest.TestCase):
    def test_bookkeeping_and_discard(self):
        L = tm.TaktLerner()
        L.heiz_start(0.0)
        L.heiz_aus(300.0, 300.0, CTX, 20, False)          # first flame-off: nothing to learn yet
        self.assertEqual(L.gelernt, 0)
        L.heiz_start(900.0)
        L.heiz_aus(1300.0, 400.0, CTX, 20, False)         # pause 600 + burn 400
        self.assertEqual(L.gelernt, 1)
        self.assertEqual(L.letzter, {"pause_s": 600, "brand_s": 400, "stufe": 20, "vorboost": False,
                                     "kurz": False})
        L.verwerfen()                                     # DHW in between
        L.heiz_start(2000.0)
        L.heiz_aus(2035.0, 35.0, CTX, 20, False)
        self.assertEqual(L.gelernt, 1)
        L.heiz_start(2035.0 + tm.PAUSE_MAX_S + 10)        # night shutdown: too long
        L.heiz_aus(2035.0 + tm.PAUSE_MAX_S + 400, 390.0, CTX, 20, False)
        self.assertEqual(L.gelernt, 1)
        self.assertEqual(L.verworfen, 2)

    def test_passive_keeps_fixed_action(self):
        L = tm.TaktLerner()
        L.heiz_start(0.0)
        L.heiz_aus(300.0, 300.0, CTX, 35, True)
        self.assertEqual(L.aktion, (35, True))
        self.assertEqual(len(L.tabelle), len(L.aktionen()))

    def test_controller_finds_best_level_per_context(self):
        """Warm context: high pause level lengthens the cycle; cold: low level is best."""
        rnd = random.Random(3)

        def env(ctx, stufe, vb, rnd):
            warm = ctx["aussen"] > 5
            best = 100 if warm else 20
            per = 1200 * math.exp(-((stufe - best) / 50.0) ** 2) + 250
            per *= math.exp(rnd.gauss(0, 0.1))
            burn = 35 if per < 600 else 0.35 * per
            return per - burn, burn

        L = tm.TaktLerner()
        L.aktiv = True
        L.stufe_max = 100
        ctx_fn = lambda i: dict(CTX, aussen=8.0 if (i // 20) % 2 else 1.0)
        simulate(L, env, 600, ctx_fn, rnd)
        self.assertGreater(L.gelernt, 590)
        L.heiz_aus(1e9, 300, dict(CTX, aussen=8.0), 20, False)
        self.assertEqual(L.empfehlung()["stufe"], 100)
        L.heiz_aus(2e9, 300, dict(CTX, aussen=1.0), 20, False)
        self.assertEqual(L.empfehlung()["stufe"], 20)
        tried = {L.modell.prognose(CTX, s, False)["stufe"] for s in tm.STUFEN}
        self.assertEqual(tried, set(tm.STUFEN))

    def test_small_gain_keeps_normal_level(self):
        """A higher pause level that lengthens the cycle by only ~8 % must not win (10.12.)."""
        rnd = random.Random(5)

        def env(ctx, stufe, vb, rnd):
            per = 900 * (1 + 0.08 * (stufe - 20) / 80) * math.exp(rnd.gauss(0, 0.05))
            return per * 0.7, per * 0.3

        L = tm.TaktLerner()
        L.aktiv = True
        L.stufe_max = 100
        simulate(L, env, 300, lambda i: dict(CTX), rnd)
        L.heiz_aus(1e9, 300, dict(CTX), 20, False)
        self.assertEqual(L.empfehlung()["stufe"], 20)
        self.assertEqual(tm.TaktLerner().stufe_max, 60)

    def test_limits_restrict_actions(self):
        L = tm.TaktLerner()
        L.stufe_min, L.stufe_max = 40, 60
        self.assertEqual(sorted({a[0] for a in L.aktionen()}), [40, 60])
        L.stufe_min, L.stufe_max = 90, 95                 # no grid level inside
        self.assertEqual({a[0] for a in L.aktionen()}, {90})

    def test_live_table_follows_context(self):
        L = tm.TaktLerner()
        self.assertIsNone(L.empfehlung())
        L.aktualisiere({"soll": None})
        self.assertIsNone(L.empfehlung())
        L.aktualisiere(CTX)
        self.assertEqual(L.empfehlung()["stufe"], 20)       # untrained: lowest level (energy)
        self.assertIsNone(L.aktion)

    def test_risk_by_setpoint(self):
        L = tm.TaktLerner()
        L.heiz_start(0.0)
        L.heiz_aus(300.0, 300.0, CTX, 20, False)
        rs = L.risiko_soll()
        self.assertEqual([r["soll"] for r in rs], [34.0, 36.0, 38.0, 40.0, 42.0])


def drive_cycle(g, b, burn_s, pause_s, step=0.1):
    """One heating cycle on the FakeBoiler: sequence, flame, pause."""
    b.gfa = tpg.SEQ_GFA
    tpg.run(g, b, 3, step)
    b.gfa = tpg.FLAME_GFA
    tpg.run(g, b, burn_s, step)
    b.gfa = tpg.IDLE_GFA
    tpg.run(g, b, pause_s, step)


class GuardIntegrationTest(unittest.TestCase):
    def make(self):
        b = tpg.FakeBoiler()
        settings = types.SimpleNamespace(vs1protocol=False, mqtt_topic="openv", mqtt_broker=None)
        g = pg.PumpGuard(settings, logging.getLogger("pg-takt"), b.request, boost_after_start=False)
        g.logic.enabled = True
        g.logic.low = 30
        g.logic.nachlauf_s = 0.0
        return g, b

    def test_outside_temperature_read(self):
        g, b = self.make()
        b.aussen = -3.5
        tpg.run(g, b, 40)
        self.assertEqual(g.logic.aussen, -3.5)
        self.assertIn(pg.READ_AUSSEN, pg.ALLOWED_READS)

    def test_learns_cycles_and_uses_learnt_level(self):
        g, b = self.make()
        tpg.run(g, b, 8)
        for _ in range(3):
            drive_cycle(g, b, 20, 30)
        self.assertEqual(g.logic.takt.gelernt, 2)
        self.assertEqual(g.logic.takt.aktion, (30, False))       # passive: fixed low
        g.logic.takt.aktiv = True
        g.logic.vorboost_k = 0.0          # the fake boiler sits near the learnt start threshold
        drive_cycle(g, b, 20, 1)
        stufe = g.logic.takt.aktion[0]
        self.assertIn(stufe, tm.STUFEN)
        tpg.run(g, b, 10)
        state, reason = g.logic.decide(b.t)
        if stufe < 100:
            self.assertEqual((state, reason), (pg.ABGESENKT, f"Lernstufe {stufe} %"))
            self.assertEqual(b.ram[5], stufe)
        else:
            self.assertEqual((state, reason), (pg.BOOST, "Lernstufe 100"))
            self.assertEqual(b.ram[5], 100)
        self.assertIsNone(g.logic.error)
        for fc, addr, n, data in b.log:
            if fc == 0x04:
                self.assertTrue(all(v in (100, 30, stufe) or v in tm.STUFEN for v in data))

    def test_dhw_cycle_is_not_learnt(self):
        g, b = self.make()
        tpg.run(g, b, 8)
        drive_cycle(g, b, 20, 20)
        b.ww = 1
        tpg.run(g, b, 3)
        b.ww = 0
        tpg.run(g, b, 3)
        drive_cycle(g, b, 20, 20)
        self.assertEqual(g.logic.takt.gelernt, 0)
        drive_cycle(g, b, 20, 20)
        self.assertEqual(g.logic.takt.gelernt, 1)

    def test_guard_off_during_cycle_is_not_learnt(self):
        g, b = self.make()
        tpg.run(g, b, 8)
        drive_cycle(g, b, 20, 5)
        g.logic.enabled = False
        tpg.run(g, b, pg.TAKT_BLOCK_S + 5)
        g.logic.enabled = True
        drive_cycle(g, b, 20, 5)
        self.assertEqual(g.logic.takt.gelernt, 0)

    def test_mqtt_params_ventile_and_model_persistence(self):
        published = []
        client = types.SimpleNamespace(
            publish=lambda topic, payload, retain=False: published.append((topic, payload, retain)),
            subscribe=lambda topics: published.append(("SUB", topics, False)))
        settings = types.SimpleNamespace(vs1protocol=False, mqtt_topic="openv", mqtt_broker=None)
        g = pg.PumpGuard(settings, logging.getLogger("pg-takt"), lambda *a: (0x01, 0, b""),
                         mqtt_factory=lambda: client, boost_after_start=False)
        subs = [t for t, _ in published[0][1]]
        self.assertIn("openv/pump_guard/takt_aktiv/set", subs)
        self.assertIn("openv/pump_guard/ventile/set", subs)
        self.assertIn("openv/pump_guard/takt_modell", subs)
        msg = lambda t, p, r=False: types.SimpleNamespace(topic="openv/pump_guard/" + t, payload=p.encode(),
                                                          retain=r)
        g._on_message(client, None, msg("takt_aktiv/set", "ON"))
        self.assertTrue(g.logic.takt.aktiv)
        self.assertIn(("openv/pump_guard/takt_aktiv/state", "ON", True), published)
        g._on_message(client, None, msg("takt_min/set", "40"))
        g._on_message(client, None, msg("takt_max/set", "200"))      # out of range
        self.assertEqual((g.logic.takt.stufe_min, g.logic.takt.stufe_max), (40, 60))
        g._on_message(client, None, msg("takt_schwelle/set", "5"))
        self.assertEqual(g.logic.takt.erkennung.takt_starts, 5)
        g._on_message(client, None, msg("ventile/set", "37.25"))
        self.assertEqual(g.logic.ventile, 37.2)
        g.set_ventile("37.25", now=0.0)
        self.assertEqual(g.logic.takt_kontext(0.0)["ventile"], 37.2)
        self.assertIsNone(g.logic.takt_kontext(tm.CTX_STALE_S + 10)["ventile"])
        g._on_message(client, None, msg("ventile/set", "unavailable"))
        self.assertIsNone(g.logic.ventile)
        # retained model is restored once
        m = tm.TaktLerner()
        m.heiz_start(0.0)
        m.heiz_aus(300.0, 300.0, CTX, 20, False)
        m.heiz_start(900.0)
        m.heiz_aus(1300.0, 400.0, CTX, 20, False)
        g._on_message(client, None, msg("takt_modell", json.dumps(m.to_dict()), True))
        self.assertEqual(g.logic.takt.gelernt, 1)
        g._on_message(client, None, msg("takt_modell", "{broken", True))   # ignored, no crash
        self.assertEqual(g.logic.takt.gelernt, 1)
        # learning marks the model dirty -> published retained
        g.logic.takt.dirty = True
        g._publish_takt(100.0)
        topics = [p[0] for p in published]
        self.assertIn("openv/pump_guard/takt", topics)
        self.assertIn("openv/pump_guard/takt_modell", topics)
        status = json.loads([p[1] for p in published if p[0] == "openv/pump_guard/takt"][-1])
        for key in ("zustand", "starts_h", "gelernt", "empfehlung_stufe", "taktrisiko", "tabelle"):
            self.assertIn(key, status)

    def test_guard_runs_without_takt_module(self):
        saved = sys.modules.pop("takt_model")
        sys.modules["takt_model"] = None              # import fails
        try:
            pg2 = _load("pump_guard_no_takt", ROOT / "config/optolink-splitter/pump_guard.py")
        finally:
            sys.modules["takt_model"] = saved
        self.assertIsNone(pg2.takt_model)
        b = tpg.FakeBoiler()
        settings = types.SimpleNamespace(vs1protocol=False, mqtt_topic="openv", mqtt_broker=None)
        g = pg2.PumpGuard(settings, logging.getLogger("pg-takt"), b.request, boost_after_start=False)
        g.logic.enabled = True
        tpg.run(g, b, 10)
        self.assertEqual(g.logic.decide(b.t), (pg2.ABGESENKT, "Normalbetrieb"))
        self.assertIsNone(g.logic.error)


if __name__ == "__main__":
    unittest.main()


class SeedToolTest(unittest.TestCase):
    def test_cycles_from_history(self):
        seed = _load("takt_seed", ROOT / "tools/optolink-takt-seed.py")
        flame = [(0, "off")]
        t = 100.0
        for burn, pause in ((400, 900), (35, 250), (35, 250), (500, 1000)):
            flame += [(t, "on"), (t + burn, "off")]
            t += burn + pause
        series = {seed.E_FLAME: flame, seed.E_SOLL: [(0, "38.0")], seed.E_VALVE: [(0, "Richtung Heizen")],
                  seed.E_AUSSEN: [(0, "4.5")], seed.E_LOW: [(0, "20")], seed.E_NACHLAUF: [(0, "1")],
                  seed.E_NACHLAUF_AKTIV: [(0, "on")], seed.E_VORBOOST: [(0, "off")], seed.E_GUARD: [(0, "on")],
                  seed.E_WW: [(0, "off")], "sensor.a_ventil_offnungsgrad": [(0, "30")],
                  "sensor.b_ventil_offnungsgrad": [(0, "unavailable")]}
        cyc = seed.cycles(series, ["sensor.a_ventil_offnungsgrad", "sensor.b_ventil_offnungsgrad"])
        self.assertEqual([(round(p), round(b)) for _, _, _, p, b in cyc], [(900, 35), (250, 35), (250, 500)])
        ctx, stufe, vb, _, _ = cyc[0]
        self.assertEqual((ctx["soll"], ctx["ventile"], ctx["aussen"], ctx["nachlauf_min"], stufe, vb),
                         (38.0, 30.0, 4.5, 1.0, 20, False))
        series[seed.E_WW] = [(0, "off"), (1500, "on"), (1600, "off")]      # DHW in the 2nd cycle
        self.assertEqual(len(seed.cycles(series, [])), 2)
