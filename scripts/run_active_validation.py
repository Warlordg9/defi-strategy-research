"""Frozen, paired validation of active Uniswap V3 range selection."""

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import floor, isclose, isfinite, log
from pathlib import Path
from statistics import mean

from backtest_geometry import load_history, mark_position, observe_pool
from factory_agents import Settings, make_sleeve, market_states, quoted_execution
from geometry_market import Bar, INITIAL_CAPITAL, WINDOW, synthetic_market
from run_lp_project import RiskLimits
from run_strategy_factory import audit_rows, chain_rows


HOUR = 3600
FOLD = 120
COOLDOWN = 24 * HOUR
WIDTHS = {"narrow": .025, "balanced": .045, "wide": .065}
POLICIES = ("adaptive", "fixed_balanced", "fixed_narrow", "fixed_wide", "periodic_balanced", "passive", "cash")
PROTOCOLS = {"primary": (1, 1, True), "double_cost": (2, 1, True),
             "two_hour_delay": (1, 2, True), "hourly_accrual": (1, 1, False)}


@dataclass(frozen=True)
class Order:
    signal: int
    due: int
    action: str
    band: str


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_events(path, bars):
    events = defaultdict(list)
    prior = (-1, -1, -1)
    with path.open(newline="") as stream:
        for row in csv.DictReader(stream):
            stamp, block, index = (int(row[key]) for key in ("timestamp", "block", "log_index"))
            key = stamp, block, index
            price, liquidity, volume, fees = (float(row[k]) for k in ("pool", "liquidity", "volume", "fees"))
            if (key <= prior or min(block, index) < 0 or min(price, liquidity, volume) <= 0
                    or fees < 0 or not all(isfinite(x) for x in (price, liquidity, volume, fees))):
                raise ValueError(f"Invalid or unordered Swap at {key}")
            prior = key
            end = (stamp // HOUR + 1) * HOUR
            events[end].append(Bar(stamp, price, price, 0.0, volume, fees, liquidity))
    if events.keys() - {b.timestamp for b in bars}:
        raise ValueError("Swap outside the hourly archive")
    for bar in bars:
        group = events.get(bar.timestamp, ())
        if (not isclose(sum(s.fees for s in group), bar.fees, abs_tol=1e-10)
                or not isclose(sum(s.volume for s in group), bar.volume, abs_tol=1e-8)
                or (group and (group[-1].pool != bar.pool or group[-1].liquidity != bar.liquidity))):
            raise ValueError(f"The Swap tape and aggregate bar disagree at {bar.timestamp}")
    return events


def lp_fee_tape(bars, events, fraction):
    if not 0 < fraction <= 1:
        raise ValueError("Invalid liquidity-provider fee fraction")
    if fraction == 1:
        return bars, events
    return ([replace(bar, fees=bar.fees * fraction) for bar in bars],
            {stamp: [replace(swap, fees=swap.fees * fraction) for swap in group]
             for stamp, group in events.items()})


def protocol_fraction(receipt, proof):
    if (proof["pool"] != receipt["pool"] or proof["first_block"] != receipt["first_block_queried"]
            or proof["last_block"] != receipt["last_block_queried"]):
        raise ValueError("Fee audit does not match the archived pool and block range")
    first, second = proof["opening"]
    if proof["changes"] or proof["opening"] != proof["closing"] or first != second:
        raise ValueError("This tape requires token-specific or changing fee settings")
    if first not in (0, *range(4, 11)):
        raise ValueError("Invalid protocol fee denominator")
    return 1 - 1 / first if first else 1.0


def calibration(bars, start):
    upper, states = market_states(bars, start, Settings())
    prior = sorted(state.hourly_vol_bps for state in states[WINDOW:start])
    lower = prior[floor(.60 * (len(prior) - 1))]
    return lower, upper, states


def next_band(volatility, band, lower, upper):
    if volatility > upper:
        return "wide"
    if volatility < lower:
        return "narrow"
    return band


def observe_hour(entity, bar, previous, events, stop, event_mode):
    """Use endpoint membership for the conservative modeled fee accrual."""
    marks = []
    earned = 0.0
    if event_mode:
        for swap in events:
            state = entity.internal_state
            inside = (entity.is_position and state.price_lower <= previous < state.price_upper
                      and state.price_lower <= swap.pool < state.price_upper)
            earned += observe_pool(entity, swap if inside else replace(swap, fees=0.0, volume=0.0))
            marks.append(mark_position(entity, swap.pool))
            previous = swap.pool
        bar = replace(bar, fees=0.0, volume=0.0)
    earned += observe_pool(entity, bar)
    marks.append(mark_position(entity, bar.reference))
    return earned, marks, min(marks) < stop


def replay(bars, events, start, end, policy, protocol, *, reset_schedule=None, lp_budget=None, min_outside_hours=0, inventory_sink=None):
    if not isinstance(min_outside_hours, int) or min_outside_hours < 0:
        raise ValueError("Invalid outside-range wait")
    if policy not in POLICIES or protocol not in PROTOCOLS:
        raise ValueError("Unknown experiment")
    cost, delay, event_mode = PROTOCOLS[protocol]
    lower, upper, states = calibration(bars[:end], start)
    budget = RiskLimits().lp_budget(INITIAL_CAPITAL) if lp_budget is None else lp_budget
    if not isfinite(budget) or not 0 < budget <= INITIAL_CAPITAL:
        raise ValueError("LP budget must be positive and within total capital")
    reserve = INITIAL_CAPITAL - budget
    entity = make_sleeve(budget, cost_multiplier=cost)
    fills = []
    entity.attach_execution_recorder(lambda action, notional, fee: fills.append((abs(notional), fee)))
    initial_signal = bars[start - 1].timestamp
    delay *= HOUR
    queued = Order(initial_signal, initial_signal + delay, "open", "balanced") if policy != "cash" else None
    band = "balanced"
    last_trade = initial_signal - COOLDOWN
    fees = gas = 0.0
    inventory = execution = 0.0
    last_sleeve = budget
    locked = False
    rows = []
    resets = band_changes = outside_hours = 0
    peak, worst = budget, 0.0
    for index in range(start, end):
        bar = bars[index]
        stamp = bar.timestamp
        current_events = events.get(stamp, ())
        hourly_fees, marks, breach = observe_hour(entity, bar, bars[index - 1].pool, current_events,
                                                  .85 * budget, event_mode)
        outside_hours = outside_hours + 1 if entity.is_position and not entity.is_in_range else 0
        locked |= breach
        fees += hourly_fees
        before_trade = marks[-1]
        inventory += before_trade - last_sleeve - hourly_fees
        for mark in marks:
            peak = max(peak, mark)
            worst = max(worst, 1 - mark / peak)
        attempted = done = signal = None
        fresh = bool(current_events) if event_mode else bar.volume > 0
        if queued and stamp >= queued.due:
            order, queued = queued, None
            attempted, signal = order.action, order.signal
            if (fresh and (order.action == "close" or not locked
                           and abs(log(bar.pool / bar.reference)) <= .025)):
                ok, paid = quoted_execution(entity, bar, order.action, WIDTHS[order.band])
                if ok:
                    done = order.action
                    gas += paid
                    last_trade = stamp
                    if order.action != "close":
                        outside_hours = 0
                        if order.action == "reset":
                            resets += 1
                            band_changes += band != order.band
                        band = order.band
        if locked and entity.is_position and (queued is None or queued.action != "close"):
            queued = Order(stamp, stamp + delay, "close", band)
        elif not locked and queued is None and policy != "cash" and not entity.is_position:
            queued = Order(stamp, stamp + delay, "open", "balanced")
        elif (queued is None and not locked and entity.is_position and policy not in ("passive", "cash")
              and stamp % COOLDOWN == 0 and stamp - last_trade >= COOLDOWN):
            desired = (next_band(states[index].hourly_vol_bps, band, lower, upper)
                       if policy == "adaptive" else policy.rsplit("_", 1)[1])
            outside_reset = not entity.is_in_range and outside_hours >= min_outside_hours
            heuristic_reset = (outside_reset or policy == "periodic_balanced"
                               or policy == "adaptive" and desired != band)
            should_reset = heuristic_reset if reset_schedule is None else stamp in reset_schedule
            if should_reset:
                queued = Order(stamp, stamp + delay, "reset", desired)
        if inventory_sink is not None:
            inventory_sink.append(entity.volatile_amount)
        nav = mark_position(entity, bar.reference)
        execution += nav - before_trade
        last_sleeve = nav
        peak = max(peak, nav)
        worst = max(worst, 1 - nav / peak)
        rows.append({"timestamp": stamp, "sleeve": nav, "nav": reserve + nav, "reserve": reserve,
                     "band": band, "risk_lock": locked, "attempt": attempted, "fill": done,
                     "signal": signal, "queued": queued.action if queued else None})

    # Mandatory modeled terminal liquidation, applied to all funded comparators.
    close, paid = quoted_execution(entity, bar, "close", WIDTHS[band]) if entity.is_position else (True, 0.0)
    value = mark_position(entity, bar.reference)
    execution += value - last_sleeve
    if not isclose(value - budget, fees + inventory + execution, abs_tol=1e-8):
        raise ArithmeticError("LP attribution does not reconcile with terminal wealth")
    worst = max(worst, 1 - value / peak)
    return {"pnl_usdc": value - budget if close else None, "end_mark_usdc": rows[-1]["sleeve"],
            "sleeve_drawdown_pct": 100 * worst, "fees_usdc": fees, "gas_usdc": gas + paid,
            "inventory_revaluation_usdc": inventory, "execution_mark_effect_usdc": execution,
            "trade_fees_usdc": sum(fee for _, fee in fills), "turnover_usdc": sum(size for size, _ in fills),
            "resets": resets, "band_changes": band_changes, "risk_locked": locked,
            "executed": {action: sum(row["fill"] == action for row in rows) for action in ("open", "reset", "close")},
            "calibration_vol_bps": [lower, upper], "ledger_sha256": audit_rows(chain_rows(rows))}, rows


def checks():
    bars = synthetic_market(147, .55, hours=360)
    events = {bar.timestamp: [replace(bar, timestamp=bar.timestamp - 3)] for bar in bars}
    assert next_band(21, "narrow", 10, 20) == "wide"
    assert next_band(15, "wide", 10, 20) == "wide"
    assert next_band(9, "wide", 10, 20) == "narrow"
    for protocol in PROTOCOLS:
        result, rows = replay(bars, events, 120, len(bars), "adaptive", protocol)
        _, prefix = replay(bars, events, 120, 310, "adaptive", protocol)
        assert rows[:len(prefix)] == prefix
        assert result["pnl_usdc"] is not None
        assert all(row["reserve"] == 9_000 for row in rows)
        assert all(row["timestamp"] - row["signal"] == HOUR * PROTOCOLS[protocol][1]
                   for row in rows if row["fill"])
    cash, _ = replay(bars, events, 120, len(bars), "cash", "primary")
    assert cash["pnl_usdc"] == cash["turnover_usdc"] == 0
    sized, rows = replay(bars, events, 120, len(bars), "fixed_balanced", "primary", lp_budget=1500)
    assert all(row["reserve"] == 8500 for row in rows)
    assert isclose(sized["pnl_usdc"], sum(sized[k] for k in (
        "fees_usdc", "inventory_revaluation_usdc", "execution_mark_effect_usdc")), abs_tol=1e-8)
    assert sum(replay(bars, events, 120, len(bars), "adaptive", "primary")[0]["executed"].values()) > 1
    print("Active-path, matched latency, causal prefix and reserve checks passed")


def evaluate(history, event_file, manifest, out, protocol_audit=None):
    receipt = json.loads(manifest.read_text())
    for path, key in ((history, "normalized_sha256"), (event_file, "event_sha256")):
        if sha256(path) != receipt[key]:
            raise ValueError(f"Source manifest mismatch: {path.name}")
    bars = load_history(history)
    events = load_events(event_file, bars)
    if sum(map(len, events.values())) != receipt["swap_logs"]:
        raise ValueError("Swap count does not agree with its manifest")
    month = datetime.fromtimestamp(receipt["train_start_utc_unix"], timezone.utc).strftime("%Y-%m")
    if protocol_audit is not None:
        proof = json.loads(protocol_audit.read_text())[month]
        receipt["lp_fee_fraction"] = protocol_fraction(receipt, proof)
        receipt["protocol_fee_audit_sha256"] = sha256(protocol_audit)
        bars, events = lp_fee_tape(bars, events, receipt["lp_fee_fraction"])
    out.mkdir(parents=True, exist_ok=True)
    first = next(i for i, bar in enumerate(bars) if bar.timestamp >= receipt["train_start_utc_unix"] + 5 * COOLDOWN)
    folds = []
    with (out / "decisions.jsonl").open("w") as journal:
        for left in range(first, len(bars) - FOLD + 1, FOLD):
            right = left + FOLD
            results = {}
            for protocol in PROTOCOLS:
                results[protocol] = {}
                for policy in POLICIES:
                    stats, rows = replay(bars, events, left, right, policy, protocol)
                    results[protocol][policy] = stats
                    if protocol == "primary":
                        for row in chain_rows(rows):
                            journal.write(json.dumps({"fold": left, "policy": policy, **row}) + "\n")
            folds.append({"start": bars[left].timestamp, "end": bars[right - 1].timestamp, "results": results})
    summary = {"month": month, "inputs": receipt, "folds": folds}
    (out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    print(f"Active replay {summary['month']}: {len(folds)} folds and {receipt['swap_logs']} Swap events")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--protocol-audit", type=Path, help="Audited feeProtocol settings for all input months")
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    if args.check:
        checks()
    elif args.input and args.out:
        evaluate(args.input / "history.csv", args.input / "swap_events.csv",
                 args.input / "history_manifest.json", args.out, args.protocol_audit)
    else:
        p.error("Provide --input and --out for an archived evaluation")


if __name__ == "__main__":
    main()
