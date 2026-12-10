"""One funded sleeve shared by the course LP and basis routes."""

from dataclasses import dataclass, replace
from math import log

from fractal.core.entities import (
    SimplePerpEntity, SimplePerpGlobalState, SimpleSpotExchange, SimpleSpotExchangeGlobalState,
)

from backtest_geometry import mark_position, observe_pool
from factory_agents import make_sleeve, quoted_execution
from geometry_market import Bar

CASH = "cash"
LP = "tau_reset"
CARRY = "spot_perp"
AB = "long_a_short_b"
BA = "long_b_short_a"
RESET = "recenter_lp"


@dataclass(frozen=True)
class Market:
    lp: Bar
    mark_a: float | None = None
    funding_a: float = 0.0
    mark_b: float | None = None
    funding_b: float = 0.0
    trade_a: float | None = None
    trade_b: float | None = None
    oracle_b: float | None = None
    volume_a: float | None = None
    volume_b: float | None = None

    @property
    def timestamp(self):
        return self.lp.timestamp

    def eligible(self, route, max_gap=0.025):
        spot = self.lp.reference
        if route == CASH:
            return True
        if route in (LP, RESET):
            return abs(log(self.lp.pool / spot)) <= max_gap
        marks = (self.mark_a,) if route == CARRY else (self.mark_a, self.mark_b)
        volumes = (self.volume_a,) if route == CARRY else (self.volume_a, self.volume_b)
        return (all(mark is not None and abs(log(mark / spot)) <= max_gap for mark in marks)
                and all(volume is None or volume >= 20_000 for volume in volumes))

    def perp_fill(self, venue, quantity, slippage):
        mark = self.mark_a if venue == "a" else self.mark_b
        trade = self.trade_a if venue == "a" else self.trade_b
        return (trade if trade is not None else mark) * (1 + slippage * (1 if quantity > 0 else -1))


@dataclass(frozen=True)
class Terms:
    spot_trade_cost: float = 0.0012
    perp_a_trade_cost: float = 0.0007
    perp_b_trade_cost: float = 0.0008
    perp_fill_slippage: float = 0.0002
    carry_spot_fraction: float = 0.40
    spread_leg_fraction: float = 0.32
    spread_margin_fraction: float = 0.45
    perp_max_leverage: float = 10.0


class ExecutionPricedPerp(SimplePerpEntity):
    """Use Fractal 1.4.0 accounting at the modeled fill, then restore valuation."""

    def execute(self, quantity, price):
        observed = self.global_state
        self._global_state = replace(observed, mark_price=price, funding_rate=0.0)
        try:
            self.action_open_position(quantity)
        finally:
            self._global_state = observed


class Sleeve:
    def __init__(self, budget, terms):
        self.terms = terms
        self.mode = CASH
        self.cash = budget
        self.lp = None
        self.spot = None
        self.a = self.b = None
        self.funding = self.lp_fees = self.costs = 0.0
        self.turnover = self.trade_fees = self.gas = 0.0
        self.execution_mark_effect = 0.0
        self.liquidations = 0

    def record_fill(self, action, notional, fee):
        self.turnover += abs(notional)
        self.trade_fees += fee
        self.costs += fee

    def record_gas(self, gas):
        self.gas += gas
        self.costs += gas

    def value(self, market):
        if self.lp:
            return self.cash + mark_position(self.lp, market.lp.reference)
        return self.cash + sum(entity.balance for entity in (self.spot, self.a, self.b) if entity)

    def observe(self, market):
        if self.lp:
            self.lp_fees += observe_pool(self.lp, market.lp)
        if self.spot:
            self.spot.update_state(SimpleSpotExchangeGlobalState(close=market.lp.reference))
        for entity, mark, rate, settlement in (
            (self.a, market.mark_a, market.funding_a, market.mark_a),
            (self.b, market.mark_b, market.funding_b, market.oracle_b),
        ):
            if not entity:
                continue
            if mark is None:
                raise ValueError("Missing quote for a funded derivative leg")
            prior_size = entity.size
            settlement = mark if settlement is None else settlement
            self.funding -= prior_size * settlement * rate
            entity.update_state(SimplePerpGlobalState(mark_price=mark, funding_rate=rate * settlement / mark))
            self.liquidations += int(prior_size != 0 and entity.size == 0)

    def _perp_leg(self, cash, market, venue, qty, cost):
        mark = market.mark_a if venue == "a" else market.mark_b
        entity = ExecutionPricedPerp(trading_fee=cost, max_leverage=self.terms.perp_max_leverage)
        entity.attach_execution_recorder(self.record_fill)
        entity.update_state(SimplePerpGlobalState(mark_price=mark))
        entity.action_deposit(cash)
        entity.execute(qty, market.perp_fill(venue, qty, self.terms.perp_fill_slippage))
        if entity.balance <= entity.maintenance_margin:
            raise ValueError("Entry cannot support maintenance margin at the observed mark")
        return entity

    def enter(self, route, market, width):
        if self.mode != CASH or self.cash <= 3 or not market.eligible(route):
            return False
        terms = self.terms
        if route == LP:
            self.lp = make_sleeve(self.cash)
            self.lp.attach_execution_recorder(self.record_fill)
            observe_pool(self.lp, replace(market.lp, fees=0))
            completed, gas = quoted_execution(self.lp, market.lp, "open", width)
            if not completed:
                self.lp = None
                return False
            self.record_gas(gas)
            self.cash = 0.0
        elif route == CARRY:
            stake = self.cash * terms.carry_spot_fraction
            spot = SimpleSpotExchange(trading_fee=terms.spot_trade_cost)
            spot.attach_execution_recorder(self.record_fill)
            spot.update_state(SimpleSpotExchangeGlobalState(close=market.lp.reference))
            spot.action_deposit(stake)
            spot.action_buy(stake)
            self.a = self._perp_leg(self.cash - stake, market, "a",
                                    -spot.internal_state.amount, terms.perp_a_trade_cost)
            self.spot = spot
            self.cash = 0.0
        elif route in (AB, BA):
            sign = 1 if route == AB else -1
            q = self.cash * terms.spread_leg_fraction / max(market.mark_a, market.mark_b)
            margin = self.cash * terms.spread_margin_fraction
            a = self._perp_leg(margin, market, "a", sign * q, terms.perp_a_trade_cost)
            b = self._perp_leg(margin, market, "b", -sign * q, terms.perp_b_trade_cost)
            self.a, self.b = a, b
            self.cash -= 2 * margin
        else:
            raise ValueError(f"Unknown strategy {route}")
        self.mode = route
        return True

    def liquidate_to_cash(self, market):
        if self.lp:
            filled, gas = quoted_execution(self.lp, market.lp, "close", 0)
            if not filled:
                return False
            self.record_gas(gas)
            self.cash += self.lp.internal_state.cash
            self.lp = None
        if self.spot:
            self.spot.action_sell(self.spot.internal_state.amount)
            self.cash += self.spot.balance
            self.spot = None
        for field in ("a", "b"):
            entity = getattr(self, field)
            if entity:
                if entity.size:
                    quantity = -entity.size
                    entity.execute(quantity, market.perp_fill(field, quantity, self.terms.perp_fill_slippage))
                # The generic model uses a limited-liability isolated account.
                # An executable gap may exhaust collateral before the hourly mark does.
                if entity.balance < 0:
                    self.liquidations += 1
                self.cash += max(0.0, entity.balance)
                setattr(self, field, None)
        self.mode = CASH
        return True

    def trade(self, target, market, width):
        if not market.eligible(target):
            return False
        before = self.value(market)
        costs_before = self.costs
        if target == RESET:
            if not self.lp:
                return False
            filled, gas = quoted_execution(self.lp, market.lp, "reset", width)
            if not filled:
                return False
            self.record_gas(gas)
        elif target != self.mode:
            previous_liquidations = self.liquidations
            if not self.liquidate_to_cash(market):
                return False
            if target != CASH and self.liquidations == previous_liquidations:
                self.enter(target, market, width)
        else:
            return False
        if self.cash < -1e-8:
            raise ValueError("Nonconserving execution")
        self.execution_mark_effect += self.value(market) - before + self.costs - costs_before
        return "filled" if target in (self.mode, RESET) else "closed_to_cash"

    def perp_exposures(self):
        return (self.a.size if self.a else 0.0, self.b.size if self.b else 0.0)

    def health(self):
        ratios = [entity.balance / entity.maintenance_margin for entity in (self.a, self.b)
                  if entity and entity.size]
        return min(ratios, default=None)
