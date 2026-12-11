"""Replay LP, spot–perpetual and perpetual spreads with one cash ledger."""

import argparse
import csv
import hashlib
import json
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from math import isclose, isfinite, log
from pathlib import Path
from unittest.mock import patch

from backtest_geometry import TICK_SPACING, load_history, mark_position
from course_entities import AB, BA, CASH, CARRY, LP, RESET, Market, Sleeve, Terms
from factory_agents import Settings, market_states, score_candidates
from geometry_market import Bar, INITIAL_CAPITAL, WINDOW, feature_series
from run_lp_project import RiskLimits, perf, select_width
from run_strategy_factory import audit_rows, chain_rows

ROUTES = (LP, CARRY, AB, BA, CASH)
COOLDOWN_HOURS = 24


def load_tape(history, basis, execution=None):
    bars = load_history(history)
    with basis.open(newline="") as stream:
        tape = list(csv.DictReader(stream))
    execution_by_hour = {}
    if execution:
        with execution.open(newline="") as stream:
            for row in csv.DictReader(stream):
                stamp = int(row["timestamp"])
                if stamp in execution_by_hour:
                    raise ValueError("Duplicate execution hour")
                execution_by_hour[stamp] = row
        if set(execution_by_hour) != {int(row["timestamp"]) for row in tape}:
            raise ValueError("Execution tape must cover the same hours as the basis tape")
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
        extra = execution_by_hour.get(bar.timestamp, {})

        def extra_price(key, fallback=None, allow_zero=False):
            value = float(extra[key]) if extra.get(key) else fallback
            if value is not None and (not isfinite(value) or value < 0 or value == 0 and not allow_zero):
                raise ValueError(f"Invalid observed {key}")
            return value

        has_b = mark_b is not None
        trade_a = extra_price("trade_a", mark_a)
        trade_b = extra_price("trade_b", mark_b) if has_b else None
        oracle_b = extra_price("oracle_b", bar.reference) if has_b else None
        mark_b = extra_price("venue_mark_b", mark_b) if has_b else None
        if not (isfinite(mark_a) and mark_a > 0 and isfinite(rate_a) and abs(rate_a) < 1
                and (mark_b is None or isfinite(mark_b) and mark_b > 0)
                and isfinite(rate_b) and abs(rate_b) < 1):
            raise ValueError("Invalid mark or funding value")
        market.append(Market(bar, mark_a, rate_a, mark_b, rate_b, trade_a, trade_b, oracle_b,
                             extra_price("volume_a", allow_zero=True), extra_price("volume_b", allow_zero=True)))
    if len({m.mark_b is not None for m in market}) != 1:
        raise ValueError("Second venue coverage cannot start or stop within a tape")
    return market


def rebase(anchor, here, future):
    def leg(start, present, next_mark):
        return present * next_mark / start if None not in (start, present, next_mark) else None

    lp = replace(future.lp, pool=here.lp.pool * future.lp.pool / anchor.lp.pool,
                 reference=here.lp.reference * future.lp.reference / anchor.lp.reference)
    price_names = ("mark_a", "mark_b", "trade_a", "trade_b", "oracle_b")
    prices = {name: leg(getattr(anchor, name), getattr(here, name), getattr(future, name))
              for name in price_names}
    return replace(future, lp=lp, **prices)


def basis_features(market):
    features = []
    for index, bar in enumerate(market):
        trailing = market[max(0, index - 23):index + 1]
        carry = sum(point.funding_a for point in trailing)
        spread = carry - sum(point.funding_b for point in trailing)
        carry_basis = log(bar.mark_a / bar.lp.reference) if bar.mark_a else 0.0
        cross_basis = log(bar.mark_b / bar.mark_a) if bar.mark_b else 0.0
        features.append((carry, spread, carry_basis, cross_basis))
    return features


def comparable(target, reference, historical):
    if target == CARRY:
        rate, basis = 0, 2
    elif target in (AB, BA):
        rate, basis = 1, 3
    else:
        return True
    return (abs(reference[rate] - historical[rate]) <= 0.0005
            and abs(reference[basis] - historical[basis]) <= 0.005)


def risk_flags(book, point, prior_liquidations, stop_floor):
    return book.liquidations > prior_liquidations, stop_floor is not None and book.value(point) < stop_floor


def evidence(market, states, features, index, portfolio, targets, width, settings, stop_floor):
    now = market[index]
    period = settings.horizon
    mature = [j for j in range(WINDOW, index - period + 1, period)
              if j >= index - settings.scenario_lookback_hours
              and states[j].regime == states[index].regime]
    if len(mature) < settings.min_samples:
        return len(mature), {}
    edges = {target: [] for target in targets}
    for left in mature:
        matched = [target for target in targets if comparable(target, features[index], features[left])]
        if not matched:
            continue
        shadows = {target: deepcopy(portfolio) for target in ("stay", *matched)}
        halted = set()
        for step, old in enumerate(market[left + 1:left + period + 1]):
            point = rebase(market[left], now, old)
            for target, book in shadows.items():
                previous_loss = book.liquidations
                book.observe(point)
                if target in halted:
                    if book.mode != CASH:
                        book.trade(CASH, point, width)
                elif any(risk_flags(book, point, previous_loss, stop_floor)):
                    halted.add(target)
                elif step == 0 and target != "stay":
                    book.trade(target, point, width)
                    if book.liquidations > previous_loss:
                        halted.add(target)
        retained = shadows["stay"].value(point)
        for target in matched:
            edges[target].append(shadows[target].value(point) - retained)
    supported = {target: values for target, values in edges.items() if len(values) >= settings.min_samples}
    scores = {}
    for target, values in supported.items():
        # Candidate-specific matching yields different sample lengths. Keep the
        # correction across the full family of tested routes.
        one = replace(settings, alpha=settings.alpha / len(targets))
        scores[target] = score_candidates({target: values}, one)[target]
        scores[target]["matched_samples"] = len(values)
    return len(mature), scores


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


def replay(market, start, width, settings, start_route=LP, automatic=True, fixed_reset=False,
           decision_metric="lower_net_usdc", risk_matched=None):
    limits, terms = RiskLimits(), Terms()
    budget = limits.lp_budget(INITIAL_CAPITAL)
    reserve = INITIAL_CAPITAL - budget
    _, states = market_states([m.lp for m in market], start, settings)
    features = basis_features(market)
    use_stop = automatic if risk_matched is None else risk_matched
    stop_floor = settings.sleeve_stop_fraction * budget if use_stop else None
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
        lost_leg, drawdown_stop = risk_flags(current, point, liquidations_before, stop_floor)
        locked |= lost_leg or drawdown_stop
        received, queued = queued, None
        fill = None
        if received:
            if point.timestamp != received[0] + 3600:
                fill = "bar_gap"
            elif locked and received[1] != CASH:
                fill = "risk_lock"
            else:
                fill = current.trade(received[1], point, width) or "quote_or_budget_veto"
            if fill in ("filled", "closed_to_cash"):
                counts[received[1] if fill == "filled" else CASH] += 1
                if initial_stress is None and current.mode != CASH:
                    initial_stress = risk_scenarios(current, point, reserve, limits.floor_usd,
                                                    limits.reserve_recovery)
                last_trade = index
            if current.liquidations > liquidations_before:
                locked = True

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
                count, scores = evidence(market, states, features, index, current, targets, width, settings, stop_floor)
                if not scores:
                    decision = "insufficient_sample"
                else:
                    best = max(scores, key=lambda route: scores[route][decision_metric])
                    if scores[best][decision_metric] > settings.min_edge_usdc:
                        decision = ("positive_lower_bound" if decision_metric == "lower_net_usdc"
                                    else "positive_point_estimate")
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
            "funding_a_24h": features[index][0], "funding_spread_24h": features[index][1],
            "carry_basis_bps": 10_000 * features[index][2], "perp_spread_bps": 10_000 * features[index][3],
            "funding_a": point.funding_a, "funding_b": point.funding_b,
            "received": received, "queued": queued, "fill_status": fill,
        })
    last = rows[-1]
    result = perf(rows, last["lp_fees_usdc"], current.trade_fees, current.gas, current.turnover, counts[RESET])
    exit_book = deepcopy(current)
    closed = exit_book.mode == CASH or exit_book.trade(CASH, market[-1], width)
    exit_pnl = reserve + exit_book.value(market[-1]) - INITIAL_CAPITAL if closed else None
    peak = budget
    sleeve_drawdown = 0.0
    for sleeve in [*(row["sleeve_usdc"] for row in rows), exit_book.value(market[-1])]:
        peak = max(peak, sleeve)
        sleeve_drawdown = max(sleeve_drawdown, 100 * (1 - sleeve / peak))
    result.update(funding_usdc=last["funding_usdc"], execution_cost_usdc=current.costs,
                  execution_mark_effect_usdc=current.execution_mark_effect,
                  pnl_if_closed_usdc=exit_pnl,
                  turnover_if_closed_usdc=exit_book.turnover if closed else None,
                  execution_cost_if_closed_usdc=exit_book.costs if closed else None,
                  sleeve_drawdown_pct=sleeve_drawdown,
                  signal_fills=sum(1 for row in rows if row["fill_status"] == "filled" and row["received"]
                                   and row["received"][2] in ("positive_lower_bound", "positive_point_estimate")),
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

    opening_lp = Sleeve(1_000.0, terms)
    assert opening_lp.trade(LP, point, width) == "filled"
    gap = replace(point, lp=replace(point.lp, reference=point.lp.reference / 1.03))
    assert not gap.eligible(LP) and gap.eligible(CASH)
    opening_lp.observe(gap)
    assert opening_lp.trade(CASH, gap, width) == "filled" and opening_lp.lp is None
    distressed = Sleeve(1_000.0, terms)
    assert distressed.trade(LP, point, width) == "filled"
    with patch.object(distressed, "enter", return_value=False):
        assert distressed.trade(CARRY, point, width) == "closed_to_cash" and distressed.mode == CASH

    oracle = replace(point, funding_a=0.0, oracle_b=2_000.0, trade_b=2_510.0)
    priced = Sleeve(1_000.0, terms)
    assert priced.trade(BA, oracle, width)
    assert isclose(priced.b.internal_state.entry_price, oracle.perp_fill("b", 1, terms.perp_fill_slippage))
    assert priced.b.global_state.mark_price == oracle.mark_b
    before = priced.value(oracle)
    priced.observe(oracle)
    assert isclose(priced.value(oracle) - before, -priced.b.size * oracle.oracle_b * oracle.funding_b)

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
        assert rows[0]["mode"] == LP and rows[0]["fill_status"] == "filled"
        assert result["actions"].get(expected, 0) > 0, result["actions"]
        switch = next(row for row in rows if row["mode"] == expected)
        assert switch["fill_status"] == "filled" and switch["received"][1:] == (expected, "positive_lower_bound")
        assert any(row["fill_status"] == "filled" and row["received"][1] == CASH
                   and row["received"][2] in ("isolated_liquidation", "risk_stop") for row in rows)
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
    print("LP -> basis -> USDC verified for both basis routes, with funding, liquidation and reserve checks")


def source_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def upstream_tau_reference(market, start):
    from fractal.core.base import Observation
    from fractal.core.entities import UniswapV3LPGlobalState
    from fractal.strategies.tau_reset_strategy import TauResetParams, TauResetStrategy

    budget = RiskLimits().lp_budget(INITIAL_CAPITAL)
    strategy = TauResetStrategy(params=TauResetParams(TAU=90, INITIAL_BALANCE=budget),
                                token0_decimals=6, token1_decimals=18, tick_spacing=TICK_SPACING)
    observations = [Observation(
        timestamp=datetime.fromtimestamp(point.timestamp, timezone.utc),
        states={"UNISWAP_V3": UniswapV3LPGlobalState(price=point.lp.pool, tvl=0, volume=point.lp.volume,
                fees=point.lp.fees, liquidity=point.lp.liquidity)},
    ) for point in market[start - 1:]]
    strategy.run(observations)
    entity = strategy.get_entity("UNISWAP_V3")
    nav = mark_position(entity, market[-1].lp.reference)
    return {"implementation": "fractal-defi 1.4.0 TauResetStrategy", "tau": 90,
            "sleeve_mark_pnl_usdc": nav - budget,
            "timing_and_costs": "upstream defaults; diagnostic reference outside the matched controls"}


def evaluation_folds(market, start, days):
    stride = 24 * days
    configured = Settings()
    output = []
    for left in range(start, len(market), stride):
        right = min(left + stride, len(market))
        if right - left < stride - 1:
            break
        sample = market[:right]
        bars = [m.lp for m in sample]
        width = select_width(bars, feature_series(bars), left, RiskLimits().lp_budget(INITIAL_CAPITAL))
        policies = {
            "factory": dict(start_route=CASH),
            "point_estimate": dict(start_route=CASH, decision_metric="mean_net_usdc"),
            "lp_same_stop": dict(automatic=False, risk_matched=True),
            "tau_reset_same_stop": dict(automatic=False, fixed_reset=True, risk_matched=True),
            "spot_perp_same_stop": dict(start_route=CARRY, automatic=False, risk_matched=True),
            "cash": dict(start_route=CASH, automatic=False),
        }
        if market[left].mark_b is not None:
            policies.update({route + "_same_stop": dict(start_route=route, automatic=False, risk_matched=True)
                             for route in (AB, BA)})
        results = {name: replay(sample, left, width, configured, **options)[1]
                   for name, options in policies.items()}
        output.append({"start": market[left].timestamp, "end": market[right - 1].timestamp,
                       "width": width, "results": results})
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--basis", type=Path)
    parser.add_argument("--execution", type=Path, help="Optional aligned trading and venue context quotes")
    parser.add_argument("--execution-manifest", type=Path)
    parser.add_argument("--lending", type=Path, help="Optional verified Aave normalized-income endpoints")
    parser.add_argument("--test-start", default="2025-02-01")
    parser.add_argument("--start-cash", action="store_true", help="Wait in USDC for an admissible signal")
    parser.add_argument("--fold-days", type=int, default=0, help="Independent walk-forward windows")
    parser.add_argument("--upstream-reference", action="store_true", help="Run the unmodified Fractal TauReset class")
    parser.add_argument("--out", type=Path, default=Path("runs/course-factory"))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    if args.fold_days < 0:
        parser.error("--fold-days must be nonnegative")
    if args.check:
        checks()
        return
    if args.demo:
        market, start, width = demo_tape(), 24 * 20 - 1, 0.10
        source = {"kind": "synthetic_acceptance_fixture"}
    else:
        if not args.history or not args.basis:
            parser.error("--history and --basis are required for an archived replay")
        market = load_tape(args.history, args.basis, args.execution)
        test = int(datetime.strptime(args.test_start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        start = next((i for i, m in enumerate(market) if m.timestamp == test), None)
        if start is None or start <= WINDOW + 2 or start >= len(market) - 1:
            parser.error("The requested evaluation start needs training history and test bars")
        bars = [m.lp for m in market]
        width = select_width(bars, feature_series(bars), start, RiskLimits().lp_budget(INITIAL_CAPITAL))
        source = {"kind": "public_historical", "lp_sha256": source_digest(args.history),
                  "basis_sha256": source_digest(args.basis)}
        if args.execution:
            source["execution_sha256"] = source_digest(args.execution)
        if args.execution_manifest:
            provenance = json.loads(args.execution_manifest.read_text())
            if (provenance["execution_sha256"] != source.get("execution_sha256")
                    or provenance["basis_sha256"] != source.get("basis_sha256")):
                parser.error("Execution manifest does not describe the supplied tape")
            source["execution"] = provenance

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
    if args.upstream_reference:
        summary["upstream_tau_reference"] = upstream_tau_reference(market, start)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    with (args.out / "decisions.jsonl").open("w") as stream:
        for tick in chain_rows(rows):
            stream.write(json.dumps(tick, allow_nan=False) + "\n")
    if args.fold_days:
        folds = evaluation_folds(market, start, args.fold_days)
        (args.out / "folds.json").write_text(json.dumps(folds, indent=2, allow_nan=False) + "\n")
        print("FOLD_SUMMARY", json.dumps([
            {"start": fold["start"], "end": fold["end"], "width": fold["width"],
             "results": {name: {metric: values[metric] for metric in
                                 ("pnl_if_closed_usdc", "sleeve_drawdown_pct", "turnover_if_closed_usdc", "signal_fills")}
                         for name, values in fold["results"].items()}}
            for fold in folds
        ], allow_nan=False))
    print(json.dumps(summary, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
