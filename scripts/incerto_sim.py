"""Model survival, purchased convexity and common failures in a DeFi portfolio."""

import argparse
import json
from dataclasses import asdict, dataclass
from math import erf, exp, isclose, log, sqrt
from pathlib import Path
from random import Random
from statistics import mean, median

START = 10_000.0
FLOOR = 0.8 * START
MONTHS = 24
SEED = 260512
BAND = (0.8, 1.25)
STRIKES = (0.9, 1.1)
SWAP_FEE = 0.0035
LP_ROUND_TRIP_GAS = 6.0
LP_MONTHLY_FEES = 0.006
QUOTE_IV = 0.65
QUOTE_MARKUP = 1.25
OPTION_NOTIONAL_CAP = 0.50
STRESSED_RESERVE_RECOVERY = 0.95
FAMILIES = ("normal", "student_t3", "market_jumps", "joint_failures")


@dataclass(frozen=True)
class Policy:
    name: str
    lp_fraction: float
    premium_fraction: float = 0.0
    uses_floor: bool = False
    exposed_reserve: float = 0.0


POLICIES = (
    Policy("cash", 0.0),
    Policy("full_lp", 1.0),
    Policy("reserve_lp", 0.10),
    Policy("barbell", 0.09, 0.01),
    Policy("guarded_barbell", 0.09, 0.01, uses_floor=True),
    Policy("guarded_options", 0.0, 0.01, uses_floor=True),
    Policy("guarded_lp", 0.10, uses_floor=True),
    Policy("guarded_shared_reserve", 0.09, 0.01, uses_floor=True, exposed_reserve=1.0),
)


@dataclass(frozen=True)
class Shock:
    price_ratio: float
    reserve_recovery: float = 1.0
    lp_recovery: float = 1.0
    option_recovery: float = 1.0


@dataclass(frozen=True)
class Outcome:
    wealth: float
    min_wealth: float
    drawdown: float
    stopped: bool
    floor_limited_months: int
    premiums: float
    payouts: float


def normal_cdf(x):
    return 0.5 * (1 + erf(x / sqrt(2)))


def normalized_option_quote():
    """Zero-rate, hypothetical one-month Black–Scholes premium per unit spot."""
    sigma_t = QUOTE_IV * sqrt(30 / 365)

    def call(k):
        d1 = -log(k) / sigma_t + 0.5 * sigma_t
        return normal_cdf(d1) - k * normal_cdf(d1 - sigma_t)

    put_strike, call_strike = STRIKES
    return (call(put_strike) + put_strike - 1 + call(call_strike)) * QUOTE_MARKUP


def option_payoff(price_ratio):
    return max(STRIKES[0] - price_ratio, 0) + max(price_ratio - STRIKES[1], 0)


def lp_amounts(price_ratio):
    """Quote and base tokens for a zero-cost V3 position with entry NAV 1."""
    lower, upper = BAND
    sqrt_lower, sqrt_upper = sqrt(lower), sqrt(upper)
    clamped_sqrt = sqrt(min(max(price_ratio, lower), upper))
    liquidity = 1 / (2 - sqrt_lower - 1 / sqrt_upper)
    quote = liquidity * (clamped_sqrt - sqrt_lower)
    base = liquidity * (1 / clamped_sqrt - 1 / sqrt_upper)
    return quote, base


def lp_gross(price_ratio, fee_rate=LP_MONTHLY_FEES):
    quote, base = lp_amounts(price_ratio)
    distance = abs(log(price_ratio))
    time_in_range = min(1.0, log(BAND[1]) / distance) if distance else 1.0
    return quote + base * price_ratio * (1 - SWAP_FEE) + fee_rate * time_in_range


def allocate(wealth, policy, option_quote):
    total_fraction = policy.lp_fraction + policy.premium_fraction
    open_fraction = total_fraction
    if policy.uses_floor:
        available = max(0.0, 1 - FLOOR / (STRESSED_RESERVE_RECOVERY * wealth))
        open_fraction = min(total_fraction, available)
    ratio = open_fraction / total_fraction if total_fraction else 1.0
    lp_budget = wealth * policy.lp_fraction * ratio
    if lp_budget <= LP_ROUND_TRIP_GAS:
        lp_budget = 0.0
    premium_budget = wealth * policy.premium_fraction * ratio
    units = min(premium_budget / option_quote, OPTION_NOTIONAL_CAP * wealth)
    premium = units * option_quote
    reserve = wealth - lp_budget - premium
    return reserve, lp_budget, premium, units, open_fraction < total_fraction


def market_path(rng, family):
    shocks = []
    for _ in range(MONTHS):
        if family == "student_t3":
            z = rng.gauss(0, 1)
            sum_squares = sum(rng.gauss(0, 1) ** 2 for _ in range(3))
            move = 0.105 * z / sqrt(max(sum_squares, 1e-12))
        else:
            move = 0.105 * rng.gauss(0, 1)
        jump = rng.random() < 0.045
        direction = 1 if rng.random() < 0.5 else -1
        if jump and family in ("market_jumps", "joint_failures"):
            move = 0.50 * direction
        ratio = 1 + min(0.90, max(-0.90, move))
        if family == "joint_failures" and jump and direction < 0:
            shocks.append(Shock(ratio, reserve_recovery=0.72, lp_recovery=0.40, option_recovery=0.20))
        else:
            shocks.append(Shock(ratio))
    return shocks


def evaluate(shocks, policy, option_quote, fee_rate=LP_MONTHLY_FEES):
    wealth = high = low = START
    drawdown = premiums = payouts = 0.0
    limited_months = 0
    for shock in shocks:
        reserve, lp_budget, premium, units, limited = allocate(wealth, policy, option_quote)
        reserve *= 1 - policy.exposed_reserve * (1 - shock.reserve_recovery)
        lp_exit = 0.0
        if lp_budget:
            invested = (lp_budget - LP_ROUND_TRIP_GAS) * (1 - 0.5 * SWAP_FEE)
            lp_exit = shock.lp_recovery * invested * lp_gross(shock.price_ratio, fee_rate)
        payout = units * option_payoff(shock.price_ratio) * shock.option_recovery
        premiums += premium
        payouts += payout
        limited_months += limited
        wealth = reserve + lp_exit + payout
        high = max(high, wealth)
        low = min(low, wealth)
        drawdown = max(drawdown, 1 - wealth / high)
        if wealth < FLOOR:
            return Outcome(wealth, low, drawdown, True, limited_months, premiums, payouts)
    return Outcome(wealth, low, drawdown, False, limited_months, premiums, payouts)


def summarize(outcomes):
    values = sorted(x.wealth for x in outcomes)
    tail = values[:max(1, len(values) // 20)]
    return {
        "mean_usd": mean(values),
        "median_usd": median(values),
        "worst_5pct_mean_usd": mean(tail),
        "floor_breach_pct": 100 * mean(x.stopped for x in outcomes),
        "median_drawdown_pct": 100 * median(x.drawdown for x in outcomes),
        "median_premiums_usd": median(x.premiums for x in outcomes),
        "median_payouts_usd": median(x.payouts for x in outcomes),
        "floor_limited_paths_pct": 100 * mean(x.floor_limited_months > 0 for x in outcomes),
    }


def stress_cases():
    flat = Shock(1.0)
    return {
        "flat_24_months": [flat] * MONTHS,
        "down_50pct_once": [flat] * 5 + [Shock(0.5)] + [flat] * 18,
        "up_50pct_once": [flat] * 5 + [Shock(1.5)] + [flat] * 18,
        "joint_failure_same_downside": [flat] * 5 + [Shock(0.5, 0.72, 0.4, 0.2)] + [flat] * 18,
    }


def dispersion_effect(quote):
    """Equal-weight mean-preserving arithmetic price spread at fixed entry premium."""
    result = {}
    for policy in POLICIES:
        baseline = evaluate([Shock(1.0)], policy, quote, fee_rate=0).wealth
        result[policy.name] = {
            str(delta): (
                mean(evaluate([Shock(1 + sign * delta)], policy, quote, fee_rate=0).wealth
                     for sign in (-1, 1)) - baseline
            )
            for delta in (0.05, 0.15, 0.30, 0.50)
        }
    return result


def sponsor_example(outcome):
    """Compare co-investment with an upfront fee at the same gross portfolio multiplier."""
    multiplier = outcome.wealth / START
    investor, sponsor = 9_000, 1_000
    bonus = 100
    return {
        "co_invest": {"investor_pnl": investor * (multiplier - 1),
                      "sponsor_pnl": sponsor * (multiplier - 1)},
        "upfront_fee_without_exposure": {
            "investor_pnl": (investor - bonus) * multiplier - investor,
            "sponsor_pnl": bonus,
        },
    }


def run(paths):
    quote = normalized_option_quote()
    rng_seed = SEED
    by_family = {}
    paired_option_effect = {}
    repricing = {}
    for index, family in enumerate(FAMILIES):
        # The two jump families share exactly the same price paths.
        rng = Random(rng_seed + min(index, 2))
        samples = [market_path(rng, family) for _ in range(paths)]
        outcomes = {
            policy.name: [evaluate(shocks, policy, quote) for shocks in samples]
            for policy in POLICIES
        }
        by_family[family] = {name: summarize(results) for name, results in outcomes.items()}
        deltas = [option.wealth - lp.wealth for option, lp in zip(
            outcomes["guarded_barbell"], outcomes["guarded_lp"], strict=True)]
        paired_option_effect[family] = {
            "mean_usd": mean(deltas), "median_usd": median(deltas),
            "outperformance_pct": 100 * mean(delta > 0 for delta in deltas),
        }
        if family in ("market_jumps", "joint_failures"):
            for multiplier in (0.25, 0.50, 0.75, 1.0, 1.50, 2.0):
                repricing.setdefault(family, {})[str(multiplier)] = summarize([
                    evaluate(shocks, POLICIES[4], quote * multiplier) for shocks in samples
                ])
    stresses = {
        label: {p.name: asdict(evaluate(shocks, p, quote)) for p in POLICIES}
        for label, shocks in stress_cases().items()
    }
    return {
        "seed": SEED, "paths_per_family": paths, "months": MONTHS,
        "start_usd": START, "absorbing_floor_usd": FLOOR,
        "premium_per_spot_notional": quote, "policies": [asdict(p) for p in POLICIES],
        "families": by_family, "option_quote_sensitivity": repricing,
        "paired_option_effect_vs_guarded_lp": paired_option_effect,
        "stress_cases": stresses, "mean_preserving_spread_usd": dispersion_effect(quote),
        "incentives_one_month_crash": sponsor_example(evaluate([Shock(0.5)], POLICIES[4], quote)),
    }


def check():
    quote = normalized_option_quote()
    assert 0 < quote < 0.3
    assert isclose(sum(lp_amounts(1)), 1.0)
    assert lp_amounts(0.5)[0] == 0 and lp_amounts(1.5)[1] == 0
    assert option_payoff(1.0) == 0 and isclose(option_payoff(0.5), 0.4)
    bad = evaluate([Shock(0.5), Shock(2.0)], POLICIES[1], quote)
    assert bad.stopped and bad == evaluate([Shock(0.5)], POLICIES[1], quote)

    allocations = [allocate(w, POLICIES[4], quote) for w in (8_000, 8_500, 9_000, START)]
    for wealth, (reserve, lp_budget, premium, units, _) in zip(
            (8_000, 8_500, 9_000, START), allocations, strict=True):
        assert isclose(wealth, reserve + lp_budget + premium)
        assert isclose(premium, units * quote)
        if wealth * STRESSED_RESERVE_RECOVERY >= FLOOR:
            assert reserve * STRESSED_RESERVE_RECOVERY >= FLOOR - 1e-9
    common_crisis = Shock(0.5, 0.72, 0.4, 0.2)
    assert evaluate([common_crisis], POLICIES[-1], quote).stopped
    assert not evaluate([common_crisis], POLICIES[4], quote).stopped
    for seed in range(SEED, SEED + 3):
        jumps = market_path(Random(seed), "market_jumps")
        coupled = market_path(Random(seed), "joint_failures")
        assert [x.price_ratio for x in jumps] == [x.price_ratio for x in coupled]
    spread = dispersion_effect(quote)
    assert spread["guarded_barbell"]["0.05"] < 0 < spread["guarded_barbell"]["0.5"]
    print("LP, option premium, reserve guard, absorbing boundary and paired-shock checks passed")


def check_fractal():
    from fractal.core.entities import UniswapV3LPConfig, UniswapV3LPEntity, UniswapV3LPGlobalState

    entity = UniswapV3LPEntity(UniswapV3LPConfig(pool_fee_rate=0.0))
    entity.update_state(UniswapV3LPGlobalState(price=1.0))
    entity.action_deposit(1.0)
    entity.action_open_position(1.0, *BAND)
    for spot in (0.5, 0.8, 0.95, 1.0, 1.10, 1.25, 1.5):
        entity.update_state(UniswapV3LPGlobalState(price=spot))
        quote, base = lp_amounts(spot)
        assert isclose(entity.balance, quote + base * spot, rel_tol=1e-12)
    print("Zero-cost terminal LP marks agree with Fractal at all seven prices")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", type=int, default=6000)
    parser.add_argument("--out", type=Path, default=Path("runs/incerto/model.json"))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--verify-fractal", action="store_true")
    args = parser.parse_args()
    if args.check or args.verify_fractal:
        check()
        if args.verify_fractal:
            check_fractal()
        return
    if args.paths < 20:
        parser.error("--paths should be at least 20 to report the worst 5%")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(run(args.paths), indent=2, allow_nan=False) + "\n")
    print(args.out)


if __name__ == "__main__":
    main()
