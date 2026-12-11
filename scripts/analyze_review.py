"""Retrospective checks on the frozen LP experiment and an equal-capital Treasury benchmark."""

import argparse
import csv
import json
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, timezone
from math import ceil, isclose, log, sqrt
from pathlib import Path
from statistics import mean, stdev

from backtest_geometry import load_history
from geometry_market import INITIAL_CAPITAL
from run_active_validation import (
    COOLDOWN, FOLD, HOUR, calibration, load_events, lp_fee_tape, protocol_fraction, replay, sha256,
)
from run_strategy_factory import audit_rows


BUDGETS = (1000, 1500, 2500, 5000, 9000)
POLICIES = ("adaptive", "fixed_balanced", "passive")
RECOVERIES = (1.0, .95, .72)
FLOOR = 8000
MODELS = ("rolling24", "rolling72", "ewma24_half_life")


def rate_series(path):
    with path.open(newline="") as stream:
        observations = {date.fromisoformat(r["observation_date"]): float(r["DGS3MO"])
                        for r in csv.DictReader(stream) if r["DGS3MO"] not in ("", ".")}
    dates = sorted(observations)
    if not dates or not all(0 <= y < 25 for y in observations.values()):
        raise ValueError("Invalid DGS3MO observations")
    return dates, observations


def opening_yield(dates, observations, opening_timestamp):
    opening_date = datetime.fromtimestamp(opening_timestamp, timezone.utc).date()
    i = bisect_left(dates, opening_date) - 1
    if i < 0 or (opening_date - dates[i]).days > 7:
        raise ValueError(f"No dated Treasury quote for {opening_date}")
    day = dates[i]
    return day.isoformat(), observations[day]


def carry(capital, annual_pct, hours):
    return capital * (annual_pct / 100) * hours / (365 * 24)


def bill_value(capital, opening_rate, mark_rate, hours):
    opening_maturity = 91 / 365
    remaining = opening_maturity - hours / (365 * 24)
    return capital * (1 + opening_rate / 100 * opening_maturity) / (1 + mark_rate / 100 * remaining)


def drawdown(values):
    peak = INITIAL_CAPITAL
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    return 100 * worst


def portfolio(stats, rows, budget, rate, invest_reserve):
    treasury = INITIAL_CAPITAL - budget if invest_reserve else 0
    pnl = stats["pnl_usdc"] + carry(treasury, rate, len(rows))
    marks = [row["nav"] + carry(treasury, rate, i) for i, row in enumerate(rows, start=1)]
    return {"pnl_usdc": pnl, "hourly_drawdown_pct": drawdown([*marks, INITIAL_CAPITAL + pnl])}


def risk(records, benchmark):
    pnl = [row["pnl_usdc"] for row in records]
    excess = [x - y for x, y in zip(pnl, benchmark, strict=True)]
    scale = stdev(excess) if len(excess) > 1 else 0.0
    tail = sorted(pnl)[:ceil(len(pnl) / 5)]
    return {"mean_pnl_usdc": mean(pnl), "mean_excess_usdc": mean(excess),
            "sharpe_5d_excess": mean(excess) / scale if scale > 1e-10 and stdev(pnl) > 1e-10 else None,
            "es20_pnl_usdc": mean(tail), "loss_windows": sum(x < 0 for x in pnl),
            "mean_hourly_drawdown_pct": mean(r["hourly_drawdown_pct"] for r in records)}


def volatility_scores(bars, windows):
    returns = [0.0, *(log(b.reference / a.reference) for a, b in zip(bars, bars[1:]))]
    decay = .5 ** (1 / 24)
    ewma = [0.0]
    for value in returns[1:]:
        ewma.append(decay * ewma[-1] + (1 - decay) * value * value)
    scores = []
    for start, end in windows:
        for i in range(start, end - 24):
            if bars[i].timestamp % COOLDOWN:
                continue
            observed = mean(r * r for r in returns[i + 1:i + 25])
            estimates = (stdev(returns[i - 23:i + 1]) ** 2, stdev(returns[i - 71:i + 1]) ** 2, ewma[i])
            errors = {}
            for model, estimate in zip(MODELS, estimates, strict=True):
                ratio = max(observed, 1e-12) / max(estimate, 1e-12)
                errors[model] = {"qlike": ratio - log(ratio) - 1,
                                 "mae_hourly_vol_bps": 10_000 * abs(sqrt(estimate) - sqrt(observed))}
            scores.append(errors)
    return scores


def summary_scores(samples):
    return {"n": len(samples), **{m: {k: mean(s[m][k] for s in samples)
                                      for k in ("qlike", "mae_hourly_vol_bps")} for m in MODELS}}


def period_statistics(windows):
    return {"n": len(windows), "mean_realized_hourly_vol_bps": mean(w["realized_hourly_vol_bps"] for w in windows),
            "adaptive_pnl_usdc": mean(w["lp"]["adaptive"]["pnl_usdc"] for w in windows),
            "fixed_pnl_usdc": mean(w["lp"]["fixed_balanced"]["pnl_usdc"] for w in windows),
            "delta_usdc": mean(w["lp"]["adaptive"]["pnl_usdc"] - w["lp"]["fixed_balanced"]["pnl_usdc"]
                               for w in windows),
            "adaptive_wins": sum(w["lp"]["adaptive"]["pnl_usdc"] > w["lp"]["fixed_balanced"]["pnl_usdc"]
                                 for w in windows)}


def archived_journals(path):
    groups = defaultdict(list)
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            key = row.pop("fold"), row.pop("policy")
            if key[1] in POLICIES:
                groups[key].append(row)
    return groups


def reconcile(stats, rows, ref, journal):
    audit_rows(journal, expected=ref["ledger_sha256"])
    if not isclose(stats["pnl_usdc"], ref["pnl_usdc"], rel_tol=0, abs_tol=1e-8):
        raise ValueError("Terminal PnL does not match the archive")
    for row, before in zip(rows, journal, strict=True):
        for key, value in row.items():
            same = (isclose(value, before[key], rel_tol=0, abs_tol=1e-8)
                    if key in ("sleeve", "nav", "reserve") else value == before[key])
            if not same:
                raise ValueError(f"Archived ledger differs in {key} at {row['timestamp']}")


def evaluate(input_root, corrected_root, audit_path, rates_path):
    audit = json.loads(audit_path.read_text())
    dates, yields = rate_series(rates_path)
    windows = []
    per_month = {}
    forecast = defaultdict(list)
    for month in sorted(audit):
        tape = input_root / f"active-{month}"
        archive = corrected_root / f"active-{month}"
        corrected = json.loads((archive / "summary.json").read_text())
        journals = archived_journals(archive / "decisions.jsonl")
        receipt = json.loads((tape / "history_manifest.json").read_text())
        for filename, key in (("history.csv", "normalized_sha256"), ("swap_events.csv", "event_sha256")):
            if sha256(tape / filename) != receipt[key]:
                raise ValueError(f"Checksum mismatch: {month} {filename}")
        if corrected["inputs"]["protocol_fee_audit_sha256"] != sha256(audit_path):
            raise ValueError("Incorrect archived fee audit")
        bars = load_history(tape / "history.csv")
        events = load_events(tape / "swap_events.csv", bars)
        if sum(map(len, events.values())) != receipt["swap_logs"]:
            raise ValueError(f"Swap count mismatch: {month}")
        bars, events = lp_fee_tape(bars, events, protocol_fraction(receipt, audit[month]))
        index = {bar.timestamp: i for i, bar in enumerate(bars)}
        month_windows = []
        for archived in corrected["folds"]:
            start, end = index[archived["start"]], index[archived["end"]] + 1
            opening = bars[start - 1].timestamp
            if end - start != FOLD or archived["end"] - opening != FOLD * HOUR:
                raise ValueError("Expected a contiguous five-day window")
            quote_date, rate = opening_yield(dates, yields, opening)
            lower, upper, states = calibration(bars[:end], start)
            state = states[start - 1].hourly_vol_bps
            regime = "high" if state > upper else "quiet" if state < lower else "middle"
            vol = 10_000 * sqrt(mean(log(bars[i].reference / bars[i - 1].reference) ** 2 for i in range(start, end)))
            lp, views, sizes = {}, {}, {}
            for policy in POLICIES:
                stats, rows = replay(bars, events, start, end, policy, "primary")
                ref = archived["results"]["primary"][policy]
                reconcile(stats, rows, ref, journals[start, policy])
                lp[policy] = stats
                views[policy + "_idle"] = portfolio(stats, rows, 1000, rate, False)
                views[policy + "_tbill"] = portfolio(stats, rows, 1000, rate, True)
            for budget in BUDGETS:
                sizes[str(budget)] = {}
                for policy in POLICIES[:2]:
                    if budget == 1000:
                        sizes[str(budget)][policy] = views[policy + "_tbill"]
                    else:
                        stats, rows = replay(bars, events, start, end, policy, "primary", lp_budget=budget)
                        sizes[str(budget)][policy] = portfolio(stats, rows, budget, rate, True)
            views["all_tbill"] = {"pnl_usdc": carry(INITIAL_CAPITAL, rate, FOLD), "hourly_drawdown_pct": 0.0}
            mark_rates = [opening_yield(dates, yields, bars[i].timestamp)[1] for i in range(start, end)]
            bill_marks = [bill_value(INITIAL_CAPITAL, rate, y, t) for t, y in enumerate(mark_rates, start=1)]
            views["all_tbill_mark"] = {"pnl_usdc": bill_marks[-1] - INITIAL_CAPITAL,
                                       "hourly_drawdown_pct": drawdown(bill_marks)}
            views["all_cash"] = {"pnl_usdc": 0.0, "hourly_drawdown_pct": 0.0}
            window = {"month": month, "start": archived["start"], "end": archived["end"],
                      "yield_quote_date": quote_date, "annual_pct": rate, "entry_regime": regime,
                      "entry_hourly_vol_bps": state, "realized_hourly_vol_bps": vol,
                      "lp": lp, "portfolios": views, "reserve_sensitivity": sizes}
            windows.append(window)
            month_windows.append((start, end))
        selected = [w for w in windows if w["month"] == month]
        per_month[month] = {"start": selected[0]["start"], "end": selected[-1]["end"],
                            "swap_logs": receipt["swap_logs"], **period_statistics(selected)}
        samples = volatility_scores(bars, month_windows)
        forecast[month].extend(samples)
        print(f"Reconciled {month}: {len(selected)} windows, {len(samples)} volatility forecasts", flush=True)

    base = [w["portfolios"]["all_tbill"]["pnl_usdc"] for w in windows]
    attribution = {p: {k: mean(w["lp"][p][k] for w in windows) for k in (
        "pnl_usdc", "fees_usdc", "inventory_revaluation_usdc", "execution_mark_effect_usdc", "gas_usdc",
        "trade_fees_usdc", "turnover_usdc")} for p in POLICIES}
    budgets = {str(b): {"stressed_reserve_usdc": {str(r): (INITIAL_CAPITAL - b) * r for r in RECOVERIES},
                        **{p: risk([w["reserve_sensitivity"][str(b)][p] for w in windows], base)
                           for p in POLICIES[:2]}} for b in BUDGETS}
    without = {month: period_statistics([w for w in windows if w["month"] != month])["delta_usdc"]
               for month in per_month}
    return {"source": {"treasury_url": "https://fred.stlouisfed.org/series/DGS3MO", "rates_sha256": sha256(rates_path),
                       "fee_audit_sha256": sha256(audit_path), "archive_run": 48738363400},
            "months": per_month, "all": period_statistics(windows), "leave_one_month_out_delta_usdc": without,
            "epochs": {year: period_statistics([w for w in windows if w["month"].startswith(year)])
                       for year in sorted({w["month"][:4] for w in windows})},
            "entry_regimes": {name: period_statistics([w for w in windows if w["entry_regime"] == name])
                              for name in sorted({w["entry_regime"] for w in windows})}, "attribution": attribution,
            "forecast_comparison": {"all": summary_scores([s for group in forecast.values() for s in group]),
                                    **{m: summary_scores(values) for m, values in forecast.items()}},
            "portfolios": {k: risk([w["portfolios"][k] for w in windows], base) for k in windows[0]["portfolios"]},
            "budgets": budgets, "floor_usdc": FLOOR,
            "max_sleeve_at_floor_usdc": {str(r): INITIAL_CAPITAL - FLOOR / r for r in RECOVERIES},
            "windows": windows}


def checks():
    dates = [date(2025, 3, 3), date(2025, 3, 4)]
    opening = int(datetime(2025, 3, 4, 23, tzinfo=timezone.utc).timestamp())
    assert opening_yield(dates, dict(zip(dates, (4.0, 9.0), strict=True)), opening) == ("2025-03-03", 4.0)
    assert isclose(carry(10_000, 4.0, 120), 400 * 5 / 365)
    assert bill_value(10_000, 4.0, 4.0, 120) > 10_000 > bill_value(10_000, 4.0, 5.0, 120)
    records = [{"pnl_usdc": int(v), "hourly_drawdown_pct": 0.0} for v in (-5, 4, 5, 6, 8)]
    assert risk(records, [4] * 5)["es20_pnl_usdc"] == -5
    assert risk(records, [r["pnl_usdc"] for r in records])["sharpe_5d_excess"] is None
    assert (INITIAL_CAPITAL - 1500) * .95 >= FLOOR > (INITIAL_CAPITAL - 2500) * .95
    print("Treasury cutoff, carry, downside metrics and stressed reserve checks passed")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path)
    p.add_argument("--corrected", type=Path)
    p.add_argument("--fee-audit", type=Path)
    p.add_argument("--rates", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    if args.check:
        checks()
    elif all((args.input, args.corrected, args.fee_audit, args.rates, args.out)):
        result = evaluate(args.input, args.corrected, args.fee_audit, args.rates)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    else:
        p.error("Provide frozen inputs, corrected archive, fee audit, Treasury rates and output")


if __name__ == "__main__":
    main()
