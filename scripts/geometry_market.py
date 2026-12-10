"""Public inputs to the LP policy and a controlled three-agent market."""

from dataclasses import dataclass
from math import exp, log, sqrt, tanh
from random import Random
from statistics import stdev

POOL_FEE = 0.003
WINDOW = 24
INITIAL_CAPITAL = 10_000.0


@dataclass(frozen=True)
class Bar:
    timestamp: int
    reference: float
    pool: float
    signed_flow: float
    volume: float
    fees: float
    liquidity: float


@dataclass(frozen=True)
class Features:
    volatility: float
    lag: float
    area: float


def features(returns, flow):
    """Antisymmetric lag and level-two area on the same pair of streams."""
    x = y = area = lag = 0.0
    prev_r = prev_q = 0.0
    for r, q in zip(returns, flow, strict=True):
        area += 0.5 * (x * q - y * r)
        lag += prev_r * q - prev_q * r
        x += r
        y += q
        prev_r, prev_q = r, q

    scale = sqrt(sum(r * r for r in returns) * sum(q * q for q in flow))
    if scale == 0:
        return Features(stdev(returns), 0.0, 0.0)
    return Features(stdev(returns), tanh(lag / scale), tanh(area / scale))


def feature_series(bars):
    returns = [log(b.reference / a.reference) for a, b in zip(bars, bars[1:])]
    flow = [b.signed_flow for b in bars[1:]]
    return [None] * WINDOW + [
        features(returns[end - WINDOW:end], flow[end - WINDOW:end])
        for end in range(WINDOW, len(bars))
    ]


def synthetic_market(seed, speed, hours=21 * 24):
    """Noise traders perturb DEX prices and an arbitrageur closes the gap.

    Speeds share the same shocks and external price path for a given seed.
    The backtested LP is a marginal price taker.
    """
    rng = Random(seed)
    reference = pool = log(2_500)
    depth = 22_000_000.0  # dollars of signed flow per unit log-price impact
    volatile = False
    move = 0.0
    bars = []
    for hour in range(hours):
        if rng.random() < 0.045:
            volatile = not volatile
        sigma = 0.0075 if volatile else 0.0028
        move = 0.14 * move + rng.gauss(0, sigma)
        reference += move
        retail_impact = rng.gauss(0, 0.0014)
        retail_volume = depth * (abs(retail_impact) + rng.expovariate(420))
        after_retail = pool + retail_impact
        gap = reference - after_retail
        actionable_gap = max(0.0, abs(gap) - POOL_FEE)
        arb_impact = speed * actionable_gap * (1 if gap > 0 else -1)
        pool = after_retail + arb_impact
        volume = retail_volume + depth * abs(arb_impact)
        price = exp(pool)
        bars.append(Bar(
            timestamp=1_735_689_600 + hour * 3600,
            reference=exp(reference),
            pool=price,
            signed_flow=depth * (retail_impact + arb_impact),
            volume=volume,
            fees=POOL_FEE * volume,
            liquidity=2 * depth / sqrt(price) * 10**12,
        ))
    return bars
