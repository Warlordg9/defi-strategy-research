"""Causal alternative sampling, regime filtering and the FML router's risk gate."""

from dataclasses import dataclass
from math import exp, isfinite, log, log1p, sqrt
from statistics import median

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from run_active_validation import HOUR


@dataclass(frozen=True)
class ActivityBar:
    start: int
    end: int
    price: float
    volume: float
    fees: float
    liquidity: float


def dollar_bars(events, volume_threshold):
    """Overshooting swaps stay intact; a final incomplete bar stays unobserved."""
    if not isfinite(volume_threshold) or volume_threshold <= 0:
        raise ValueError("Invalid dollar bar threshold")
    output = []
    volume = fees = 0.0
    start = None
    for visible_at, group in sorted(events.items()):
        for event in group:
            if start is None:
                start = event.timestamp
            volume += event.volume
            fees += event.fees
            if volume >= volume_threshold:
                output.append(ActivityBar(start, visible_at, event.pool, volume, fees, event.liquidity))
                start = None
                volume = fees = 0.0
    return output


def time_bars(bars):
    return [ActivityBar(b.timestamp - HOUR, b.timestamp, b.pool, b.volume, b.fees, b.liquidity) for b in bars]


def samples_at(bars, signal):
    return [b for b in bars if signal - 72 * HOUR <= b.start and b.end <= signal][-24:]


def features(sample, now, external):
    if len(sample) < 12:
        return None
    hours = max(1.0, (sample[-1].end - sample[0].start) / HOUR)
    returns = [log(b.price / a.price) for a, b in zip(sample, sample[1:])]
    variance = sum(r * r for r in returns)
    fees_per_hour = sum(b.fees * 1e18 / b.liquidity for b in sample) / hours
    turnover_per_hour = sum(b.volume for b in sample) / hours
    return (
        log1p(fees_per_hour),
        log1p(sqrt(variance / hours) * 10_000),
        sum(returns) / max(sqrt(variance), .00001),
        log1p(turnover_per_hour / 100_000),
        10_000 * log(sample[-1].price / external),
        (now - sample[-1].end) / HOUR,
    )


@dataclass(frozen=True)
class RegimeFilter:
    quiet_sigma: float
    stress_sigma: float
    stay: float = .95

    @classmethod
    def fit(cls, series):
        values = sorted(abs(r) for r in series)
        if len(values) < 24:
            raise ValueError("Insufficient calibration returns")
        quiet = max(float(np.quantile(values, .35)), .0001)
        stress = max(float(np.quantile(values, .80)), quiet * 1.25)
        return cls(quiet, stress)

    def update(self, probability, observation):
        prior = (1 - self.stay) + (2 * self.stay - 1) * probability
        quiet = log(1 - prior) - log(self.quiet_sigma) - .5 * (observation / self.quiet_sigma) ** 2
        stress = log(prior) - log(self.stress_sigma) - .5 * (observation / self.stress_sigma) ** 2
        hi = max(quiet, stress)
        return exp(stress - hi) / (exp(quiet - hi) + exp(stress - hi))

    def tape(self, bars):
        probability = .5
        result = {bars[0].timestamp: probability}
        for before, after in zip(bars, bars[1:]):
            probability = self.update(probability, log(after.reference / before.reference))
            result[after.timestamp] = probability
        return result


MODEL_SPEC = {"ridge_hour": ("hour", False), "ridge_event": ("event", False),
              "ridge_regime": ("regime", False), "boost": ("regime", True)}
ENSEMBLE = ("ridge_hour", "ridge_regime", "boost")


def matured(rows, test_start):
    return [r for r in rows if r["end"] <= test_start and r["start"] < test_start]


def overlap_weights(rows):
    coverage = {}
    for row in rows:
        for t in range(row["start"] + HOUR, row["end"] + HOUR, HOUR):
            coverage[t] = coverage.get(t, 0) + 1
    return np.array([sum(1 / coverage[t] for t in range(r["start"] + HOUR, r["end"] + HOUR, HOUR))
                     / ((r["end"] - r["start"]) / HOUR) for r in rows])


def train_models(rows):
    models = {}
    for name, (feature_key, boosting) in MODEL_SPEC.items():
        valid = [r for r in rows if r[feature_key] is not None]
        if len(valid) < 12:
            continue
        x = np.asarray([r[feature_key] for r in valid])
        weight = overlap_weights(valid)
        pair = []
        for label in ("base", "stress"):
            y = np.asarray([r[label] for r in valid])
            if boosting:
                model = HistGradientBoostingRegressor(max_iter=24, max_leaf_nodes=3, min_samples_leaf=8,
                                                      l2_regularization=1.0, early_stopping=False, random_state=31)
                model.fit(x, y, sample_weight=weight)
            else:
                model = make_pipeline(StandardScaler(), Ridge(alpha=12.0))
                model.fit(x, y, ridge__sample_weight=weight)
            pair.append(model)
        spread = np.maximum(np.std(x, axis=0), np.array([.1] * (x.shape[1] - 3) + [2., .5, .15])
                            if feature_key == "regime" else np.array([.1, .1, .1, .1, 2., .5]))
        models[name] = (pair, np.mean(x, axis=0), spread)
    return models


def predict(models, row):
    output = {}
    for key, (pair, center, spread) in models.items():
        x = row[MODEL_SPEC[key][0]]
        if x is None:
            continue
        outcome = [float(m.predict([x])[0]) for m in pair]
        output[key] = {"base": outcome[0], "stress": outcome[1],
                       "in_support": bool(np.all(np.abs(np.asarray(x) - center) <= 4 * spread))}
    return output


def lp_candidate(scores, quote_gap_bps, event_age, *, min_edge=2.0):
    if any(key not in scores for key in ENSEMBLE) or event_age is None:
        return {"route": "lp", "reason": "missing_features"}
    base = median(scores[key]["base"] for key in ENSEMBLE)
    stress = median(scores[key]["stress"] for key in ENSEMBLE)
    checks = ((event_age > 6, "stale_events"), (abs(quote_gap_bps) > 100, "quote_gap"),
              (not all(scores[key]["in_support"] for key in ENSEMBLE), "outside_training_support"),
              (base <= min_edge, "below_base_hurdle"), (stress <= 0, "below_stress_hurdle"))
    reason = next((name for fails, name in checks if fails), "eligible")
    return {"route": "lp", "base": base, "stress": stress, "reason": reason}


def route_decision(candidates):
    admitted = [c for c in candidates if c["reason"] == "eligible"
                and isfinite(c["stress"]) and isfinite(c["base"])]
    if not admitted:
        return {"route": "reserve", "reason": "no_candidate_above_hurdles"}
    best = max(admitted, key=lambda proposal: (proposal["stress"], proposal["base"], proposal["route"]))
    return {"route": best["route"], "reason": "highest_stressed_edge"}
