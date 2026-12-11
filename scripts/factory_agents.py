"""Deterministic agents sharing an observation and a single funded LP sleeve."""

from copy import deepcopy
from dataclasses import dataclass, replace
from math import floor, log, sqrt
from random import Random
from statistics import mean, stdev

from fractal.core.entities import UniswapV3LPConfig, UniswapV3LPEntity

from backtest_geometry import SLIPPAGE, mark_position, observe_pool, reset_position
from geometry_market import POOL_FEE, WINDOW


@dataclass(frozen=True)
class Settings:
    horizon: int = 12
    min_samples: int = 12
    scenario_lookback_hours: int = 24 * 75
    bootstrap_draws: int = 512
    bootstrap_block: int = 3
    alpha: float = 0.05
    min_edge_usdc: float = 0.50
    trend_strength: float = 1.65
    max_basis_bps: float = 200
    sleeve_stop_fraction: float = 0.85
    wide_range_multiplier: float = 1.6


@dataclass(frozen=True)
class MarketState:
    regime: str
    hourly_vol_bps: float
    trend_score: float
    basis_bps: float
    trailing_fees_usdc: float


@dataclass(frozen=True)
class Proposal:
    strategy: str
    action: str
    width_multiplier: float = 1.0


@dataclass(frozen=True)
class Order:
    signal_utc: int
    proposal: Proposal
    width: float
    reason: str


def market_states(bars, calibration_end, settings):
    returns = [log(b.reference / a.reference) for a, b in zip(bars, bars[1:])]
    features = []
    for end in range(WINDOW, len(bars)):
        sample = returns[end - WINDOW:end]
        energy = sqrt(sum(r * r for r in sample))
        trend = abs(sum(sample)) / energy if energy else 0
        features.append((stdev(sample) * 10_000, trend))
    training = sorted(vol for vol, _ in features[:calibration_end - WINDOW])
    if not training:
        raise ValueError("Regime calibration needs a completed feature window")
    high_vol = training[floor(0.8 * (len(training) - 1))]
    states = [None] * WINDOW
    for end, (vol, trend) in enumerate(features, WINDOW):
        state = "high_vol" if vol > high_vol else "trend" if trend > settings.trend_strength else "range"
        states.append(MarketState(
            state, vol, trend, 10_000 * log(bars[end].pool / bars[end].reference),
            sum(bar.fees for bar in bars[end - WINDOW + 1:end + 1]),
        ))
    return high_vol, states


def proposals(entity, settings):
    wider = settings.wide_range_multiplier
    if not entity.is_position:
        return [Proposal("passive_v3", "open"), Proposal("wide_v3", "open", wider)]
    choices = [Proposal("cash", "close")]
    if not entity.is_in_range:
        choices.extend((Proposal("tau_reset", "reset"), Proposal("wide_reset", "reset", wider)))
    return choices


def make_sleeve(budget, *, cost_multiplier=1.0):
    entity = UniswapV3LPEntity(UniswapV3LPConfig(
        token0_decimals=6, token1_decimals=18, notional_side="token0",
        pool_fee_rate=POOL_FEE, slippage_pct=SLIPPAGE * cost_multiplier, fee_model="aggregate",
        gas_cost_per_mint=3 * cost_multiplier, gas_cost_per_burn=2 * cost_multiplier,
        gas_cost_per_collect=1 * cost_multiplier,
    ))
    entity.action_deposit(budget)
    return entity


def quoted_execution(entity, bar, action, width):
    """Use one executor for scenario shadows and the funded portfolio."""
    if action == "close" and entity.is_position:
        gas = entity.gas_cost_per_burn + entity.gas_cost_per_collect
        wealth_after_swap = mark_position(entity, bar.pool * (1 - entity.effective_fee_rate))
        if wealth_after_swap < gas:
            return False, 0.0
        entity.action_close_position()
        return True, gas
    if action == "open" and not entity.is_position:
        if entity.internal_state.cash <= entity.gas_cost_per_mint:
            return False, 0.0
        _, gas = reset_position(entity, bar.pool, width)
        return True, gas
    if action == "reset" and entity.is_position:
        exit_gas = entity.gas_cost_per_burn + entity.gas_cost_per_collect
        after_swap = mark_position(entity, bar.pool * (1 - entity.effective_fee_rate))
        if after_swap <= exit_gas + entity.gas_cost_per_mint:
            return False, 0.0
        closed, gas = reset_position(entity, bar.pool, width)
        return closed, gas
    return False, 0.0


def scenario_edges(past, past_states, entity, choices, width, settings):
    """Paired differences from the same current inventory on matured paths."""
    tail = len(past) - 1
    current = past[tail]
    state = past_states[tail]
    horizon = settings.horizon
    paths = []
    for left in range(WINDOW, tail - horizon + 1, horizon):
        if (past_states[left].regime != state.regime
                or left < tail - settings.scenario_lookback_hours):
            continue
        anchor = past[left]
        paths.append([
            replace(old, pool=current.pool * old.pool / anchor.pool,
                    reference=current.reference * old.reference / anchor.reference)
            for old in past[left + 1:left + horizon + 1]
        ])
    if len(paths) < settings.min_samples:
        return len(paths), {}

    action_map = {choice.strategy: choice for choice in choices}
    edges = {key: [] for key in action_map}
    for path in paths:
        shadows = {key: deepcopy(entity) for key in ["hold", *edges]}
        for shadow in shadows.values():
            shadow.attach_execution_recorder(None)
        for offset, bar in enumerate(path):
            for name, shadow in shadows.items():
                observe_pool(shadow, bar)
                if offset == 0 and name in action_map:
                    choice = action_map[name]
                    quoted_execution(shadow, bar, choice.action, width * choice.width_multiplier)
        baseline = mark_position(shadows["hold"], path[-1].reference)
        for name in edges:
            edges[name].append(mark_position(shadows[name], path[-1].reference) - baseline)
    return len(paths), edges


def score_candidates(edges, settings):
    """One-sided percentile lower bounds for the family of proposals at one decision."""
    if not edges:
        return {}
    sample_size = len(next(iter(edges.values())))
    rng = Random(8703 + sample_size)
    starts = range(sample_size - settings.bootstrap_block + 1)
    groups = []
    for _ in range(settings.bootstrap_draws):
        sequence = []
        while len(sequence) < sample_size:
            start = rng.choice(starts)
            sequence.extend(range(start, start + settings.bootstrap_block))
        groups.append(sequence[:sample_size])
    quantile = settings.alpha / len(edges)
    stats = {}
    for action, values in edges.items():
        means = sorted(mean(values[i] for i in group) for group in groups)
        stats[action] = {
            "mean_net_usdc": mean(values),
            "lower_net_usdc": means[floor(quantile * (len(means) - 1))],
            "positive_fraction": sum(x > 0 for x in values) / sample_size,
        }
    return stats


def choose_action(past, states, entity, width, locked, settings):
    state = states[-1]
    if locked:
        return None, "risk_lock", 0, {}
    if abs(state.basis_bps) > settings.max_basis_bps:
        return None, "basis_guard", 0, {}
    if len(past) % settings.horizon:
        return None, "between_decisions", 0, {}
    previous = states[-1 - settings.horizon]
    if previous is None or previous.regime != state.regime:
        return None, "regime_unconfirmed", 0, {}
    choices = proposals(entity, settings)
    n, edges = scenario_edges(past, states, entity, choices, width, settings)
    stats = score_candidates(edges, settings)
    if not stats:
        return None, "insufficient_regime_sample", n, {}
    best = max(choices, key=lambda proposal: stats[proposal.strategy]["lower_net_usdc"])
    if stats[best.strategy]["lower_net_usdc"] <= settings.min_edge_usdc:
        return None, "insufficient_net_edge", n, stats
    return best, "net_edge_passed", n, stats
