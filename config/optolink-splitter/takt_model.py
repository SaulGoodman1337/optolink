"""Learning burner-cycle (Takt) detection for the WB2A pump guard.

Pure Python (no numpy), no I/O. Used by pump_guard.py; a missing or broken
module only disables the learning part, never the guard itself.

Background (HA history 30.11.-10.12.2026, 383 heating cycles):
  * Two regimes. "Start trap": the burner goes off during its start phase
    (~35 s, modulation ~55 %, boiler soll-2.5 K -> soll+10 K) and restarts
    right after the 4-min minimum pause (GWG65) -> ~12 starts/h. 43 % of all
    heating cycles. "Normal": start survives, ~33 % for 5-10 min, pause
    12-18 min -> ~2.5 starts/h.
  * The mean pump speed of a pause is NOT a usable feature: a short pause is
    mostly the fixed Nachlauf at 100 %, so it is endogenous. The model uses
    the commanded pause level (the action) instead.
  * The pump level in the pause was constant (20 %) in that period, so its
    effect cannot be read from history; the learner has to try levels
    (exploration). Earlier A/B (25.11.2026, start-trap regime): 100 % during
    the whole pause -> pause 516 s vs 435 s.

Parts:
  TaktErkennung  measured detection (starts/h, share of short burns) -> state
  TaktModell     online models on features phi(context, action):
                   RLS (forgetting) on ln(cycle period)  -> controller
                   online logistic regression P(next burn short) -> risk
  TaktLerner     glue for the guard: cycle bookkeeping, action choice (UCB)

A "cycle" for learning starts at a heating flame-off (the moment the action
for the coming pause is chosen) and ends at the next heating flame-off:
period = pause + next burn. Cycles with DHW, valve not on heating, a pause
longer than PAUSE_MAX_S (night shutdown) or missing data are discarded.
"""
from __future__ import annotations

import math

MODEL_VERSION = 1

KURZ_S = 120.0              # a heating burn shorter than this is a "short burn" (start trap)
PAUSE_MAX_S = 3 * 3600.0    # longer pauses (night shutdown, summer) are not cycles
BURN_MAX_S = 6 * 3600.0
STUFEN = (20, 40, 60, 80, 100)   # candidate pause pump levels (%)
ENERGIE = 0.15                   # score penalty (ln period) for 20 -> 100 % pause level
CTX_STALE_S = 1800.0
SIGMA_PRIOR_W = 5.0        # valve context older than this counts as unknown

# feature scaling (centre, scale): values seen 30.11.-10.12.2026
SOLL_C, SOLL_S = 38.0, 4.0
VENT_C, VENT_S = 40.0, 30.0
AUSSEN_C, AUSSEN_S = 4.0, 5.0
# The action is centred at the reference level (lowest level, no Vorboost): all action
# terms are 0 there. History only knows that level, so without this the intercept and the
# level terms are collinear and untried levels get arbitrary predictions. With it, an
# untried level is predicted like the known one until data says otherwise.
STUFE_C, STUFE_S = 20.0, 80.0
NACHLAUF_C, NACHLAUF_S = 1.0, 3.0

FEATURES = ("1", "soll", "ventile", "aussen", "nachlauf", "stufe", "stufe2", "vorboost",
            "stufe*soll", "stufe*ventile", "stufe*aussen", "vorboost*soll", "vorboost*aussen")
DIM = len(FEATURES)
# prior variance per coefficient (ln units): the intercept takes the level freely, context
# terms are moderately free, action terms start near "no effect" (+-1 = factor 2.7)
P0 = [100.0, 4.0, 4.0, 4.0, 4.0] + [1.0] * (DIM - 5)


def features(ctx, stufe, vorboost):
    """phi(context, action). ctx: dict soll, ventile (None = unknown), aussen, nachlauf_min."""
    s = ((ctx.get("soll") or SOLL_C) - SOLL_C) / SOLL_S
    v = 0.0 if ctx.get("ventile") is None else (ctx["ventile"] - VENT_C) / VENT_S
    a = ((ctx.get("aussen") if ctx.get("aussen") is not None else AUSSEN_C) - AUSSEN_C) / AUSSEN_S
    n = (min(float(ctx.get("nachlauf_min") or 0.0), 30.0) - NACHLAUF_C) / NACHLAUF_S
    lv = (float(stufe) - STUFE_C) / STUFE_S
    b = 1.0 if vorboost else 0.0
    return [1.0, s, v, a, n, lv, lv * lv, b, lv * s, lv * v, lv * a, b * s, b * a]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _matvec(m, v):
    return [_dot(row, v) for row in m]


class RLS:
    """Recursive least squares with exponential forgetting and a covariance cap.

    Bayesian reading: theta ~ N(theta_hat, sigma2 * P). `lam` < 1 forgets old
    cycles (~1/(1-lam) cycles memory) so the model follows season and changes
    in the house; P is capped so it cannot blow up in directions that are not
    excited (e.g. a pump level that is never tried any more).
    """

    def __init__(self, dim=DIM, lam=0.998, p0=None, p_max=100.0):
        p0 = P0 if p0 is None and dim == DIM else (p0 if p0 is not None else 4.0)
        self.dim, self.lam, self.p_max = dim, lam, p_max
        self.p0 = list(p0) if isinstance(p0, (list, tuple)) else [float(p0)] * dim
        self.theta = [0.0] * dim
        self.P = [[self.p0[i] if i == j else 0.0 for j in range(dim)] for i in range(dim)]
        self.n = 0
        self.sse = 0.0          # exponentially weighted squared residuals (prior residual)
        self.w = 0.0

    def predict(self, x):
        return _dot(self.theta, x)

    def sigma2(self):
        """Residual variance (a-priori errors), with a weak prior: sd 0.5 in ln units
        (about +-65 % of the period) worth SIGMA_PRIOR_W cycles."""
        return (self.sse + SIGMA_PRIOR_W * 0.25) / (self.w + SIGMA_PRIOR_W)

    def spread(self, x):
        """sqrt(x' P x): relative uncertainty of the prediction at x."""
        return math.sqrt(max(0.0, _dot(x, _matvec(self.P, x))))

    def update(self, x, y):
        Px = _matvec(self.P, x)
        denom = self.lam + _dot(x, Px)
        k = [v / denom for v in Px]
        err = y - self.predict(x)
        self.theta = [t + ki * err for t, ki in zip(self.theta, k)]
        self.P = [[(self.P[i][j] - k[i] * Px[j]) / self.lam for j in range(self.dim)]
                  for i in range(self.dim)]
        for i in range(self.dim):                    # symmetric + capped diagonal
            for j in range(i + 1, self.dim):
                m = 0.5 * (self.P[i][j] + self.P[j][i])
                self.P[i][j] = self.P[j][i] = m
            cap = max(self.p_max if i == 0 else 0.0, self.p0[i])   # never above its prior
            if self.P[i][i] > cap:
                f = math.sqrt(cap / self.P[i][i])
                for j in range(self.dim):
                    self.P[i][j] *= f
                    self.P[j][i] *= f
        self.sse = self.lam * self.sse + err * err
        self.w = self.lam * self.w + 1.0
        self.n += 1
        return err

    def to_dict(self):
        return {"theta": [round(t, 6) for t in self.theta],
                "P": [[round(v, 6) for v in row] for row in self.P],
                "n": self.n, "sse": round(self.sse, 6), "w": round(self.w, 6)}

    def load(self, d):
        if len(d.get("theta", [])) != self.dim or len(d.get("P", [])) != self.dim:
            raise ValueError("dimension mismatch")
        self.theta = [float(t) for t in d["theta"]]
        self.P = [[float(v) for v in row] for row in d["P"]]
        self.n, self.sse, self.w = int(d.get("n", 0)), float(d.get("sse", 0.0)), float(d.get("w", 0.0))


class OnlineLogit:
    """Online Bayesian logistic regression (extended Kalman filter update)."""

    def __init__(self, dim=DIM, lam=0.998, p0=None, p_max=100.0):
        self.rls = RLS(dim, lam, p0, p_max)     # reuse storage of theta/P

    @staticmethod
    def _sig(z):
        z = max(-30.0, min(30.0, z))
        return 1.0 / (1.0 + math.exp(-z))

    def prob(self, x):
        return self._sig(self.rls.predict(x))

    def update(self, x, y):
        r = self.rls
        p = self.prob(x)
        w = max(p * (1.0 - p), 1e-3)
        Px = _matvec(r.P, x)
        denom = r.lam + w * _dot(x, Px)
        r.theta = [t + pxi * (y - p) / denom for t, pxi in zip(r.theta, Px)]
        r.P = [[(r.P[i][j] - w * Px[i] * Px[j] / denom) / r.lam for j in range(r.dim)]
               for i in range(r.dim)]
        for i in range(r.dim):
            cap = max(r.p_max if i == 0 else 0.0, r.p0[i])
            if r.P[i][i] > cap:
                f = math.sqrt(cap / r.P[i][i])
                for j in range(r.dim):
                    r.P[i][j] *= f
                    r.P[j][i] *= f
        r.n += 1
        return y - p

    def to_dict(self):
        return self.rls.to_dict()

    def load(self, d):
        self.rls.load(d)


class TaktModell:
    """ln(period) regression + P(short burn) classifier on phi(context, action)."""

    def __init__(self):
        self.periode = RLS()
        self.kurz = OnlineLogit()

    @property
    def n(self):
        return self.periode.n

    def lerne(self, ctx, stufe, vorboost, pause_s, burn_s):
        x = features(ctx, stufe, vorboost)
        self.periode.update(x, math.log(max(30.0, pause_s + burn_s)))
        self.kurz.update(x, 1.0 if burn_s < KURZ_S else 0.0)

    def prognose(self, ctx, stufe, vorboost):
        x = features(ctx, stufe, vorboost)
        lp = self.periode.predict(x)
        per = math.exp(max(math.log(60.0), min(math.log(6 * 3600.0), lp)))
        return {"stufe": int(stufe), "vorboost": bool(vorboost),
                "periode_s": round(per), "starts_h": round(3600.0 / per, 2),
                "p_kurz": round(self.kurz.prob(x), 3),
                "unsicherheit": round(math.sqrt(self.periode.sigma2()) * self.periode.spread(x), 3)}

    def waehle(self, ctx, aktionen, alpha=1.0, energie=ENERGIE):
        """Upper-confidence choice among (stufe, vorboost) actions.

        score = predicted ln(period) + alpha * sigma * sqrt(phi' P phi)
                - energie * (stufe - 20) / 80   (prefers less pumping on a tie)
        Returns (best action, list of predictions incl. score).
        """
        sig = math.sqrt(self.periode.sigma2())
        out = []
        for stufe, vb in aktionen:
            x = features(ctx, stufe, vb)
            score = (self.periode.predict(x) + alpha * sig * self.periode.spread(x)
                     - energie * (stufe - STUFEN[0]) / (STUFEN[-1] - STUFEN[0]))
            p = self.prognose(ctx, stufe, vb)
            p["score"] = round(score, 4)
            out.append(p)
        best = max(out, key=lambda p: p["score"])
        return (best["stufe"], best["vorboost"]), out

    def to_dict(self):
        return {"version": MODEL_VERSION, "features": list(FEATURES),
                "periode": self.periode.to_dict(), "kurz": self.kurz.to_dict()}

    def load(self, d):
        if d.get("version") != MODEL_VERSION or list(d.get("features", [])) != list(FEATURES):
            raise ValueError("model version/features differ")
        self.periode.load(d["periode"])
        self.kurz.load(d["kurz"])


class TaktErkennung:
    """Measured detection from the heating burns of the last hour."""

    FENSTER_S = 3600.0

    def __init__(self, takt_starts=4, kurz_anteil=0.5):
        self.takt_starts = takt_starts
        self.kurz_anteil = kurz_anteil
        self.starts = []          # monotonic times of heating burner starts
        self.burns = []           # (time, duration) of the last heating burns

    def start(self, t):
        self.starts.append(t)
        self.starts = [s for s in self.starts if t - s <= self.FENSTER_S]

    def brand(self, t, dauer):
        self.burns = (self.burns + [(t, dauer)])[-10:]

    def zustand(self, now):
        starts = [s for s in self.starts if now - s <= self.FENSTER_S]
        recent = [d for t, d in self.burns if now - t <= 2 * self.FENSTER_S]
        anteil = (sum(1 for d in recent if d < KURZ_S) / len(recent)) if recent else None
        if not starts and not recent:
            z = "Kein Heizbetrieb"
        elif len(starts) >= self.takt_starts and (anteil or 0) >= self.kurz_anteil:
            z = "Takten"
        elif len(starts) >= max(3, self.takt_starts - 1) or (anteil or 0) >= 0.3:
            z = "Grenzbereich"
        else:
            z = "Ruhig"
        return {"zustand": z, "starts_h": len(starts),
                "kurz_anteil": None if anteil is None else round(anteil, 2),
                "brenndauer_median_s": (round(sorted(recent)[len(recent) // 2]) if recent else None)}


class TaktLerner:
    """Cycle bookkeeping + action choice for the pump guard.

    The guard calls `heiz_start(t)` at every burner start with the valve on
    heating and no DHW, `heiz_aus(t, dauer, ctx)` at the matching flame-off,
    and `verwerfen()` whenever the cycle is not a clean heating cycle (DHW,
    valve, guard off, link gap). `aktion` is the (stufe, vorboost) chosen for
    the current pause.
    """

    def __init__(self):
        self.modell = TaktModell()
        self.erkennung = TaktErkennung()
        self.aktiv = False            # controller on: the action replaces low/vorboost
        # 10.12.2026: with 20..100 and a tiny energy term the controller sat at
        # 100 % in nearly every pause (the pump then ran at 100 % all evening).
        # Default ceiling 60 %, and a higher level must pay for itself: 100 %
        # needs a ~16 % longer cycle than 20 % (ln 1.16 = 0.15), 60 % about 8 %.
        self.stufe_min, self.stufe_max = STUFEN[0], 60
        self.alpha = 1.0
        self.energie = ENERGIE
        self.aktion = None            # (stufe, vorboost) for the running pause
        self.tabelle = []             # last predictions per action (HA attribute)
        self.ctx = {}                 # context of the last choice
        self._offen = None            # (t_off, ctx, stufe, vorboost) waiting for the next burn
        self._start_t = None
        self.gelernt = 0
        self.verworfen = 0
        self.letzter = None           # last learnt cycle (diagnosis)
        self.dirty = False            # model changed since the last save

    def aktionen(self, fallback_vorboost=False):
        lo, hi = sorted((int(self.stufe_min), int(self.stufe_max)))
        stufen = [s for s in STUFEN if lo <= s <= hi] or [max(STUFEN[0], min(STUFEN[-1], lo))]
        return [(s, vb) for s in stufen for vb in (False, True)]

    def heiz_start(self, t):
        self._start_t = t
        self.erkennung.start(t)

    def heiz_aus(self, t, dauer, ctx, stufe_fix, vorboost_fix):
        """Heating flame-off: close the open cycle, then choose the next action."""
        self.erkennung.brand(t, dauer)
        if self._offen is not None:
            t0, c0, st, vb = self._offen
            pause = (self._start_t if self._start_t is not None else t) - t0
            if 0 < pause <= PAUSE_MAX_S and 0 < dauer <= BURN_MAX_S and self._start_t is not None \
                    and self._start_t > t0:
                self.modell.lerne(c0, st, vb, pause, dauer)
                self.gelernt += 1
                self.dirty = True
                self.letzter = {"pause_s": round(pause), "brand_s": round(dauer), "stufe": st,
                                "vorboost": vb, "kurz": dauer < KURZ_S}
            else:
                self.verworfen += 1
        # table without exploration bonus = what the model believes (HA, recommendation)
        _, self.tabelle = self.modell.waehle(ctx, self.aktionen(), 0.0, self.energie)
        self.ctx = dict(ctx)
        if self.aktiv:
            self.aktion, _ = self.modell.waehle(ctx, self.aktionen(), self.alpha, self.energie)
        else:
            self.aktion = (int(stufe_fix), bool(vorboost_fix))
        self._offen = (t, dict(ctx), self.aktion[0], self.aktion[1])
        self._start_t = None

    def aktualisiere(self, ctx):
        """Refresh the prediction table for the live context (without exploration); the
        action of the running pause is not changed."""
        if ctx.get("soll") is None:
            return
        self.ctx = dict(ctx)
        _, self.tabelle = self.modell.waehle(ctx, self.aktionen(), 0.0, self.energie)

    def verwerfen(self):
        if self._offen is not None:
            self.verworfen += 1
        self._offen = None
        self._start_t = None

    def empfehlung(self):
        """Best action without exploration (what the model believes now)."""
        if not self.tabelle:
            return None
        best = max(self.tabelle, key=lambda p: p["score"])
        return {"stufe": best["stufe"], "vorboost": best["vorboost"], "starts_h": best["starts_h"],
                "p_kurz": best["p_kurz"]}

    def risiko_soll(self, offsets=(-4, -2, 0, 2, 4)):
        """Predicted starts/h and P(short burn) for other boiler setpoints in the current
        context with the recommended action (for the heating-curve service)."""
        emp = self.empfehlung()
        if emp is None or self.ctx.get("soll") is None:
            return []
        out = []
        for d in offsets:
            c = dict(self.ctx, soll=self.ctx["soll"] + d)
            p = self.modell.prognose(c, emp["stufe"], emp["vorboost"])
            out.append({"soll": round(c["soll"], 1), "starts_h": p["starts_h"], "p_kurz": p["p_kurz"]})
        return out

    def to_dict(self):
        return {"modell": self.modell.to_dict(), "gelernt": self.gelernt, "verworfen": self.verworfen}

    def load(self, d):
        self.modell.load(d["modell"])
        self.gelernt = int(d.get("gelernt", 0))
        self.verworfen = int(d.get("verworfen", 0))
