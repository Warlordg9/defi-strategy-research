"""Run and audit the multi-agent strategy factory on hourly WETH/USDC observations."""

import argparse
import hashlib
import json
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
from importlib.metadata import version
from math import isclose
from pathlib import Path

from backtest_geometry import Policy, backtest, load_history, mark_position, observe_pool
from factory_agents import (
    Order, Proposal, Settings, choose_action, make_sleeve, market_states,
    quoted_execution, score_candidates,
)
from geometry_market import Bar, INITIAL_CAPITAL, WINDOW, feature_series
from run_lp_project import RiskLimits, perf, select_width

ZERO_HASH = "0" * 64


def record_hash(record, predecessor):
    payload = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256((predecessor + "\n" + payload).encode()).hexdigest()


def chain_rows(rows):
    previous = ZERO_HASH
    for sequence, row in enumerate(rows):
        record = {"sequence": sequence, "previous_sha256": previous, **row}
        current = record_hash(record, previous)
        yield {**record, "event_sha256": current}
        previous = current


def audit_rows(rows, expected=None):
    previous = ZERO_HASH
    for index, row in enumerate(rows):
        value = row["event_sha256"]
        record = {key: obj for key, obj in row.items() if key != "event_sha256"}
        if (row["sequence"] != index or row["previous_sha256"] != previous
                or record_hash(record, previous) != value):
            raise ValueError(f"Ledger chain mismatch at record {index}")
        previous = value
    if expected is not None and previous != expected:
        raise ValueError("Ledger head differs from manifest")
    return previous


def replay(bars, start, width, budget, settings, *, switch_enabled=True):
    vol_threshold, states = market_states(bars, start, settings)
    entity = make_sleeve(budget)
    reserve = INITIAL_CAPITAL - budget
    initial = Proposal("passive_v3", "open")
    pending = Order(bars[start - 1].timestamp, initial, width, "initial_passive_position") if budget else None
    locked = False
    mode = "cash"
    rows = []
    orders = Counter()
    for i in range(start, len(bars)):
        bar, state = bars[i], states[i]
        fills = []
        entity.attach_execution_recorder(lambda action, size, fee: fills.append((action, size, fee)))
        earned = observe_pool(entity, bar)
        feed_agrees = abs(state.basis_bps) <= settings.max_basis_bps
        locked |= (feed_agrees and entity.is_position
                   and mark_position(entity, bar.reference) < budget * settings.sleeve_stop_fraction)
        requested, pending = pending, None
        executed, gas, fill_status, switched = False, 0.0, None, False
        if requested:
            if bar.timestamp != requested.signal_utc + 3600:
                fill_status = "unexpected_execution_bar"
            elif not feed_agrees:
                fill_status = "basis_guard"
            elif locked and requested.proposal.action != "close":
                fill_status = "risk_lock"
            else:
                executed, gas = quoted_execution(entity, bar, requested.proposal.action, requested.width)
                fill_status = "filled" if executed else "unfunded_or_inapplicable"
                if executed:
                    orders[requested.proposal.action] += 1
                    target = requested.proposal.strategy
                    switched = mode != target and requested.reason != "initial_passive_position"
                    mode = target
        sleeve = mark_position(entity, bar.reference)
        locked |= feed_agrees and entity.is_position and sleeve < budget * settings.sleeve_stop_fraction
        if locked and entity.is_position and feed_agrees:
            action, reason, n, scores = Proposal("cash", "close"), "sleeve_stop", 0, {}
        elif budget and switch_enabled:
            action, reason, n, scores = choose_action(
                bars[:i + 1], states[:i + 1], entity, width, locked, settings,
            )
        else:
            action, reason, n, scores = None, "guard_only" if budget else "zero_budget", 0, {}
        if action:
            pending = Order(bar.timestamp, action, width * action.width_multiplier, reason)
        if entity.internal_state.cash < -1e-8 or sleeve < -1e-8:
            raise AssertionError("Execution borrowed cash outside the sleeve")

        rows.append({
            "timestamp_utc_unix": bar.timestamp, "nav_usdc": reserve + sleeve,
            "sleeve_nav_usdc": sleeve, "reserve_usd": reserve, "market": asdict(state),
            "mode": mode, "decision_reason": reason, "scenario_count": n, "candidate_scores": scores,
            "queued_order": asdict(pending) if pending else None,
            "received_order": asdict(requested) if requested else None,
            "fill_status": fill_status, "switch": switched, "risk_locked": locked,
            "lp_fees_usdc": earned, "gas_usdc": gas,
            "swap_cost_usdc": sum(cost for _, _, cost in fills),
            "turnover_usdc": sum(size for _, size, _ in fills),
        })
    return rows, orders, vol_threshold


def summarize(bars, start, width, budget, rows, orders, vol_threshold, settings, input_info):
    totals = [sum(row[key] for row in rows) for key in
              ("lp_fees_usdc", "swap_cost_usdc", "gas_usdc", "turnover_usdc")]
    stats = perf(rows, *totals, orders["reset"])
    signals = feature_series(bars)
    baseline_series = {}
    comparisons = {}
    for name, do_reset in (("passive_v3", False), ("tau_reset", True)):
        ledger = []
        result = backtest(bars, signals, Policy(name, width, reset=do_reset), start,
                          journal=ledger, lp_budget=budget)
        comparisons[name] = perf(ledger, result.lp_fees, result.swap_cost, result.gas,
                                 result.turnover, result.resets)
        baseline_series[name] = [row["nav_usdc"] for row in ledger]
    comparisons["cash"] = {"net_pnl_usdc": 0.0, "return_pct": 0.0, "drawdown_pct": 0.0}
    baseline_series["cash"] = [INITIAL_CAPITAL] * len(rows)
    control, control_orders, _ = replay(bars, start, width, budget, settings, switch_enabled=False)
    control_totals = [sum(row[key] for row in control) for key in
                      ("lp_fees_usdc", "swap_cost_usdc", "gas_usdc", "turnover_usdc")]
    comparisons["passive_guarded_v3"] = perf(control, *control_totals, control_orders["reset"])
    baseline_series["passive_guarded_v3"] = [row["nav_usdc"] for row in control]
    return {
        "fractal_defi": version("fractal-defi"), "input": input_info,
        "start_utc": rows[0]["timestamp_utc_unix"], "end_utc": rows[-1]["timestamp_utc_unix"],
        "width": width, "regime_training_high_vol_bps": vol_threshold, "settings": asdict(settings),
        "reserve_usd": INITIAL_CAPITAL - budget, "initial_sleeve_usdc": budget,
        "switches": sum(row["switch"] for row in rows), "orders": dict(orders),
        "regimes": dict(Counter(row["market"]["regime"] for row in rows)),
        "decisions": dict(Counter(row["decision_reason"] for row in rows)),
        "factory": stats, "benchmarks": comparisons, "baseline_series": baseline_series,
    }


def demo_market():
    """Acceptance fixture with a profitable reset, then a loss triggering the stop."""
    rows = []
    for i in range(24 * 32):
        spot = 2500.0 if i < 12 * 37 + 8 else 2780.0 if i < 12 * 54 else 300.0
        # Stop fee accrual shortly after the reset so cash fees cannot mask the fixture's loss.
        fees = 1500.0 if i < 12 * 42 else 0.0
        rows.append(Bar(1_735_689_600 + i * 3600, spot, spot, 0.0,
                        fees / 0.003, fees, 1e17))
    return rows


def checks():
    settings = Settings()
    good = score_candidates({"open": [2.0] * 12, "close": [-3.0] * 12}, settings)
    assert good["open"]["lower_net_usdc"] == 2 and good["close"]["lower_net_usdc"] == -3
    bars = demo_market()
    start = 12 * 35
    budget = RiskLimits().lp_budget(INITIAL_CAPITAL)
    rows, orders, _ = replay(bars, start, 0.025, budget, settings)
    assert orders["open"] == 1 and orders["reset"] > 0 and orders["close"] == 1, orders
    _, guard_orders, _ = replay(bars, start, 0.025, budget, settings, switch_enabled=False)
    assert guard_orders["open"] == 1 and not guard_orders["reset"] and guard_orders["close"] == 1, guard_orders
    assert any(row["decision_reason"] == "sleeve_stop" for row in rows)
    assert rows[-1]["risk_locked"] and rows[-1]["mode"] == "cash"
    assert all(row["reserve_usd"] == 9_000 and isclose(
        row["nav_usdc"], row["sleeve_nav_usdc"] + row["reserve_usd"]
    ) for row in rows)
    for row in rows:
        if row["fill_status"] == "filled":
            assert row["timestamp_utc_unix"] - row["received_order"]["signal_utc"] == 3600
    prefix, _, _ = replay(bars[:-30], start, 0.025, budget, settings)
    assert prefix == rows[:len(prefix)]
    prefixed = list(chain_rows(rows))
    assert audit_rows(prefixed, prefixed[-1]["event_sha256"]) == prefixed[-1]["event_sha256"]
    altered = [dict(row) for row in prefixed]
    altered[4]["nav_usdc"] += 1
    try:
        audit_rows(altered)
    except ValueError:
        pass
    else:
        raise AssertionError("The audit accepted an altered NAV")
    disagreement = list(bars)
    disagreement[start] = replace(bars[start], pool=1.1 * bars[start].pool)
    blocked, _, _ = replay(disagreement[:start + 2], start, 0.025, budget, settings)
    assert blocked[0]["fill_status"] == "basis_guard" and blocked[0]["mode"] == "cash"
    print("Both transitions, regime evidence, delayed fills, prefix causality, reserve and ledger passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--history", type=Path)
    source.add_argument("--demo", action="store_true")
    source.add_argument("--check", action="store_true")
    source.add_argument("--audit", type=Path)
    parser.add_argument("--expect-v3-sha256")
    parser.add_argument("--expect-head")
    parser.add_argument("--test-start", default="2025-01-16")
    parser.add_argument("--out", type=Path, default=Path("runs/strategy-factory"))
    args = parser.parse_args()
    if args.check:
        checks()
        return
    if args.audit:
        with args.audit.open() as stream:
            print(audit_rows((json.loads(line) for line in stream), args.expect_head))
        return
    budget = RiskLimits().lp_budget(INITIAL_CAPITAL)
    if args.demo:
        bars, start, width = demo_market(), 12 * 35, 0.025
        input_info = {"data_kind": "synthetic_acceptance_fixture"}
    else:
        digest = hashlib.sha256(args.history.read_bytes()).hexdigest()
        if args.expect_v3_sha256 and digest != args.expect_v3_sha256:
            parser.error("Input SHA-256 disagrees with the manifest")
        bars = load_history(args.history)
        timestamp = int(datetime.strptime(args.test_start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        start = next((i for i, bar in enumerate(bars) if bar.timestamp == timestamp), None)
        if start is None or start <= WINDOW + 2 or start >= len(bars) - 1:
            parser.error("Test start must leave a warmup and at least two evaluation marks")
        width = select_width(bars, feature_series(bars), start, budget)
        input_info = {"data_kind": "historical_hourly", "sha256": digest}
    settings = Settings()
    rows, orders, threshold = replay(bars, start, width, budget, settings)
    summary = summarize(bars, start, width, budget, rows, orders, threshold, settings, input_info)
    summary["ledger_head_sha256"] = audit_rows(chain_rows(rows))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    with (args.out / "decisions.jsonl").open("w") as stream:
        for record in chain_rows(rows):
            stream.write(json.dumps(record, allow_nan=False) + "\n")
    stats = {k: v for k, v in summary.items() if k != "baseline_series"}
    print(json.dumps(stats, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
