"""Replay LP, spot–perpetual and perpetual spreads with one cash ledger."""

import argparse
import csv
import hashlib
import json
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from math import isclose, isfinite
from pathlib import Path

from backtest_geometry import load_history
from course_entities import AB, BA, CASH, CARRY, LP, RESET, Market, Sleeve, Terms
from factory_agents import Settings, market_states, score_candidates
from geometry_market import Bar, INITIAL_CAPITAL, WINDOW, feature_series
from run_lp_project import RiskLimits, perf, select_width
from run_strategy_factory import audit_rows, chain_rows

ROUTES = (LP, CARRY, AB, BA, CASH)
COOLDOWN_HOURS = 24


def load_tape(history, basis):
    bars = load_history(history)
    with basis.open(newline="") as stream:
        tape = list(csv.DictReader(stream))
    if len(tape) not in (len(bars), len(bars) - 1):
        raise ValueError("LP and basis tape lengths disagree")
    market = []
    for bar, row in zip(bars[:len(tape)], tape, strict=True):
        if bar.timestamp != int(row["timestamp"]):
            raise ValueError("LP and basis timestamps disagree")
        mark_a, rate_a = float(row["mark_a"]), float(row["funding_a"])
        if bool(row["mark_b"]) != bool(row["funding_b"]):
            raise ValueError("Partial quote / funding observation")
        mark_b = float(row["mark_b"]) if row["mark_b"] else None
        rate_b = float(row["funding_b"]) if row["funding_b"] else 0.0
        if not (isfinite(mark_a) and mark_a > 0 and isfinite(rate_a) and abs(rate_a) < 1
                and (mark_b is None or isfinite(mark_b) and mark_b > 0)
                and isfinite(rate_b) and abs(rate_b) < 1):
            raise ValueError("Invalid mark or funding value")
        market.append(Market(bar, mark_a, rate_a, mark_b, rate_b))
    if len({m.mark_b is not None for m in market}) != 1:
        raise ValueError("Second venue coverage cannot start or stop within a tape")
    return market


def rebase(anchor, here, future):
    def leg(start, present, next_mark):
        return present * next_mark / start if None not in (start, present, next_mark) else None

    lp = replace(future.lp, pool=here.lp.pool * future.lp.pool / anchor.lp.pool,
                 reference=here.lp.reference * future.lp.reference / anchor.lp.reference)
    return replace(future, lp=lp, mark_a=leg(anchor.mark_a, here.mark_a, future.mark_a),
                   mark_b=leg(anchor.mark_b, here.mark_b, future.mark_b))


def evidence(market, states, index, portfolio, targets, width, settings):
    now = market[index]
    period = settings.horizon
    mature = [j for j in range(WINDOW, index - period + 1, period)
              if j >= index - settings.scenario_lookback_hours
              and states[j].regime == states[index].regime]
    if len(mature) < settings.min_samples:
        return len(mature), {}
    edges = {target: [] for target in targets}
    for left in mature:
        shadows = {target: deepcopy(portfolio) for target in ("stay", *targets)}
        for step, old in enumerate(market[left + 1:left + period + 1]):
            point = rebase(market[left], now, old)
            for target, book in shadows.items():
                book.observe(point)
                if step == 0 and target != "stay":
                    book.trade(target, point, width)
                if book.liquidations > portfolio.liquidations and book.mode != CASH:
                    book.trade(CASH, point, width)
        retained = shadows["stay"].value(point)
        for target in edges:
            edges[target].append(shadows[target].value(point) - retained)
    return len(mature), score_candidates(edges, settings)


def risk_scenarios(portfolio, market, reserve, floor, assumed_recovery):
    scenarios = {}
    a, b = portfolio.perp_exposures()
    for name, ratio in (("eth_down_50", 0.5), ("eth_up_50", 1.5)):
        interrupted = deepcopy(portfolio)

        def adverse(mark, size):
            if mark is None:
                return None
            return mark * ratio * (0.95 if size > 0 else 1.05 if size < 0 else 1)

        lp = replace(market.lp, pool=market.lp.pool * ratio,
                     reference=market.lp.reference * ratio, volume=0.0, fees=0.0)
        shock = Market(lp, adverse(market.mark_a, a), 0.01 if a > 0 else -0.01 if a < 0 else 0.0,
                       adverse(market.mark_b, b), 0.01 if b > 0 else -0.01 if b < 0 else 0.0)
        interrupted.observe(shock)
        scenarios[name] = {"equity_usdc": reserve + interrupted.value(shock),
                           "isolated_liquidations": interrupted.liquidations - portfolio.liquidations}
    for name, recovery in (("sleeve_lost_expected_reserve", assumed_recovery),
                           ("sleeve_and_reserve_common_failure", 0.72)):
        equity = reserve * recovery
        scenarios[name] = {"equity_usdc": equity, "floor_breached": equity < floor}
    return scenarios


def replay(market, start, width, settings, start_route=LP, automatic=True, fixed_reset=False):
    limits, terms = RiskLimits(), Terms()
    budget = limits.lp_budget(INITIAL_CAPITAL)
    reserve = INITIAL_CAPITAL - budget
    _, states = market_states([m.lp for m in market], start, settings)
    current = Sleeve(budget, terms)
    queued = (market[start - 1].timestamp, start_route, "bootstrap") if start_route != CASH else None
    locked = False
    last_trade = start - COOLDOWN_HOURS
    counts = Counter()
    rows = []
    initial_stress = None
    for index in range(start, len(market)):
        point = market[index]
        liquidations_before = current.liquidations
        costs_before = current.costs
        current.observe(point)
        lost_leg = current.liquidations > liquidations_before
        drawdown_stop = automatic and current.value(point) < settings.sleeve_stop_fraction * budget
        locked |= lost_leg or drawdown_stop
        received, queued = queued, None
        fill = None
        if received:
            if point.timestamp != received[0] + 3600:
                fill = "bar_gap"
            elif locked and received[1] != CASH:
                fill = "risk_lock"
            elif current.trade(received[1], point, width):
                fill = "filled" if received[1] in (current.mode, RESET) else "closed_to_cash"
                counts[received[1]] += 1
                if initial_stress is None and current.mode != CASH:
                    initial_stress = risk_scenarios(current, point, reserve, limits.floor_usd,
                                                    limits.reserve_recovery)
                last_trade = index
            else:
                fill = "quote_or_budget_veto"

        scores, count = {}, 0
        decision = "static_hold"
        if locked and current.mode != CASH:
            decision = "isolated_liquidation" if lost_leg else "risk_stop"
            queued = (point.timestamp, CASH, decision)
        elif locked:
            decision = "risk_lock"
        elif automatic:
            if not point.eligible(current.mode):
                decision = "basis_or_quote_veto"
            elif index - last_trade < COOLDOWN_HOURS or (index + 1) % settings.horizon:
                decision = "waiting"
            elif states[index - settings.horizon].regime != states[index].regime:
                decision = "unconfirmed_regime"
            else:
                targets = [route for route in ROUTES if route != current.mode and point.eligible(route)]
                if current.lp and not current.lp.is_in_range:
                    targets.append(RESET)
                count, scores = evidence(market, states, index, current, targets, width, settings)
                if not scores:
                    decision = "insufficient_sample"
                else:
                    best = max(scores, key=lambda route: scores[route]["lower_net_usdc"])
                    if scores[best]["lower_net_usdc"] > settings.min_edge_usdc:
                        decision = "positive_lower_bound"
                        queued = (point.timestamp, best, decision)
                    else:
                        decision = "insufficient_edge"
        elif fixed_reset and current.lp and not current.lp.is_in_range:
            decision = "fixed_boundary_reset"
            queued = (point.timestamp, RESET, decision)

        sleeve = current.value(point)
        if sleeve < -1e-8 or reserve * limits.reserve_recovery < limits.floor_usd:
            raise AssertionError("Funded reserve conservation failed")
        rows.append({
            "timestamp_utc_unix": point.timestamp, "nav_usdc": reserve + sleeve,
            "sleeve_usdc": sleeve, "reserve_usd": reserve, "positions": current.perp_exposures(),
            "maintenance_ratio": current.health(), "mode": current.mode, "market": asdict(states[index]),
            "funding_usdc": current.funding, "lp_fees_usdc": current.lp_fees,
            "execution_cost_usdc": current.costs - costs_before, "liquidations": current.liquidations,
            "decision": decision, "candidates": scores, "scenario_count": count,
            "funding_a": point.funding_a, "funding_b": point.funding_b,
            "received": received, "queued": queued, "fill_status": fill,
        })
    last = rows[-1]
    result = perf(rows, last["lp_fees_usdc"], None, None, None, counts[RESET])
    exit_book = deepcopy(current)
    closed = exit_book.mode == CASH or exit_book.trade(CASH, market[-1], width)
    exit_pnl = reserve + exit_book.value(market[-1]) - INITIAL_CAPITAL if closed else None
    result.update(funding_usdc=last["funding_usdc"], execution_cost_usdc=current.costs,
                  execution_mark_effect_usdc=current.execution_mark_effect,
                  pnl_if_closed_usdc=exit_pnl,
                  isolated_liquidations=last["liquidations"], modes=dict(Counter(r["mode"] for r in rows)),
                  actions=dict(counts), decision_counts=dict(Counter(r["decision"] for r in rows)),
                  first_entry_stress=initial_stress)
    return rows, result


def demo_tape(second=True):
    """Deliberately large regime funding to exercise selection and isolated loss."""
    rows = []
    for i in range(24 * 42):
        # Funding already in collateral can absorb a smaller price shock.
        ratio = 1.0 if i < 24 * 38 else 4.0
        price = 2500 * ratio
        lp = Bar(1_735_689_600 + i * 3600, price, price, 0.0, 0.0, 0.0, 1e17)
        rows.append(Market(lp, price, 0.002, price if second else None, -0.002 if second else 0))
    return rows


def checks():
    terms, width = Terms(), 0.10
    tape = demo_tape()
    spot = Sleeve(1_000.0, terms)
    point = tape[0]
    assert spot.trade(CARRY, point, width)
    assert isclose(-spot.a.size, spot.spot.internal_state.amount)
    assert 0 < spot.a.leverage < 1.0
    before = spot.value(point)
    spot.observe(point)
    assert isclose(spot.value(point) - before, -spot.a.size * point.mark_a * point.funding_a)
    assert spot.trade(CASH, point, width)

    cross = Sleeve(1_000.0, terms)
    assert cross.trade(BA, point, width)
    q = cross.b.size
    assert q > 0 and isclose(cross.a.size, -q)
    mark = cross.value(point)
    cross.observe(point)
    assert isclose(cross.value(point) - mark, q * (point.mark_a * point.funding_a -
                                                    point.mark_b * point.funding_b))
    reverse = Sleeve(1_000.0, terms)
    assert reverse.trade(AB, point, width)
    reverse.observe(point)
    assert isclose(reverse.funding, -cross.funding)
    cross.observe(tape[-1])
    assert cross.liquidations == 1
    assert cross.trade(CASH, tape[-1], width)

    start = 24 * 20 - 1
    for second, expected in ((True, BA), (False, CARRY)):
        data = demo_tape(second)
        rows, result = replay(data, start, width, Settings())
        assert result["actions"].get(expected, 0) > 0, result["actions"]
        assert rows[-1]["mode"] == CASH and rows[-1]["decision"] == "risk_lock", (
            expected, result["actions"], rows[-1]["mode"], rows[-1]["decision"],
        )
        shorter, _ = replay(data[:-27], start, width, Settings())
        assert rows[:len(shorter)] == shorter
        assert all(r["reserve_usd"] == 9000 for r in rows)
        assert all(r["timestamp_utc_unix"] - r["received"][0] == 3600
                   for r in rows if r["fill_status"] == "filled")
        assert audit_rows(chain_rows(rows))
    scenarios = risk_scenarios(spot, point, 9000, 8000, .95)
    assert not scenarios["sleeve_lost_expected_reserve"]["floor_breached"]
    assert scenarios["sleeve_and_reserve_common_failure"]["floor_breached"]
    print("Both basis routes selected, funding signs reconciled, isolated liquidation and reserve verified")


def source_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--basis", type=Path)
    parser.add_argument("--lending", type=Path, help="Optional verified Aave normalized-income endpoints")
    parser.add_argument("--test-start", default="2025-02-01")
    parser.add_argument("--start-cash", action="store_true", help="Wait in USDC for an admissible signal")
    parser.add_argument("--out", type=Path, default=Path("runs/course-factory"))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    if args.check:
        checks()
        return
    if args.demo:
        market, start, width = demo_tape(), 24 * 20 - 1, 0.10
        source = {"kind": "synthetic_acceptance_fixture"}
    else:
        if not args.history or not args.basis:
            parser.error("--history and --basis are required for an archived replay")
        market = load_tape(args.history, args.basis)
        test = int(datetime.strptime(args.test_start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        start = next((i for i, m in enumerate(market) if m.timestamp == test), None)
        if start is None or start <= WINDOW + 2 or start >= len(market) - 1:
            parser.error("The requested evaluation start needs training history and test bars")
        bars = [m.lp for m in market]
        width = select_width(bars, feature_series(bars), start, RiskLimits().lp_budget(INITIAL_CAPITAL))
        source = {"kind": "public_historical", "lp_sha256": source_digest(args.history),
                  "basis_sha256": source_digest(args.basis)}

    start_route = CASH if args.start_cash else LP
    rows, result = replay(market, start, width, Settings(), start_route=start_route)
    controls = {
        "passive_v3" if route == LP else route:
        replay(market, start, width, Settings(), start_route=route, automatic=False)[1]
        for route in ROUTES if market[start].eligible(route)
    }
    if "passive_v3" in controls:
        controls["fixed_tau_reset"] = replay(
            market, start, width, Settings(), automatic=False, fixed_reset=True,
        )[1]
    if args.lending:
        lending = json.loads(args.lending.read_text())
        if lending["window_start"] != market[start].timestamp or lending["window_end"] != market[-1].timestamp:
            parser.error("Lending and arbitrage comparison dates must agree")
        budget = RiskLimits().lp_budget(INITIAL_CAPITAL)
        gross = budget * (lending["closing_index_ray"] / lending["opening_index_ray"] - 1)
        mark = (budget - 3) * lending["closing_index_ray"] / lending["opening_index_ray"] - budget
        controls["aave_usdc_unlevered"] = {
            "gross_interest_usdc": gross, "net_pnl_usdc": mark,
            "pnl_if_closed_usdc": mark - 3, "modeled_deposit_and_exit_cost_usdc": 6.0,
        }
        source["lending_sha256"] = source_digest(args.lending)
    summary = {"input": source, "window_start": market[start].timestamp,
               "window_end": market[-1].timestamp, "width": width, "settings": asdict(Settings()),
               "factory_initial_route": start_route,
               "first_mark_second_venue": market[start].mark_b is not None,
               "factory": result, "fixed_controls": controls,
               "ledger_head_sha256": audit_rows(chain_rows(rows))}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    with (args.out / "decisions.jsonl").open("w") as stream:
        for tick in chain_rows(rows):
            stream.write(json.dumps(tick, allow_nan=False) + "\n")
    print(json.dumps(summary, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
