"""Replay a cost-aware multi-route decision policy on sealed five-day windows."""

import argparse
import json
from datetime import datetime, timezone
from importlib.metadata import version
from itertools import product
from math import ceil, isclose, log
from pathlib import Path
from statistics import mean, median
from random import Random

from threadpoolctl import threadpool_limits

from analyze_review import carry, opening_yield, rate_series
from backtest_geometry import load_history
from collect_fml_inputs import HOLDOUT
from collect_stress_inputs import anchor
from fml_signals import (
    MODEL_SPEC, RegimeFilter, dollar_bars, features, lp_candidate, matured, predict,
    route_decision, samples_at, time_bars, train_models,
)
from run_active_validation import FOLD, HOUR, load_events, lp_fee_tape, protocol_fraction, replay, sha256
from stress_test_strategies import (
    CAPITAL, FUTURE_COST, HEDGE, MAINTENANCE, SLEEVE, SPOT_COST, derivative_trade, funding_hourly,
)


TRAIN = ("2025-03", "2025-04", "2025-05")
CONTROLS = ("old_filter", "fixed_lp", "reserve", *MODEL_SPEC, "router")
DAY = 24 * HOUR
FEES = {"base": (1.0, "primary"), "stress": (.7, "double_cost")}
CROSS_SIZE = 600


def read(path):
    return json.loads(path.read_text())


class Tape:
    def __init__(self, path, proof):
        meta = read(path / "history_manifest.json")
        for filename, key in (("history.csv", "normalized_sha256"), ("swap_events.csv", "event_sha256")):
            if sha256(path / filename) != meta[key]:
                raise ValueError(f"Unverified LP {filename} from {path}")
        self.info = {"history_sha256": meta["normalized_sha256"], "swap_sha256": meta["event_sha256"],
                     "swaps": meta["swap_logs"], "protocol_proof": proof}
        bars = load_history(path / "history.csv")
        events = load_events(path / "swap_events.csv", bars)
        if proof["changes"]:
            from v4_fees import apply_schedule
            bars, events = apply_schedule(meta, proof, bars, events, path / "swap_events.csv")
            fraction = 1.0
        else:
            fraction = protocol_fraction(meta, proof)
        self.tapes = {k: lp_fee_tape(bars, events, fraction * v[0]) for k, v in FEES.items()}
        self.bars = self.tapes["base"][0]
        self.index = {bar.timestamp: i for i, bar in enumerate(bars)}
        self.spot = {bar.timestamp: bar.reference for bar in bars}
        self.hourly = time_bars(self.bars)

    def prepare(self, threshold, regime):
        self.events = dollar_bars(self.tapes["base"][1], threshold)
        self.regimes = regime.tape(self.bars)

    def at(self, stamp):
        i = self.index[stamp]
        hour = features(samples_at(self.hourly, stamp), stamp, self.spot[stamp])
        event = features(samples_at(self.events, stamp), stamp, self.spot[stamp])
        return {"start": stamp, "end": stamp + FOLD * HOUR, "i": i + 1,
                "hour": hour, "event": event, "regime": (*event, self.regimes[stamp]) if event is not None else None,
                "event_age": event[-1] if event is not None else None,
                "quote_gap_bps": 10_000 * log(self.bars[i].pool / self.spot[stamp])}

    def position(self, i, start_rate, case, *, wait):
        stats, rows = replay(*self.tapes[case], i, i + FOLD, "fixed_balanced", FEES[case][1], min_outside_hours=wait)
        if len(rows) != FOLD or stats["pnl_usdc"] is None:
            raise ValueError("Incomplete marked LP window")
        opened = stats["executed"]["open"] > 0
        edge = stats["pnl_usdc"] - carry(SLEEVE, start_rate, FOLD) if opened else 0.0
        return {"excess": edge, "entered": opened, "turnover": stats["turnover_usdc"],
                "resets": stats["resets"], "drawdown_pct": stats["sleeve_drawdown_pct"]}

    def old_signal(self, i, rate):
        bars, events = self.tapes["base"]
        daily = [replay(bars, events, i - d * 24, i - (d - 1) * 24, "passive", "primary")[0] for d in (3, 2, 1)]
        fee = mean(x["fees_usdc"] for x in daily)
        inventory = min(0.0, mean(x["inventory_revaluation_usdc"] for x in daily))
        execution = max(0.0, -mean(x["execution_mark_effect_usdc"] for x in daily))
        return 5 * (fee + inventory) - execution - carry(SLEEVE, rate, FOLD)


def calibration_data(tapes):
    threshold = median(b.volume for t in tapes.values() for b in t.bars if b.volume > 0)
    returns = [log(b.reference / a.reference) for t in tapes.values() for a, b in zip(t.bars, t.bars[1:])]
    return threshold, RegimeFilter.fit(returns)


def label_rows(tapes, yields, threshold, regime):
    result = []
    for month, tape in tapes.items():
        tape.prepare(threshold, regime)
        for offset in range(21):
            stamp = anchor(month) + offset * DAY
            row = tape.at(stamp)
            rate = opening_yield(*yields, stamp)[1]
            for case in FEES:
                row[case] = tape.position(row["i"], rate, case, wait=24)["excess"]
            result.append(row)
    return result


class Venue:
    def __init__(self, blob, settlement_hours=8):
        self.marks = dict(blob["marks"])
        self.settlements = blob["funding_ms"]
        self.hourly = funding_hourly(self.settlements)
        self.gap = settlement_hours * HOUR * 1000

    def last_funding(self, at):
        start, end = (at - 72 * HOUR) * 1000, at * 1000
        if at not in self.marks or self.settlements[0][0] > start:
            return None
        observed = [r for t, r in self.settlements if start < t <= end]
        available = max((t for t, _ in self.settlements if t <= end), default=0)
        if not observed or end - available > self.gap + 60_000:
            return None
        return mean(observed) * len(observed) * (FOLD - 1) / 72


def hedge_candidates(a, b, spot, stamp, rate):
    cash = carry(SLEEVE, rate, FOLD - 1)
    first, second = (venue.last_funding(stamp) if venue else None for venue in (a, b))
    choices = []
    if first is None:
        choices.append({"route": "spot_perp", "reason": "missing_spot_or_perp_data"})
    else:
        edge = HEDGE * (first - 2 * (SPOT_COST + FUTURE_COST)) - cash
        stress = HEDGE * (min(first, 0) + max(first, 0) / 2 - 4 * (SPOT_COST + FUTURE_COST) - .005) - cash
        basis = abs(log(a.marks[stamp] / spot[stamp]))
        margin = SLEEVE - HEDGE * (1 + SPOT_COST + FUTURE_COST)
        guard = ((basis > .01, "quote_gap"), (margin <= HEDGE * (.20 + 1.20 * MAINTENANCE), "margin_stress"),
                 (edge <= 2, "below_base_hurdle"), (stress <= 0, "below_stress_hurdle"))
        choices.append({"route": "spot_perp", "base": edge, "stress": stress,
                        "reason": next((reason for blocked, reason in guard if blocked), "eligible")})
    if first is None or second is None:
        choices.append({"route": "perp_perp", "reason": "missing_synchronized_venues"})
    else:
        short, long = (first, second) if first >= second else (second, first)
        edge = CROSS_SIZE * (short - long - 4 * FUTURE_COST) - cash
        stressed_short = min(short, 0) + max(short, 0) / 2
        stressed_long = max(long, 0) + min(long, 0) / 2
        stress = CROSS_SIZE * (stressed_short - stressed_long - 8 * FUTURE_COST - .005) - cash
        gap = abs(log(a.marks[stamp] / b.marks[stamp]))
        guard = ((gap > .01, "quote_gap"),
                 (SLEEVE / 2 - CROSS_SIZE * FUTURE_COST <= CROSS_SIZE * (.20 + 1.20 * MAINTENANCE), "margin_stress"),
                 (edge <= 2, "below_base_hurdle"), (stress <= 0, "below_stress_hurdle"))
        choices.append({"route": "perp_perp", "base": edge, "stress": stress, "short_binance": first >= second,
                        "reason": next((reason for blocked, reason in guard if blocked), "eligible")})
    return choices


def cross_trade(short, long, entry, end, stressed):
    marks_ok = all(t in short.marks and t in long.marks for t in range(entry, end + HOUR, HOUR))
    if not marks_ok:
        return None
    scale = 2 if stressed else 1
    short_open, long_open = short.marks[entry], long.marks[entry]
    quantity = CROSS_SIZE / max(short_open, long_open)
    fee_open = scale * FUTURE_COST * quantity * (short_open + long_open)
    short_funding = long_funding = 0.0
    peak = float(SLEEVE)
    drawdown = 0.0
    stop = end
    breached = False
    for t in range(entry + HOUR, end + HOUR, HOUR):
        short_price, long_price = short.marks[t], long.marks[t]
        short_cash = quantity * short.marks[t - HOUR] * short.hourly.get(t, 0.0)
        long_cash = -quantity * long.marks[t - HOUR] * long.hourly.get(t, 0.0)
        short_funding += short_cash * .5 if stressed and short_cash > 0 else short_cash
        long_funding += long_cash * .5 if stressed and long_cash > 0 else long_cash
        short_margin = SLEEVE / 2 - scale * quantity * FUTURE_COST * short_open
        long_margin = SLEEVE / 2 - scale * quantity * FUTURE_COST * long_open
        short_equity = short_margin + quantity * (short_open - short_price) + short_funding
        long_equity = long_margin + quantity * (long_price - long_open) + long_funding
        equity = short_equity + long_equity
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        if min(short_equity - MAINTENANCE * quantity * short_price,
               long_equity - MAINTENANCE * quantity * long_price) < 0:
            stop, breached = t, True
            break
    adverse = .0025 * (stressed + breached)
    short_close = short.marks[stop] * (1 + adverse)
    long_close = long.marks[stop] * (1 - adverse)
    fee_close = scale * FUTURE_COST * quantity * (short_close + long_close)
    pnl = quantity * (short_open - short_close + long_close - long_open)
    pnl += short_funding + long_funding - fee_open - fee_close
    drawdown = max(drawdown, (peak - SLEEVE - pnl) / peak)
    return {"trade_pnl": pnl, "position_hours": (stop - entry) // HOUR, "sleeve_drawdown_pct": 100 * drawdown,
            "turnover": quantity * (short_open + long_open + short_close + long_close)}


def settled_hedge(route, candidate, a, b, spot, stamp, end, rate, case):
    entry = stamp + HOUR
    if route == "spot_perp":
        params = (2, .5, .005) if case == "stress" else (1, 1, 0)
        outcome = derivative_trade(spot, a.marks, a.hourly, entry, end, *params)
    else:
        short, long = (a, b) if candidate["short_binance"] else (b, a)
        outcome = cross_trade(short, long, entry, end, case == "stress")
    if outcome is None:
        raise ValueError(f"Selected {route} has missing future marks at {stamp}")
    turnover = outcome.get("turnover", 4 * outcome.get("notional", 0.0))
    return {"excess": outcome["trade_pnl"] - carry(SLEEVE, rate, outcome["position_hours"]),
            "entered": True, "turnover": turnover, "resets": 0, "drawdown_pct": outcome["sleeve_drawdown_pct"]}


def reserve():
    return {"excess": 0.0, "entered": False, "turnover": 0.0, "resets": 0, "drawdown_pct": 0.0}


def proposals(tape, row, venues, models, rate):
    scores = predict(models, row)
    candidates = [lp_candidate(scores, row["quote_gap_bps"], row["event_age"])]
    candidates.extend(hedge_candidates(*venues, tape.spot, row["start"], rate))
    return scores, candidates, route_decision(candidates)


def evaluate_window(tape, decision_row, both_venues, models, rate):
    stamp, end, i = (decision_row[k] for k in ("start", "end", "i"))
    scores, candidates, selected = proposals(tape, decision_row, both_venues, models, rate)
    old = tape.old_signal(i, rate)
    choices = {"old_filter": old > 0, "fixed_lp": True, "reserve": False}
    choices.update({k: k in scores and scores[k]["base"] > 0 for k in MODEL_SPEC})
    all_outcomes = {}
    actual_lp = {}
    for case in FEES:
        wait = tape.position(i, rate, case, wait=24)
        actual_lp[case] = wait["excess"]
        results = {k: wait if enter else reserve() for k, enter in choices.items()}
        results["fixed_lp"] = tape.position(i, rate, case, wait=0)
        route = selected["route"]
        if route == "lp":
            results["router"] = wait
        elif route == "reserve":
            results["router"] = reserve()
        else:
            candidate = next(c for c in candidates if c["route"] == route)
            results["router"] = settled_hedge(route, candidate, *both_venues, tape.spot, stamp, end, rate, case)
        all_outcomes[case] = results
    return {"start": stamp, "end": end, "treasury": carry(CAPITAL, rate, FOLD), "old_signal": old,
            "regime_probability": decision_row["regime"][-1] if decision_row["regime"] else None,
            "predictions": scores, "candidates": candidates, "decision": selected,
            "label_lp": actual_lp, "outcomes": all_outcomes}


def grouped_stats(rows, method, case):
    outcomes = [r["outcomes"][case][method] for r in rows]
    pnl = [o["excess"] for o in outcomes]
    return {"windows": len(rows), "entries": sum(o["entered"] for o in outcomes), "excess_mean": mean(pnl),
            "portfolio_pnl_mean": mean(r["treasury"] + o["excess"] for r, o in zip(rows, outcomes, strict=True)),
            "es20": mean(sorted(pnl)[:ceil(len(pnl) / 5)]),
            "positive": sum(v > 0 for v in pnl), "turnover": sum(o["turnover"] for o in outcomes),
            "max_sleeve_drawdown_pct": max(o["drawdown_pct"] for o in outcomes),
            "resets": sum(o["resets"] for o in outcomes)}


def inference(blocks):
    rng = Random(31)
    null = [mean(s * b for s, b in zip(signs, blocks, strict=True)) for signs in product((-1, 1), repeat=len(blocks))]
    diff = mean(blocks)
    archive = sorted(mean(rng.choices(blocks, k=len(blocks))) for _ in range(6000))
    return {"mean": diff, "bootstrap_95": [archive[150], archive[-151]],
            "sign_flip_p_one_sided": sum(x >= diff - 1e-12 for x in null) / len(null)}


def score_windows(rows):
    summary = {k: {c: grouped_stats(rows, k, c) for c in FEES} for k in CONTROLS}
    monthly = {}
    for month in sorted({r["month"] for r in rows}):
        month_rows = [r for r in rows if r["month"] == month]
        monthly[month] = {k: grouped_stats(month_rows, k, "base")["excess_mean"] for k in CONTROLS}
    forecasts = {}
    for k in MODEL_SPEC:
        pairs = [(r["predictions"][k]["base"], r["label_lp"]["base"]) for r in rows if k in r["predictions"]]
        forecasts[k] = {"n": len(pairs), "MAE": mean(abs(x - y) for x, y in pairs),
                        "zero_MAE_on_same_windows": mean(abs(y) for _, y in pairs)} if pairs else {"n": 0}
    paired = [month["router"] - month["old_filter"] for month in monthly.values()]
    robust = [grouped_stats([r for r in rows if r["month"] == m], "router", "base")["excess_mean"] for m in monthly]
    relative, absolute = inference(paired), inference(robust)
    gate = {"material_gain_vs_old": relative["mean"] >= 2.0,
            "paired_interval_above_zero": relative["bootstrap_95"][0] > 0,
            "conditional_sign_flip_below_5pct": relative["sign_flip_p_one_sided"] < .05,
            "positive_excess_vs_treasury": absolute["mean"] > 0,
            "positive_stressed_excess": summary["router"]["stress"]["excess_mean"] > 0,
            "historical_entries": summary["router"]["base"]["entries"] > 0}
    return {"metrics": summary, "monthly_excess": monthly, "forecast": forecasts,
            "router_vs_old": relative, "router_vs_treasury": absolute, "acceptance": gate}


def selfcheck():
    from geometry_market import Bar
    swaps = {HOUR: [Bar(1, 2000, 2000, 0, 4, .012, 1e18), Bar(2, 2001, 2001, 0, 8, .024, 1e18)],
             2 * HOUR: [Bar(HOUR + 1, 1999, 1999, 0, 11, .033, 1e18)]}
    full = dollar_bars(swaps, 10)
    assert dollar_bars({HOUR: swaps[HOUR]}, 10) == [b for b in full if b.end <= HOUR]
    assert full[0].volume == 12 and full[0].price == 2001
    quotes = [Bar(i * HOUR, 2000 + i, 2000, 0, 0, 0, 1e18) for i in range(1, 15)]
    filter_ = RegimeFilter(.0004, .002)
    assert all(filter_.tape(quotes)[t] == p for t, p in filter_.tape(quotes[:8]).items())
    assert filter_.update(.5, .05) > filter_.update(.5, 0)
    assert matured([{"start": 2, "end": 7}, {"start": 4, "end": 8}], 7) == [{"start": 2, "end": 7}]
    book = {name: {"base": 3, "stress": 1, "in_support": True} for name in MODEL_SPEC}
    assert lp_candidate(book, 0, 7)["reason"] == "stale_events"
    assert lp_candidate(book, 101, 0)["reason"] == "quote_gap"
    assert route_decision([lp_candidate(book, 0, 0)])["route"] == "lp"
    assert route_decision([lp_candidate(book, 0, 8)])["route"] == "reserve"
    assert route_decision([lp_candidate(book, 0, 0), {"route": "perp_perp", "base": 2, "stress": 1.5,
                                                     "reason": "eligible"}])["route"] == "perp_perp"
    marks = [[i * HOUR, 2000] for i in range(10)]
    funding = [[i * HOUR * 1000, .0] for i in range(10)]
    venue = Venue({"marks": marks, "funding_ms": funding})
    assert isclose(cross_trade(venue, venue, HOUR, 7 * HOUR, False)["trade_pnl"], -1.8)
    print("Causal prefixes, purged labels, quote veto, abstention, multi-route choice and hedge reconciliation passed")


def walk_forward(train, rates):
    diagnostics = []
    for boundary in range(1, len(TRAIN)):
        calibration = {m: train[m] for m in TRAIN[:boundary]}
        threshold, regime = calibration_data(calibration)
        validation = TRAIN[boundary]
        tape = train[validation]
        first_feature = anchor(validation) - 72 * HOUR
        rows = matured(label_rows(calibration, rates, threshold, regime), first_feature)
        models = train_models(rows)
        tape.prepare(threshold, regime)
        diagnostics.append({"month": validation, "train_labels": len(rows),
                            "max_train_label_end": max(r["end"] for r in rows), "test_feature_start": first_feature,
                            "scores": score_windows([{"month": validation, **evaluate_window(tape, tape.at(stamp),
                                                      (None, None), models, opening_yield(*rates, stamp)[1])}
                                                     for stamp in (anchor(validation) + i * FOLD * HOUR for i in range(4))])})
    return diagnostics


def load_venues(directory, month):
    path = directory / f"hedges-{month}.json"
    data = read(path) if path.exists() else {}
    markets = tuple(Venue(data[k], interval) if data.get(k) else None
                    for k, interval in (("binance", 8), ("hyperliquid", 1)))
    return markets, {k: d["source_sha256"] for k, d in data.items() if isinstance(d, dict)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path)
    parser.add_argument("--holdout", type=Path)
    parser.add_argument("--rates", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--signal-utc", help="Print and save a paper decision at one closed UTC hour")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        selfcheck()
        return
    if None in (args.train, args.holdout, args.rates, args.out):
        parser.error("--train, --holdout, --rates and --out are required")
    rates = rate_series(args.rates)
    train_proof = read(args.train / "fee-audit/protocol-fees.json")
    holdout_proof = read(args.holdout / "protocol-fees.json")
    train = {m: Tape(args.train / f"active-{m}", train_proof[m]) for m in TRAIN}
    threshold, regime = calibration_data(train)
    rows = matured(label_rows(train, rates, threshold, regime), anchor(HOLDOUT[0]) - 72 * HOUR)
    models = train_models(rows)
    if args.signal_utc:
        dt = datetime.fromisoformat(args.signal_utc)
        if dt.tzinfo is None or dt.minute or dt.second or dt.microsecond:
            parser.error("--signal-utc requires a timezone and an exact hour")
        dt = dt.astimezone(timezone.utc)
        month, stamp = dt.strftime("%Y-%m"), int(dt.timestamp())
        if stamp < anchor(HOLDOUT[0]):
            parser.error("--signal-utc predates the frozen models")
        tape = Tape(args.holdout / f"active-{month}", holdout_proof[month])
        tape.prepare(threshold, regime)
        markets, venues = load_venues(args.holdout, month)
        row = tape.at(stamp)
        scores, candidates, chosen = proposals(tape, row, markets, models, opening_yield(*rates, stamp)[1])
        artifact = {"mode": "paper", "signal_utc": dt.isoformat(), "earliest_execution_utc": stamp + HOUR,
                    "decision": chosen, "candidates": candidates, "scores": scores, "inputs": {**tape.info, "hedges": venues}}
        print(artifact["signal_utc"], chosen["route"], chosen["reason"], flush=True)
    else:
        calibration = walk_forward(train, rates)
        evidence = {m: t.info for m, t in train.items()}
        out = []
        for month in HOLDOUT:
            tape = Tape(args.holdout / f"active-{month}", holdout_proof[month])
            tape.prepare(threshold, regime)
            markets, venues = load_venues(args.holdout, month)
            evidence[month] = {**tape.info, "hedges": venues}
            for i in range(4):
                stamp = anchor(month) + i * FOLD * HOUR
                rate = opening_yield(*rates, stamp)[1]
                out.append({"month": month, **evaluate_window(tape, tape.at(stamp), markets, models, rate)})
            selected = ("lp", "spot_perp", "perp_perp", "reserve")
            print(month, {k: sum(r["decision"]["route"] == k for r in out) for k in selected}, flush=True)
        artifact = {"train_rows": len(rows), "dollar_bar_threshold": threshold, "regime": vars(regime),
                    "versions": {k: version(k) for k in ("numpy", "scikit-learn", "fractal-defi")},
                    "rates_sha256": sha256(args.rates), "inputs": evidence, "walk_forward": calibration,
                    "holdout": score_windows(out), "ledger": out}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
