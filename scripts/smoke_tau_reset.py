"""Check the upstream tau-reset lifecycle with deterministic observations."""

from datetime import datetime, timedelta, timezone
from math import isclose

from fractal.core.base import Observation
from fractal.core.entities import UniswapV3LPGlobalState
from fractal.strategies.tau_reset_strategy import TauResetParams, TauResetStrategy


def main():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    prices = (2_000.0, 2_000.0, 2_001.0, 2_100.0)
    observations = [
        Observation(
            timestamp=start + timedelta(hours=index),
            states={
                "UNISWAP_V3": UniswapV3LPGlobalState(
                    price=price,
                    tvl=10_000_000.0,
                    volume=0.0,
                    fees=0.0,
                    liquidity=1e15,
                ),
            },
        )
        for index, price in enumerate(prices)
    ]
    strategy = TauResetStrategy(
        params=TauResetParams(TAU=1, INITIAL_BALANCE=10_000.0),
        token0_decimals=6,
        token1_decimals=18,
        tick_spacing=60,
    )
    strategy.run(observations[:-1])
    entity = strategy.get_entity("UNISWAP_V3")
    if not entity.is_position or not isclose(entity.internal_state.price_init, prices[1]):
        raise AssertionError("Expected the initial range to survive the in-range move")

    strategy = TauResetStrategy(
        params=TauResetParams(TAU=1, INITIAL_BALANCE=10_000.0),
        token0_decimals=6,
        token1_decimals=18,
        tick_spacing=60,
    )
    strategy.run(observations)
    entity = strategy.get_entity("UNISWAP_V3")
    if not entity.is_position or not isclose(entity.internal_state.price_init, prices[-1]):
        raise AssertionError("Expected the range to reset after the price jump")

    lower = prices[-1] * 1.0001 ** -60
    upper = prices[-1] * 1.0001 ** 60
    if not isclose(entity.internal_state.price_lower, lower):
        raise AssertionError("Unexpected lower range bound")
    if not isclose(entity.internal_state.price_upper, upper):
        raise AssertionError("Unexpected upper range bound")

    print("Tau-reset smoke test passed (synthetic observations).")


if __name__ == "__main__":
    main()
