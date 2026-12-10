"""Calibrate and compare small Uniswap V3 LP policies with Fractal accounting."""

import argparse
import csv
import json
from dataclasses import asdict, dataclass, fields
from importlib.metadata import version
from math import ceil, exp, floor, isfinite, log, log1p, sqrt
from pathlib import Path
from random import Random
from statistics import mean, median

from fractal.core.entities import UniswapV3LPConfig, UniswapV3LPEntity, UniswapV3LPGlobalState

from geometry_market import Bar, INITIAL_CAPITAL, POOL_FEE, WINDOW, feature_series, features, synthetic_market

LOG_TICK = log1p(0.0001)
TICK_SPACING = 60
SLIPPAGE = 0.0005
SPEEDS = (0.20, 0.55, 0.95)
GAS_MULTIPLIERS = (0.0, 1.0, 3.0)


@dataclass(frozen=True)
class Policy:
    name: str
    width: float
    adaptive: bool = False
    lag_weight: float = 0.0
    area_weight: float = 0.0
    reset: bool = True

    def half_width(self, feature):
        if not self.adaptive:
            return self.width
        vol_width = self.width * sqrt(12) * feature.volatility
        factor = exp(self.lag_weight * feature.lag + self.area_weight * feature.area)
        return min(0.14, max(0.009, vol_width * factor))


@dataclass(frozen=True)
class Result:
    return_pct: float
    drawdown_pct: float
    resets: int
    lp_fees: float
    swap_cost: float
    gas: float
    turnover: float
    in_range_pct: float


def tick_bounds(price, width):
    """Round outward in standard token1/token0 ticks, then invert to USDC/WETH."""
    mid = log(10**12 / price) / LOG_TICK
    tick_width = width / LOG_TICK
    low = floor((mid - tick_width) / TICK_SPACING) * TICK_SPACING
    high = ceil((mid + tick_width) / TICK_SPACING) * TICK_SPACING
    return 10**12 * exp(-high * LOG_TICK), 10**12 * exp(-low * LOG_TICK)


def drawdown(values):
    peak = INITIAL_CAPITAL
    maximum = 0.0
    for value in values:
        peak = max(peak, value)
        maximum = max(maximum, 1 - value / peak)
    return 100 * maximum


def mark_position(entity, reference):
    return entity.internal_state.cash + entity.stable_amount + entity.volatile_amount * reference


def observe_pool(entity, bar):
    cash_before = entity.internal_state.cash
    entity.update_state(UniswapV3LPGlobalState(
        price=bar.pool, tvl=0, volume=bar.volume, fees=bar.fees, liquidity=bar.liquidity,
    ))
    return entity.internal_state.cash - cash_before


def reset_position(entity, spot, width):
    gas = 0.0
    closed = entity.is_position
    if closed:
        exit_gas = entity.gas_cost_per_burn + entity.gas_cost_per_collect
        after_swap = mark_position(entity, spot * (1 - entity.effective_fee_rate))
        if after_swap < exit_gas:
            return False, 0.0
        entity.action_close_position()
        gas += exit_gas
    investable = entity.internal_state.cash - entity.gas_cost_per_mint
    if investable > 0:
        lower, upper = tick_bounds(spot, width)
        entity.action_open_position(investable, lower, upper)
        gas += entity.gas_cost_per_mint
    return closed, gas


def backtest(bars, signal, policy, start=WINDOW + 1, gas_multiplier=1, journal=None,
             *, lp_budget=INITIAL_CAPITAL, reset_gate=None):
    if start <= WINDOW or len(bars) <= start:
        raise ValueError("Backtest requires a prior signal window and at least one execution bar")
    if not 0 <= lp_budget <= INITIAL_CAPITAL:
        raise ValueError("LP budget must be within initial capital")
    reserve = INITIAL_CAPITAL - lp_budget
    config = UniswapV3LPConfig(
        token0_decimals=6, token1_decimals=18, notional_side="token0",
        pool_fee_rate=POOL_FEE, slippage_pct=SLIPPAGE, fee_model="aggregate",
        gas_cost_per_mint=3 * gas_multiplier, gas_cost_per_burn=2 * gas_multiplier,
        gas_cost_per_collect=1 * gas_multiplier,
    )
    entity = UniswapV3LPEntity(config)
    entity.action_deposit(lp_budget)
    trades = []
    entity.attach_execution_recorder(lambda action, size, fee: trades.append((action, size, fee)))

    marks = []
    fees = gas = 0.0
    resets = active = 0
    pending = (bars[start - 1].timestamp, policy.half_width(signal[start - 1])) if lp_budget else None
    for index in range(start, len(bars)):
        bar = bars[index]
        earned = observe_pool(entity, bar)
        fees += earned
        executed_signal = None
        actions_before = len(trades)
        if pending is not None:
            executed_signal, width = pending
            pending = None
            if executed_signal >= bar.timestamp:
                raise ValueError("Signal must strictly precede execution")
            closed, gas_paid = reset_position(entity, bar.pool, width)
            resets += closed
            gas += gas_paid

        inside = entity.is_in_range
        active += int(inside)
        decision = "inside_range" if inside else "passive_or_inactive"
        median_edge = downside_edge = None
        if policy.reset and entity.is_position and not inside:
            width = policy.half_width(signal[index])
            if reset_gate is None:
                decision = "boundary_exit"
            else:
                decision, median_edge, downside_edge = reset_gate(bars[:index + 1], entity, width)
            if decision in ("boundary_exit", "reset_has_edge"):
                pending = (bar.timestamp, width)
        sleeve_nav = mark_position(entity, bar.reference)
        value = reserve + sleeve_nav
        marks.append(value)
        if journal is not None:
            filled = trades[actions_before:]
            journal.append({
                "policy": policy.name, "timestamp_utc_unix": bar.timestamp,
                "reference_usdc_per_weth": bar.reference, "pool_usdc_per_weth": bar.pool,
                "nav_usdc": value, "range_lower": entity.internal_state.price_lower,
                "range_upper": entity.internal_state.price_upper,
                "reserve_usd": reserve, "sleeve_nav_usdc": sleeve_nav,
                "sleeve_cash_usdc": entity.internal_state.cash,
                "stable_usdc": entity.stable_amount, "volatile_weth": entity.volatile_amount,
                "decision": decision, "median_edge_usdc": median_edge,
                "downside_edge_usdc": downside_edge,
                "signal_utc_unix": executed_signal, "queued": pending is not None,
                "area": signal[index].area, "lag": signal[index].lag,
                "lp_fees_usdc": earned, "gas_cumulative_usdc": gas,
                "swapped_usdc": sum(amount for _, amount, _ in filled),
                "swap_cost_usdc": sum(cost for _, _, cost in filled),
                "actions": ",".join(action for action, _, _ in filled),
            })
    return Result(
        100 * (marks[-1] / INITIAL_CAPITAL - 1), drawdown(marks), resets, fees,
        sum(cost for _, _, cost in trades), gas, sum(size for _, size, _ in trades),
        100 * active / len(marks),
    )


def hold(bars, start, gas_multiplier):
    traded = INITIAL_CAPITAL / 2
    fee = traded * (POOL_FEE + SLIPPAGE)
    gas = 2 * gas_multiplier
    weth = (traded - fee) / bars[start].pool
    nav = [INITIAL_CAPITAL - traded - gas + weth * bar.reference for bar in bars[start:]]
    return Result(100 * (nav[-1] / INITIAL_CAPITAL - 1), drawdown(nav), 0, 0, fee, gas, traded, 0)


def calibrate(paths):
    def score(policy):
        return mean(backtest(b, f, policy).return_pct for b, f in paths)

    fixed = max((Policy("fixed", width) for width in (0.012, 0.025, 0.05, 0.10)), key=score)
    vol = max((Policy("vol", width, True) for width in (0.8, 1.5, 2.5, 4.0)), key=score)
    weights = (0, 0.35, -0.35, 0.7, -0.7)
    lag = max((Policy("vol_lag", vol.width, True, weight) for weight in weights), key=score)
    geo = max((Policy("vol_area", vol.width, True, area_weight=weight) for weight in weights), key=score)
    combined = max((
        Policy("vol_lag_area", vol.width, True, lag.lag_weight, weight) for weight in weights
    ), key=score)
    return [fixed, Policy("passive_v3", fixed.width, reset=False), vol, lag, geo, combined]


def evaluate(bars, signal, policies, start=WINDOW + 1, gas_multiplier=1, journal=None):
    estimates = {p.name: backtest(bars, signal, p, start, gas_multiplier, journal) for p in policies}
    estimates["hold_50_50"] = hold(bars, start, gas_multiplier)
    return estimates


def csv_rows(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def paired(differences):
    random = Random(1401)
    draws = sorted(mean(random.choices(differences, k=len(differences))) for _ in range(2_000))
    return {
        "mean_pp": mean(differences), "median_pp": median(differences),
        "ci95_pp": [draws[50], draws[1949]],
        "wins": sum(d > 1e-10 for d in differences), "paths": len(differences),
    }


def run_synthetic(out):
    def path(seed, speed):
        bars = synthetic_market(seed, speed)
        return bars, feature_series(bars)

    policies = calibrate([path(seed, speed) for speed in SPEEDS for seed in range(1, 13)])
    rows = []
    journal = []
    for speed in SPEEDS:
        for seed in range(1001, 1025):
            bars, signal = path(seed, speed)
            for gas in GAS_MULTIPLIERS:
                record = journal if gas == 1 and seed == 1001 and speed == 0.55 else None
                scores = evaluate(bars, signal, policies, gas_multiplier=gas, journal=record)
                rows.extend({
                    "seed": seed, "arb_speed": speed, "gas_multiplier": gas,
                    "policy": name, **asdict(value),
                } for name, value in scores.items())
    csv_rows(out / "synthetic_paths.csv", rows)
    csv_rows(out / "synthetic_journal.csv", journal)

    summary = {}
    for speed in SPEEDS:
        for gas in GAS_MULTIPLIERS:
            subset = [row for row in rows if row["gas_multiplier"] == gas and row["arb_speed"] == speed]
            estimates = {
                name: [row for row in subset if row["policy"] == name]
                for name in dict.fromkeys(row["policy"] for row in subset)
            }
            summary[f"speed={speed},gas={gas}"] = {
                "mean": {
                    name: {f.name: mean(x[f.name] for x in values) for f in fields(Result)}
                    for name, values in estimates.items()
                },
                "area_minus_vol": paired([
                    g["return_pct"] - base["return_pct"]
                    for g, base in zip(estimates["vol_area"], estimates["vol"], strict=True)
                ]),
                "area_on_top_of_lag": paired([
                    g["return_pct"] - base["return_pct"]
                    for g, base in zip(estimates["vol_lag_area"], estimates["vol_lag"], strict=True)
                ]),
            }
    return {"policies": [asdict(p) for p in policies], "groups": summary}


def load_history(history):
    with history.open(newline="") as stream:
        bars = [Bar(int(row["timestamp"]), *(float(row[f.name]) for f in fields(Bar)[1:]))
                for row in csv.DictReader(stream)]
    if not bars or any(b.timestamp - a.timestamp != 3600 for a, b in zip(bars, bars[1:])):
        raise ValueError("Historical input must be a non-empty, contiguous hourly series")
    for bar in bars:
        values = (bar.reference, bar.pool, bar.signed_flow, bar.volume, bar.fees, bar.liquidity)
        if (not all(isfinite(x) for x in values) or min(bar.reference, bar.pool, bar.liquidity) <= 0
                or min(bar.volume, bar.fees) < 0 or abs(bar.signed_flow) > bar.volume + 1e-6):
            raise ValueError(f"Bad observation at {bar.timestamp}")
    return bars


def run_history(out, history, split):
    bars = load_history(history)
    split_index = next(i for i, b in enumerate(bars) if b.timestamp == split)
    signal = feature_series(bars)
    policies = calibrate([(bars[:split_index], signal[:split_index])])
    journal = []
    results = evaluate(bars, signal, policies, start=split_index, journal=journal)
    csv_rows(out / "history_journal.csv", journal)
    return {
        "calibration_start_utc_unix": bars[0].timestamp,
        "test_start_utc_unix": split, "last_mark_utc_unix": bars[-1].timestamp,
        "bars": len(bars), "policies": [asdict(p) for p in policies],
        "results": {name: asdict(value) for name, value in results.items()},
        "cost_sensitivity": {
            str(gas): {name: asdict(value) for name, value in
                       evaluate(bars, signal, policies, start=split_index, gas_multiplier=gas).items()}
            for gas in (0, 3)
        },
    }


def check():
    forward = features([1, 0], [0, 1])
    backward = features([0, 1], [1, 0])
    assert forward.area > 0 and backward.area == -forward.area
    lower, upper = tick_bounds(2_500.0, 0.02)
    assert lower < 2_500 * exp(-0.02) < 2_500 * exp(0.02) < upper
    bars = synthetic_market(17, 0.55, 96)
    faster = synthetic_market(17, 0.95, 96)
    assert [b.reference for b in bars] == [b.reference for b in faster]
    assert [b.pool for b in bars] != [b.pool for b in faster]
    journal = []
    score = backtest(bars, feature_series(bars), Policy("check", 0.012), journal=journal)
    assert score.resets > 0 and score.lp_fees > 0
    fills = [row for row in journal if row["actions"]]
    assert all(row["signal_utc_unix"] == row["timestamp_utc_unix"] - 3600 for row in fills)
    assert abs(sum(row["swap_cost_usdc"] for row in journal) - score.swap_cost) < 1e-8
    print("Geometry, paired market shocks, execution timing and swap ledger checks passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("runs/geometry"))
    parser.add_argument("--history", type=Path)
    parser.add_argument("--split", type=int, help="first holdout mark as UNIX seconds")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        check()
        return
    if args.history and args.split is None:
        parser.error("--history requires --split")
    args.out.mkdir(parents=True, exist_ok=True)
    name = "history" if args.history else "synthetic"
    summary = (run_history(args.out, args.history, args.split) if args.history
               else run_synthetic(args.out))
    summary["fractal_defi"] = version("fractal-defi")
    summary["mode"] = name
    output = args.out / (name + "_summary.json")
    output.write_text(json.dumps(summary, indent=2) + "\n")
    print(output)


if __name__ == "__main__":
    main()
