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
        return all(mark is not None and abs(log(mark / spot)) <= max_gap for mark in marks)


@dataclass(frozen=True)
class Terms:
    spot_trade_cost: float = 0.0012
    perp_a_trade_cost: float = 0.0007
    perp_b_trade_cost: float = 0.0008
    carry_spot_fraction: float = 0.40
    spread_leg_fraction: float = 0.32
    spread_margin_fraction: float = 0.45
    perp_max_leverage: float = 10.0


class Sleeve:
    def __init__(self, budget, terms):
        self.terms = terms
        self.mode = CASH
        self.cash = budget
        self.lp = None
        self.spot = None
        self.a = self.b = None
        self.funding = self.lp_fees = self.costs = 0.0
        self.execution_mark_effect = 0.0
        self.liquidations = 0

    def record_fill(self, action, notional, fee):
        self.costs += fee

    def value(self, market):
        if self.lp:
            return self.cash + mark_position(self.lp, market.lp.reference)
        return self.cash + sum(entity.balance for entity in (self.spot, self.a, self.b) if entity)

    def observe(self, market):
        if self.lp:
            self.lp_fees += observe_pool(self.lp, market.lp)
        if self.spot:
            self.spot.update_state(SimpleSpotExchangeGlobalState(close=market.lp.reference))
        for entity, mark, rate in ((self.a, market.mark_a, market.funding_a),
                                   (self.b, market.mark_b, market.funding_b)):
            if not entity:
                continue
            if mark is None:
                raise ValueError("Missing quote for a funded derivative leg")
            prior_size = entity.size
            self.funding -= prior_size * mark * rate
            entity.update_state(SimplePerpGlobalState(mark_price=mark, funding_rate=rate))
            self.liquidations += int(prior_size != 0 and entity.size == 0)

    def _perp_leg(self, cash, mark, qty, cost):
        entity = SimplePerpEntity(trading_fee=cost, max_leverage=self.terms.perp_max_leverage)
        entity.attach_execution_recorder(self.record_fill)
        entity.update_state(SimplePerpGlobalState(mark_price=mark))
        entity.action_deposit(cash)
        entity.action_open_position(qty)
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
            self.costs += gas
            self.cash = 0.0
        elif route == CARRY:
            stake = self.cash * terms.carry_spot_fraction
            spot = SimpleSpotExchange(trading_fee=terms.spot_trade_cost)
            spot.attach_execution_recorder(self.record_fill)
            spot.update_state(SimpleSpotExchangeGlobalState(close=market.lp.reference))
            spot.action_deposit(stake)
            spot.action_buy(stake)
            self.a = self._perp_leg(self.cash - stake, market.mark_a,
                                    -spot.internal_state.amount, terms.perp_a_trade_cost)
            self.spot = spot
            self.cash = 0.0
        elif route in (AB, BA):
            sign = 1 if route == AB else -1
            q = self.cash * terms.spread_leg_fraction / max(market.mark_a, market.mark_b)
            margin = self.cash * terms.spread_margin_fraction
            a = self._perp_leg(margin, market.mark_a, sign * q, terms.perp_a_trade_cost)
            b = self._perp_leg(margin, market.mark_b, -sign * q, terms.perp_b_trade_cost)
            self.a, self.b = a, b
            self.cash -= 2 * margin
        else:
            raise ValueError(f"Unknown strategy {route}")
        self.mode = route
        return True

    def liquidate_to_cash(self, market):
        if self.lp:
            if not market.eligible(LP):
                return False
            filled, gas = quoted_execution(self.lp, market.lp, "close", 0)
            if not filled:
                return False
            self.costs += gas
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
                    entity.action_close_position()
                if entity.balance < -1e-8:
                    raise ValueError("The isolated account cannot pass debt to the reserve")
                self.cash += entity.balance
                setattr(self, field, None)
        self.mode = CASH
        return True

    def trade(self, target, market, width):
        if not market.eligible(target) or (self.mode == LP and not market.eligible(LP)):
            return False
        before = self.value(market)
        costs_before = self.costs
        if target == RESET:
            if not self.lp:
                return False
            filled, gas = quoted_execution(self.lp, market.lp, "reset", width)
            if not filled:
                return False
            self.costs += gas
        elif target != self.mode:
            if not self.liquidate_to_cash(market):
                return False
            if target != CASH:
                self.enter(target, market, width)
        else:
            return False
        if self.cash < -1e-8:
            raise ValueError("Nonconserving execution")
        self.execution_mark_effect += self.value(market) - before + self.costs - costs_before
        return True

    def perp_exposures(self):
        return (self.a.size if self.a else 0.0, self.b.size if self.b else 0.0)

    def health(self):
        ratios = [entity.balance / entity.maintenance_margin for entity in (self.a, self.b)
                  if entity and entity.size]
        return min(ratios, default=None)
