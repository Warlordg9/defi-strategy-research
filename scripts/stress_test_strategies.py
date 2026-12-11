"""Stress-test causal DeFi routes against a matched-capital Treasury benchmark."""

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from importlib.metadata import version
from math import ceil, isclose
from pathlib import Path
from platform import python_version
from random import Random
from statistics import mean

from analyze_review import carry, opening_yield, rate_series
from backtest_geometry import load_history
from collect_stress_inputs import DELIVERY_ONLY, MONTHS, anchor
from run_active_validation import FOLD, HOUR, load_events, lp_fee_tape, protocol_fraction, replay, sha256


CAPITAL = 10_000
SLEEVE = 1_000
RESERVE = 9_000
HEDGE = 750
SPOT_COST = .00125
FUTURE_COST = .00075
MAINTENANCE = .05
DAY = HOUR * 24
LP_CASES = {"base": (1, 1.0), "double_cost": (2, 1.0), "fee_cut": (1, .7), "combined": (2, .7)}
PERP_CASES = {"base": (1, 1.0, 0), "zero_cost_bound": (0, 1.0, 0), "double_cost": (2, 1.0, 0), "funding_cut": (1, .5, 0),
              "basis_shock": (1, 1.0, .005), "combined": (2, .5, .005)}
DATED_CASES = {k: PERP_CASES[k] for k in ("base", "zero_cost_bound", "double_cost", "basis_shock")}
DATED_CASES["combined"] = (2, 1.0, .005)
AAVE_CASES = {"base": (6, 1, 0), "low_cost": (1, 1, 0), "double_cost": (12, 1, 0),
              "rate_cut": (6, .5, 0), "haircut": (6, 1, .0025), "combined": (12, .5, .0025)}


def read(path):
    return json.loads(path.read_text())


def put(rows, month, route, case, stamp, end, rate, edge, entered, **evidence):
    hours = (end - stamp) // HOUR
    treasury = carry(CAPITAL, rate, hours)
    rows.append({"month": month, "route": route, "stress": case, "start": stamp, "end": end,
                 "treasury_usdc": treasury, "pnl_usdc": None if edge is None else treasury + edge,
                 "excess_usdc": edge, "entered": entered, **evidence})


def lp_month(rows, month, roots, proof, treasury):
    path = next((root / f"active-{month}" for root in roots if (root / f"active-{month}" / "history.csv").exists()), None)
    if path is None or month not in proof:
        return
    receipt = read(path / "history_manifest.json")
    if any(sha256(path / name) != receipt[key] for name, key in
           (("history.csv", "normalized_sha256"), ("swap_events.csv", "event_sha256"))):
        raise ValueError(f"Unverified LP input {month}")
    bars = load_history(path / "history.csv")
    events = load_events(path / "swap_events.csv", bars)
    fraction = protocol_fraction(receipt, proof[month])
    base_bars, base_events = lp_fee_tape(bars, events, fraction)
    cut_bars, cut_events = lp_fee_tape(bars, events, fraction * .7)
    by_stamp = {bar.timestamp: i for i, bar in enumerate(bars)}
    for number in range(5):
        stamp = anchor(month) + number * FOLD * HOUR
        end = stamp + FOLD * HOUR
        rate = opening_yield(*treasury, stamp)[1]
        entry_index = by_stamp[stamp] + 1
        exit_index = by_stamp[end] + 1
        if exit_index - entry_index != FOLD:
            raise ValueError("Invalid LP fold length")
        prior = [replay(base_bars, base_events, entry_index - offset * 24, entry_index - (offset - 1) * 24,
                        "passive", "primary")[0] for offset in (3, 2, 1)]
        fee = mean(sample["fees_usdc"] for sample in prior)
        inventory = min(0, mean(sample["inventory_revaluation_usdc"] for sample in prior))
        execution = max(0, -mean(sample["execution_mark_effect_usdc"] for sample in prior))
        edge_predicted = 5 * (fee + inventory) - execution - carry(SLEEVE, rate, FOLD)
        for route, policy, gate, wait in (("LP fixed", "fixed_balanced", True, 0),
                                         ("LP passive", "passive", True, 0),
                                         ("LP entry filter", "fixed_balanced", edge_predicted > 0, 0),
                                         ("LP filter plus wait", "fixed_balanced", edge_predicted > 0, 24)):
            for case, (cost, commission) in LP_CASES.items():
                if not gate:
                    put(rows, month, route, case, stamp, end, rate, 0, False, predicted_excess=edge_predicted)
                    continue
                tape = (base_bars, base_events) if commission == 1 else (cut_bars, cut_events)
                stats, _ = replay(*tape, entry_index, exit_index, policy, "primary" if cost == 1 else "double_cost",
                                  min_outside_hours=wait)
                pnl = stats["pnl_usdc"]
                entered = stats["executed"]["open"] > 0
                edge = None if pnl is None else pnl - carry(SLEEVE, rate, FOLD) if entered else 0
                put(rows, month, route, case, stamp, end, rate, edge, entered, predicted_excess=edge_predicted,
                    trade_pnl=pnl, fees=stats["fees_usdc"], resets=stats["resets"],
                    risk_exit=stats["risk_locked"], sleeve_drawdown_pct=stats["sleeve_drawdown_pct"])


def delivery_time(suffix):
    return int(datetime.strptime(suffix + " 08", "%y%m%d %H").replace(tzinfo=timezone.utc).timestamp())


def derivative_trade(spot, future, funding, entry, end, cost, funding_fraction, adverse, settlement=False):
    """Match quantities, apply posted cash margin, then reconcile leg marks and settlement cash."""
    if not all(t in spot and t in future for t in range(entry, end + HOUR, HOUR)):
        return None
    s0, f0 = spot[entry], future[entry]
    quantity = min(HEDGE / max(s0, f0), SLEEVE / (s0 * (1 + cost * SPOT_COST) + f0 * (cost * FUTURE_COST + MAINTENANCE)))
    amount = quantity * s0
    open_cost = cost * quantity * (SPOT_COST * s0 + FUTURE_COST * f0)
    margin = SLEEVE - amount - open_cost
    balance = 0.0
    drawdown = 0.0
    peak = float(SLEEVE)
    stop = end
    breached = False
    for t in range(entry + HOUR, end + HOUR, HOUR):
        funding_cash = funding.get(t, 0.0) * future[t - HOUR] * quantity
        balance += funding_cash * funding_fraction if funding_cash > 0 else funding_cash
        short = quantity * (f0 - future[t])
        pnl_mark = quantity * (spot[t] - s0) + short + balance - open_cost
        peak = max(peak, SLEEVE + pnl_mark)
        drawdown = max(drawdown, (peak - SLEEVE - pnl_mark) / peak)
        if margin + short + balance < MAINTENANCE * quantity * future[t] and not (settlement and t == end):
            stop, breached = t, True
            break
    s1, f1 = spot[stop], future[stop]
    f1 *= 1 + adverse + (.005 if breached else 0.0)
    closing_cost = cost * quantity * (SPOT_COST * s1 + FUTURE_COST * f1)
    basis = quantity * ((f0 - s0) - (f1 - s1))
    pnl = basis + balance - open_cost - closing_cost
    drawdown = max(drawdown, (peak - SLEEVE - pnl) / peak)
    return {"trade_pnl": pnl, "basis_pnl": basis, "funding_pnl": balance, "cost": open_cost + closing_cost,
            "sleeve_drawdown_pct": 100 * drawdown, "risk_exit": breached, "position_hours": (stop - entry) // HOUR,
            "notional": max(s0, f0) * quantity}


def funding_hourly(records):
    if len(records) < 2 or any(not 0 < b[0] - a[0] <= 8 * 3600_000 + 60_000
                              for a, b in zip(records, records[1:])):
        raise ValueError("Funding tape has a missing interval")
    hours = defaultdict(float)
    for stamp_ms, rate in records:
        hours[ceil(stamp_ms / (1000 * HOUR)) * HOUR] += rate
    return hours


def store_trade(rows, month, route, case, signal, end, rate, result, predicted):
    if result is None:
        put(rows, month, route, case, signal, end, rate, None, False, predicted_excess=predicted)
        return
    edge = result["trade_pnl"] - carry(SLEEVE, rate, result["position_hours"])
    put(rows, month, route, case, signal, end, rate, edge, True, predicted_excess=predicted, **result)


def funding_month(rows, month, tape, treasury, *, venue="Perp"):
    spot = dict(tape["spot_usdc"])
    future = dict(tape["perp_mark_usdc"])
    records = tape["funding_ms"]
    funding = funding_hourly(records)
    required_start = (anchor(month) - 72 * HOUR) * 1000
    required_end = (anchor(month) + 25 * DAY) * 1000
    if records[0][0] > required_start or records[-1][0] < required_end - 8 * HOUR * 1000:
        raise ValueError(f"{venue}: incomplete funding boundaries at {month}")
    for days in (1, 3, 7, 21) if venue != "Perp" else (1, 3, 7):
        hours = days * 24
        for offset in range(0, 26 - days, days):
            signal = anchor(month) + offset * DAY
            entry, end = signal + HOUR, signal + hours * HOUR
            rate = opening_yield(*treasury, signal)[1]
            realized = sum(fr for timestamp, fr in records if (signal - 72 * HOUR) * 1000 < timestamp <= signal * 1000)
            predicted = HEDGE * (realized * (hours - 1) / 72 - 2 * (SPOT_COST + FUTURE_COST))
            predicted -= carry(SLEEVE, rate, hours - 1)
            for tag, gate in (("always", True), ("filter", predicted > 0)):
                route = f"{venue} {days}d {tag}"
                for scenario, stress in PERP_CASES.items():
                    if gate:
                        result = derivative_trade(spot, future, funding, entry, end, *stress)
                        store_trade(rows, month, route, scenario, signal, end, rate, result, predicted)
                    else:
                        put(rows, month, route, scenario, signal, end, rate, 0, False, predicted_excess=predicted)


def dated_month(rows, month, tape, treasury, delivery, *, delivery_only=False):
    spot = dict(tape["spot_usdt"])
    markets = {suffix: {int(t): (price, volume) for t, price, volume in prices}
               for suffix, prices in tape["dated_usdt"].items()}
    for offset in (() if delivery_only else range(0, 25, 5)):
        signal = anchor(month) + offset * DAY
        entry, end = signal + HOUR, signal + 5 * DAY
        rate = opening_yield(*treasury, signal)[1]
        valid = [(expiry, market) for suffix, market in markets.items()
                 if (expiry := delivery_time(suffix)) - signal > 7 * DAY
                 and signal in market and market[signal][1] > 0]
        if not valid:
            for tag in ("always", "filter"):
                for case in DATED_CASES:
                    put(rows, month, f"Dated 5d {tag}", case, signal, end, rate, None, False, reason="no eligible quote")
            continue
        expiry, market = min(valid, key=lambda x: x[0])
        predicted = HEDGE * ((market[signal][0] / spot[signal] - 1) * (end - entry) / (expiry - signal)
                             - 2 * (SPOT_COST + FUTURE_COST)) - carry(SLEEVE, rate, 119)
        fills = all(t in market and market[t][1] > 0 for t in (entry, end))
        quotes = {t: price for t, (price, _) in market.items()}
        for tag, gate in (("always", True), ("filter", predicted > 0)):
            route = f"Dated 5d {tag}"
            for case, stress in DATED_CASES.items():
                if gate:
                    result = derivative_trade(spot, quotes, {}, entry, end, *stress) if fills else None
                    store_trade(rows, month, route, case, signal, end, rate, result, predicted)
                else:
                    put(rows, month, route, case, signal, end, rate, 0, False, predicted_excess=predicted)

    for suffix, market in markets.items():
        end = delivery_time(suffix)
        signal = end - 14 * DAY
        entry = signal + HOUR
        if datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m") != month or signal not in spot:
            continue
        rate = opening_yield(*treasury, signal)[1]
        quotes = {t: price for t, (price, _) in market.items()}
        settlement_day = datetime.fromtimestamp(end, timezone.utc).date().isoformat()
        if settlement_day in delivery:
            quotes[end] = delivery[settlement_day]
        fillable = settlement_day in delivery and all(t in market and market[t][1] > 0 for t in (signal, entry))
        predicted = HEDGE * (quotes[signal] / spot[signal] - 1 - 2 * (SPOT_COST + FUTURE_COST)) if signal in quotes else 0
        predicted -= carry(SLEEVE, rate, (end - entry) // HOUR)
        for case, stress in DATED_CASES.items():
            result = derivative_trade(spot, quotes, {}, entry, end, *stress, settlement=True) if fillable else None
            store_trade(rows, month, "Dated actual delivery", case, signal, end, rate, result, predicted)
            if not fillable or predicted > 0:
                store_trade(rows, month, "Dated delivery filter", case, signal, end, rate, result, predicted)
            else:
                put(rows, month, "Dated delivery filter", case, signal, end, rate, 0, False, predicted_excess=predicted)


def lending_month(rows, month, aave, treasury):
    for days in (5, 25):
        for offset in range(0, 25, days):
            start = anchor(month) + offset * DAY
            end = start + days * DAY
            rate = opening_yield(*treasury, start)[1]
            opening, closing = aave.get(str(start)), aave.get(str(end))
            denom = opening["index_ray"] if opening else None
            yield_usdc = RESERVE * (closing["index_ray"] - denom) / denom if opening and closing else None
            if yield_usdc is not None and yield_usdc < 0:
                raise ValueError("Aave index decreased")
            free = closing["free_usdc_proxy"] if closing else None
            for case, (cost, fraction, haircut) in AAVE_CASES.items():
                edge = (yield_usdc * fraction - cost - RESERVE * haircut - carry(RESERVE, rate, days * 24)
                        if yield_usdc is not None else None)
                put(rows, month, f"Aave {days}d", case, start, end, rate, edge, edge is not None, interest_usdc=yield_usdc,
                    free_usdc_proxy=free, withdraw_liquidity_ok=free >= RESERVE + yield_usdc
                    if free is not None and yield_usdc is not None else None,
                    max_cost_to_beat_treasury=yield_usdc - carry(RESERVE, rate, days * 24)
                    if yield_usdc is not None else None)


def aggregate(rows):
    results = {}
    groups = defaultdict(list)
    for row in rows:
        groups[row["route"], row["stress"]].append(row)
    for (route, scenario), group in groups.items():
        valid = [row for row in group if row["excess_usdc"] is not None]
        if not valid:
            results.setdefault(route, {})[scenario] = {"observations": len(group), "available": 0}
            continue
        edge = [row["excess_usdc"] for row in valid]
        pnl = [row["pnl_usdc"] for row in valid]
        monthly = {month: mean(row["excess_usdc"] for row in valid if row["month"] == month)
                   for month in sorted({row["month"] for row in valid})}
        blocks = list(monthly.values())
        rng = Random(29001)
        samples = sorted(mean(rng.choices(blocks, k=len(blocks))) for _ in range(4000)) if len(blocks) > 2 else []
        active = [row for row in valid if row["entered"]]
        group_result = {"observations": len(group), "available": len(valid), "entries": len(active),
                        "positive_excess": sum(x > 0 for x in edge), "negative_excess": sum(x < 0 for x in edge),
                        "positive_trade_pnl": sum(row.get("trade_pnl", 0) > 0 for row in active),
                        "mean_excess": mean(edge), "mean_pnl": mean(pnl), "mean_treasury": mean(row["treasury_usdc"] for row in valid),
                        "worst_excess": min(edge), "best_excess": max(edge),
                        "es20_excess": mean(sorted(edge)[:ceil(len(edge) / 5)]),
                        "mean_trade_excess": mean(row["excess_usdc"] for row in active) if active else None,
                        "positive_months": sum(val > 0 for val in blocks), "months": monthly,
                        "bootstrap_month_95": [samples[100], samples[3899]] if samples else None,
                        "first_epoch_mean": mean(x for m, x in monthly.items() if m[:4] == "2025")
                        if any(m[:4] == "2025" for m in monthly) else None,
                        "second_epoch_mean": mean(x for m, x in monthly.items() if m[:4] == "2026")
                        if any(m[:4] == "2026" for m in monthly) else None,
                        "computed_resets": sum(row.get("resets", 0) for row in active),
                        "risk_exits": sum(row.get("risk_exit", False) for row in active)}
        for key in ("funding_pnl", "basis_pnl", "cost", "interest_usdc", "max_cost_to_beat_treasury", "sleeve_drawdown_pct"):
            vals = [row[key] for row in active if key in row and row[key] is not None]
            if vals:
                group_result[f"mean_{key}"] = mean(vals)
        results.setdefault(route, {})[scenario] = group_result
    return results


def selfcheck():
    start = 10 * HOUR
    flat = {start: 2000, start + HOUR: 2000, start + 2 * HOUR: 2000}
    assert isclose(derivative_trade(flat, flat, {}, start, start + 2 * HOUR, 1, 1, 0)["trade_pnl"], -3.0)
    assert isclose(derivative_trade(flat, flat, {start + HOUR: .01}, start, start + 2 * HOUR, 1, .5, 0)["trade_pnl"], .75)
    basis = {start: 2020, start + HOUR: 2010, start + 2 * HOUR: 2000}
    assert isclose(derivative_trade(flat, basis, {}, start, start + 2 * HOUR, 0, 1, 0)["trade_pnl"], 750 * 20 / 2020)
    jump = flat.copy()
    jump[start + HOUR] = 2800
    stopped = derivative_trade(jump, jump, {}, start, start + 2 * HOUR, 1, 1, 0)
    assert stopped["risk_exit"] and stopped["position_hours"] == 1 and stopped["trade_pnl"] < 0
    assert len({anchor(month) for month in MONTHS}) == 8
    print("OK: hedge quantity, funding signs, dated convergence, expense reconciliation and margin gap")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--part", choices=("all", "lp", "derivative", "aave"), default="all")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        selfcheck()
        return
    if None in (args.archive, args.input, args.out):
        parser.error("--archive, --input and --out are required for a historical test")
    rows = []
    treasury = rate_series(args.input / "dgs3mo.csv")
    proof = read(args.archive / "fee-audit/protocol-fees.json")
    if (args.input / "protocol-fees.json").exists():
        proof.update(read(args.input / "protocol-fees.json"))
    aave_path = args.input / "aave-index.json"
    aave = read(aave_path) if aave_path.exists() else {}
    receipt = {"python": python_version(), "fractal_defi": version("fractal-defi"),
               "treasury_sha256": sha256(args.input / "dgs3mo.csv"),
               "lp_archived_proof_sha256": sha256(args.archive / "fee-audit/protocol-fees.json"),
               "derivatives": {}, "lp": {}, "aave": {k: v for k, v in aave.items()}}
    delivery = {}
    if (args.input / "delivery-um.json").exists():
        payload = read(args.input / "delivery-um.json")
        delivery = {datetime.fromtimestamp(int(row["deliveryTime"]) / 1000, timezone.utc).date().isoformat():
                    float(row["deliveryPrice"]) for row in payload["observations"]}
        receipt["delivery"] = payload
    for month in MONTHS:
        if args.part in ("all", "lp"):
            lp_month(rows, month, (args.input, args.archive), proof, treasury)
            for root in (args.input, args.archive):
                path = root / f"active-{month}" / "history_manifest.json"
                if path.exists() and month in proof:
                    receipt["lp"][month] = {"manifest": read(path), "fee_proof": proof[month]}
                    break
        if args.part in ("all", "derivative"):
            path = args.input / f"derivatives-{month}.json"
            if path.exists():
                tape = read(path)
                receipt["derivatives"][month] = tape["source_sha256"]
                funding_month(rows, month, tape, treasury)
                dated_month(rows, month, tape, treasury, delivery)
                path_hl = args.input / f"hyperliquid-{month}.json"
                if path_hl.exists():
                    tape_hl = read(path_hl)
                    receipt["derivatives"][month].update(tape_hl["source_sha256"])
                    funding_month(rows, month, {**tape_hl, "spot_usdc": tape["spot_usdc"]}, treasury,
                                  venue="Hyperliquid")
        if args.part in ("all", "aave"):
            lending_month(rows, month, aave, treasury)
        print(month, len(rows), flush=True)
    if args.part in ("all", "derivative"):
        for month in DELIVERY_ONLY:
            path = args.input / f"delivery-only-{month}.json"
            if path.exists():
                tape = read(path)
                receipt["derivatives"][month] = tape["source_sha256"]
                dated_month(rows, month, tape, treasury, delivery, delivery_only=True)
    full = {"source_receipts": receipt, "summary": aggregate(rows), "windows": rows}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(full, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
