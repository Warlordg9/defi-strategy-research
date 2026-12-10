"""Replay a reserve-constrained WETH/USDC liquidity strategy and its controls."""

import argparse
import csv
import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from importlib.metadata import version
from math import ceil, isclose, isfinite, sqrt
from pathlib import Path
from statistics import mean, median, stdev

from fractal.core.entities import UniswapV2LPConfig, UniswapV2LPEntity, UniswapV2LPGlobalState

from backtest_geometry import (
    LOG_TICK, SLIPPAGE, TICK_SPACING, Policy, backtest, csv_rows, drawdown,
    load_history, mark_position, observe_pool, reset_position,
)
from geometry_market import Bar, INITIAL_CAPITAL, POOL_FEE, WINDOW, feature_series, synthetic_market


@dataclass(frozen=True)
class RiskLimits:
    max_fraction: float = 0.10
    floor_usd: float = 8_000.0
    reserve_recovery: float = 0.95

    def lp_budget(self, initial_capital):
        if (not 0 <= self.max_fraction <= 1 or not 0 < self.reserve_recovery <= 1
                or not isfinite(self.floor_usd) or self.floor_usd < 0):
            raise ValueError("Invalid risk limits")
        minimum_reserve = self.floor_usd / self.reserve_recovery
        if initial_capital < minimum_reserve:
            raise ValueError("The opening capital cannot fund the stressed reserve floor")
        return min(initial_capital * self.max_fraction, initial_capital - minimum_reserve)


@dataclass(frozen=True)
class ResetRule:
    horizon_hours: int = 12
    scenarios: int = 14
    downside_weight: float = 0.50
    minimum_edge_usdc: float = 0.50

    def __call__(self, past, entity, width):
        needed = self.horizon_hours * self.scenarios
        if len(past) <= needed:
            return "hold_insufficient_history", None, None
        current = past[-1]
        deltas = []
        first = len(past) - 1 - needed
        for start in range(first, len(past) - 1, self.horizon_hours):
            anchor = past[start]
            hold, reset = deepcopy(entity), deepcopy(entity)
            hold.attach_execution_recorder(None)
            reset.attach_execution_recorder(None)
            for offset, old in enumerate(past[start + 1:start + self.horizon_hours + 1]):
                scenario_bar = replace(
                    old, pool=current.pool * old.pool / anchor.pool,
                    reference=current.reference * old.reference / anchor.reference,
                )
                observe_pool(hold, scenario_bar)
                observe_pool(reset, scenario_bar)
                if offset == 0:
                    reset_position(reset, scenario_bar.pool, width)
            deltas.append(mark_position(reset, scenario_bar.reference) -
                          mark_position(hold, scenario_bar.reference))
        center = median(deltas)
        downside = mean(sorted(deltas)[:ceil(len(deltas) / 4)])
        score = center + self.downside_weight * min(downside, 0)
        action = "reset_has_edge" if score > self.minimum_edge_usdc else "hold_insufficient_edge"
        return action, center, downside


def perf(rows, lp_fees, swap_cost, gas, turnover, resets):
    nav = [row["nav_usdc"] for row in rows]
    daily = [INITIAL_CAPITAL, *nav[24::24]]
    returns = [b / a - 1 for a, b in zip(daily, daily[1:])]
    sigma = stdev(returns) if len(returns) > 1 else 0
    days = (rows[-1]["timestamp_utc_unix"] - rows[0]["timestamp_utc_unix"]) / 86_400
    return {
        "final_nav_usdc": nav[-1],
        "net_pnl_usdc": nav[-1] - INITIAL_CAPITAL,
        "return_pct": 100 * (nav[-1] / INITIAL_CAPITAL - 1),
        "annualized_return_pct": 100 * ((nav[-1] / INITIAL_CAPITAL) ** (365 / days) - 1) if days else None,
        "daily_sharpe_rf_zero": sqrt(365) * mean(returns) / sigma if sigma else None,
        "drawdown_pct": drawdown(nav),
        "resets": resets, "lp_fees_usdc": lp_fees,
        "swap_cost_usdc": swap_cost, "gas_usdc": gas, "turnover_usdc": turnover,
    }


def evaluate_v3(bars, signal, start, budget, width, rule, gas):
    candidates = [
        (Policy("reserve_passive_v3", width, reset=False), None),
        (Policy("reserve_fixed_reset", width), None),
        (Policy("reserve_selective_reset", width), rule),
        (Policy("reserve_tau90_reference", 90 * TICK_SPACING * LOG_TICK), None),
    ]
    journals, stats = {}, {}
    for policy, gate in candidates:
        rows = []
        result = backtest(bars, signal, policy, start, gas, rows, lp_budget=budget, reset_gate=gate)
        stats[policy.name] = perf(rows, result.lp_fees, result.swap_cost, result.gas,
                                  result.turnover, result.resets)
        stats[policy.name]["declined_resets"] = sum(
            row["decision"].startswith("hold_insufficient") for row in rows
        )
        stats[policy.name]["in_range_pct"] = result.in_range_pct
        journals[policy.name] = rows
    return stats, journals


def matched_hold(bars, passive_open, gas):
    cash = passive_open["reserve_usd"] + passive_open["stable_usdc"] + passive_open["sleeve_cash_usdc"]
    weth = passive_open["volatile_weth"]
    rows = [
        {"timestamp_utc_unix": bar.timestamp, "nav_usdc": cash + weth * bar.reference}
        for bar in bars
    ]
    return perf(rows, 0.0, passive_open["swap_cost_usdc"], gas, passive_open["swapped_usdc"], 0), rows


def replay_v2(bars, history, budget, gas_multiplier):
    with history.open(newline="") as stream:
        raw = list(csv.DictReader(stream))
    data = {int(row["timestamp"]): (
        float(row["reserve_usdc"]), float(row["reserve_weth"]), float(row["total_supply"]),
    ) for row in raw}
    if len(data) != len(raw) or any(bar.timestamp not in data for bar in bars):
        raise ValueError("V2 history needs one observation per comparison timestamp")
    if any(not all(isfinite(x) and x > 0 for x in row) for row in data.values()):
        raise ValueError("V2 reserves and supply must be positive finite values")

    config = UniswapV2LPConfig(pool_fee_rate=POOL_FEE, slippage_pct=SLIPPAGE,
                               token0_decimals=6, token1_decimals=18, fees_compounding_model="compound")
    entity = UniswapV2LPEntity(config)
    trades = []
    entity.attach_execution_recorder(lambda action, size, fee: trades.append((size, fee)))
    gas = 3 * gas_multiplier if budget > 3 * gas_multiplier else 0.0
    reserve = INITIAL_CAPITAL - budget
    entity.action_deposit(budget - gas)
    rows = []
    for index, bar in enumerate(bars):
        quote, base, supply = data[bar.timestamp]
        entity.update_state(UniswapV2LPGlobalState(
            price=quote / base, tvl=2 * quote, liquidity=supply, fees=0,
        ))
        if index == 0 and budget > 3 * gas_multiplier:
            entity.action_open_position(entity.internal_state.cash)
        rows.append({"timestamp_utc_unix": bar.timestamp,
                     "nav_usdc": reserve + mark_position(entity, bar.reference)})
    turnover = sum(size for size, _ in trades)
    swap_cost = sum(fee for _, fee in trades)
    return perf(rows, None, swap_cost, gas, turnover, 0), rows


def select_width(bars, signal, stop, budget):
    widths = (0.10, 0.05, 0.025, 0.012)
    return max(widths, key=lambda width: backtest(
        bars[:stop], signal[:stop], Policy("train", width), lp_budget=budget,
    ).return_pct)


def write_run(out, bars, start, width, budget, rule, gas, v2=None):
    signal = feature_series(bars)
    stats, journals = evaluate_v3(bars, signal, start, budget, width, rule, gas)
    opening = journals["reserve_passive_v3"][0]
    stats["reserve_matched_hold"], hold_rows = matched_hold(
        bars[start:], opening, stats["reserve_passive_v3"]["gas_usdc"],
    )
    nav_only = {"reserve_matched_hold": hold_rows}
    if v2:
        stats["reserve_passive_v2"], nav_only["reserve_passive_v2"] = replay_v2(
            bars[start:], v2, budget, gas,
        )
    decisions = [row for rows in journals.values() for row in rows]
    reserve = INITIAL_CAPITAL - budget
    if not all(row["reserve_usd"] == reserve and row["sleeve_cash_usdc"] >= -1e-8
               and isclose(row["nav_usdc"], reserve + row["sleeve_nav_usdc"]) for row in decisions):
        raise AssertionError("Reserve or sleeve reconciliation failed")
    fills = [row for row in decisions if row["signal_utc_unix"] is not None]
    if not all(row["timestamp_utc_unix"] - row["signal_utc_unix"] == 3600 for row in fills):
        raise AssertionError("Every attempted operation must follow its signal by one bar")
    csv_rows(out / "decisions.csv", decisions)
    nav_rows = [
        {"policy": name, "timestamp_utc_unix": row["timestamp_utc_unix"], "nav_usdc": row["nav_usdc"]}
        for name, rows in (journals | nav_only).items() for row in rows
    ]
    csv_rows(out / "nav.csv", nav_rows)
    return stats


def checks():
    assert RiskLimits().lp_budget(10_000) == 1_000
    assert isclose(RiskLimits(max_fraction=0.6).lp_budget(10_000), 10_000 - 8_000 / .95)
    market = synthetic_market(17, 0.55, 96)
    signal = feature_series(market)
    fixed, gated = [], []
    budget = RiskLimits().lp_budget(INITIAL_CAPITAL)
    policy = Policy("test", .012)
    unconditional = backtest(market, signal, policy, journal=fixed, lp_budget=budget)
    conservative = backtest(
        market, signal, policy, journal=gated, lp_budget=budget,
        reset_gate=ResetRule(minimum_edge_usdc=1e6, horizon_hours=6, scenarios=4),
    )
    assert unconditional.resets > 0 and conservative.resets == 0
    assert any(row["decision"] == "hold_insufficient_edge" for row in gated)
    assert all(row["reserve_usd"] == 9_000 and row["sleeve_cash_usdc"] >= 0 for row in gated)
    checks_with_future = []
    backtest(market[:-12], signal[:-12], policy, journal=checks_with_future, lp_budget=budget,
             reset_gate=ResetRule(minimum_edge_usdc=1e6, horizon_hours=6, scenarios=4))
    assert checks_with_future == gated[:len(checks_with_future)]

    fee_stress = [
        Bar(1_735_689_600 + hour * 3600, spot, spot, 0, 1_000_000, 3_000, 1e17)
        for hour in range(70) for spot in [2500 if hour < 54 else 2700]
    ]
    accepted = []
    trade = backtest(
        fee_stress, feature_series(fee_stress), policy, journal=accepted,
        lp_budget=budget, reset_gate=ResetRule(horizon_hours=6, scenarios=4),
    )
    assert trade.resets == 1
    assert any(row["decision"] == "reset_has_edge" for row in accepted)
    print("Fixed reserve, delayed execution, causal replay and both reset decisions verified")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--expect-v3-sha256")
    parser.add_argument("--v2", type=Path)
    parser.add_argument("--test-start", default="2025-01-16")
    parser.add_argument("--out", type=Path, default=Path("runs/lp-project"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        checks()
        return
    if args.history is None:
        parser.error("--history is required for a historical run")
    digest = sha256(args.history)
    if args.expect_v3_sha256 and args.expect_v3_sha256 != digest:
        parser.error("V3 dataset digest does not match the recorded input")
    bars = load_history(args.history)
    test_timestamp = int(datetime.strptime(args.test_start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    start = next((i for i, bar in enumerate(bars) if bar.timestamp == test_timestamp), None)
    if start is None or start <= WINDOW + 2 or start >= len(bars) - 1:
        parser.error("test date must leave enough training history and at least two test marks")
    limits = RiskLimits()
    budget = limits.lp_budget(INITIAL_CAPITAL)
    width = select_width(bars, feature_series(bars), start, budget)
    rule = ResetRule()
    args.out.mkdir(parents=True, exist_ok=True)
    stats = write_run(args.out, bars, start, width, budget, rule, 1, args.v2)
    sensitivity = {}
    for gas in (0, 3):
        case = args.out / f"gas-{gas}x"
        case.mkdir(exist_ok=True)
        sensitivity[str(gas)] = write_run(case, bars, start, width, budget, rule, gas, args.v2)
    summary = {
        "fractal_defi": version("fractal-defi"), "v3_sha256": digest,
        "v2_sha256": sha256(args.v2) if args.v2 else None,
        "test_start_utc_unix": test_timestamp, "last_mark_utc_unix": bars[-1].timestamp,
        "initial_capital_usd": INITIAL_CAPITAL,
        "initial_lp_budget_usdc": budget, "external_reserve_usd": INITIAL_CAPITAL - budget,
        "limits": asdict(limits), "reset_rule": asdict(rule), "calibrated_log_half_width": width,
        "results": stats, "gas_sensitivity": sensitivity,
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    for name, result in stats.items():
        print(f"{name}: {result['return_pct']:+.4f}%  resets={result['resets']} "
              f"max_dd={result['drawdown_pct']:.4f}%  held={result.get('declined_resets', '-')}")


if __name__ == "__main__":
    main()
