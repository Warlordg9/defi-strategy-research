"""Executions for isolated paper legs. PnL excludes the benchmark until aggregation."""

import math
from datetime import datetime
from statistics import NormalDist

import numpy as np
from collect_v4 import POOLS
from run_fml_router import FEES, FOLD, HOUR, Venue, read, replay
from stress_test_strategies import derivative_trade


def spot(path, amount, stress):
    move = path[-1] / path[0]
    return amount * (move - 1 - 0.00125 * (1 + stress) * (1 + move))


def call(spot_in, spot_out, iv, stress):
    # Constant maturity ATM call proxy, expiry coincident with the last mark.
    premium = 2 * NormalDist().cdf(0.5 * iv / 100 * math.sqrt(119 / 8760)) - 1
    return 500 * (max(0.0, spot_out / spot_in - 1) - premium * (1.1 + 0.2 * stress))


def lp(tape, i, case, hedge=None, band=100):
    units = []
    stats, rows = replay(
        *tape.tapes[case],
        i,
        i + FOLD,
        "fixed_balanced",
        FEES[case][1],
        lp_budget=700 if hedge else 1000,
        min_outside_hours=24,
        inventory_sink=units,
    )
    pnl = stats["pnl_usdc"]
    if pnl is None or len(rows) != FOLD:
        raise ValueError("incomplete LP")
    if not hedge:
        return pnl
    stressed = case == "stress"
    cash, q = 300.0, 0.0
    for j, row in enumerate(rows):
        t = row["timestamp"]
        price = hedge.marks[t]
        if j:
            prev = hedge.marks[t - HOUR]
            f = q * prev * hedge.hourly.get(t, 0)
            cash += q * (prev - price) + (f * 0.5 if stressed and f > 0 else f)
        if cash <= 0.05 * price * q:
            cash -= 0.01 * q * price
            break
        target = units[j - 1] if 0 < j < FOLD - 1 else 0
        if not target or abs(target - q) * price >= band:
            target = min(target, 0.8 * cash / (0.20 * price))
            charge = 0.00075 * (1 + stressed) + (
                0.005 if stressed and j == FOLD - 1 else 0
            )
            cash -= charge * abs(q - target) * price
            q = target
    return pnl + cash - 300


def pair(long_prices, short, start, end, stress):
    # Two equal dollar legs. Spot paid from the same 1,000 as isolated margin.
    amount = 400
    fee = 0.002 * (1 + stress)
    q = amount / short.marks[start]
    cash = 1000 - amount - amount * fee
    for t in range(start + HOUR, end + HOUR, HOUR):
        old, p = short.marks[t - HOUR], short.marks[t]
        flow = q * old * short.hourly.get(t, 0.0)
        cash += q * (old - p) + (flow * 0.5 if flow > 0 and stress else flow)
        hit = cash < 0.05 * q * p
        if hit or t == end:
            value = amount * long_prices[t] / long_prices[start]
            return (
                cash
                + value
                - 1000
                - (0.00125 * value + 0.00075 * q * p) * (1 + stress)
                - 0.005 * q * p * (hit + stress)
            )


class Markets:
    def __init__(self, root, month, tape):
        self.eth = tape.spot
        self.btc = {t: p for t, p, *_ in read(root / f"BTC-{month}.json")["data"]}
        self.iv = dict(read(root / f"iv-{month}.json")["data"])
        self.futures = {
            k: Venue(read(root / f"{k}perp-{month}.json")) for k in ("BTC", "ETH")
        }
        self.lending = {}
        for name, uid in POOLS.items():
            items = read(root / f"{uid}.json")["data"]
            self.lending[name] = {
                int(
                    datetime.fromisoformat(
                        x["timestamp"].replace("Z", "+00:00")
                    ).timestamp()
                ): x["apyBase"]
                for x in items
                if x["apyBase"] is not None and x["tvlUsd"] >= 1e7
            }

    def apr(self, t):
        vals = {}
        for name, curve in self.lending.items():
            stamp = max((h for h in curve if h <= t), default=0)
            if t - stamp <= 48 * HOUR:
                vals[name] = curve[stamp]
        return vals

    def quotes(self, t):
        ts = range(t - 95 * HOUR, t + 1, HOUR)
        x = np.log([self.eth[h] / self.btc[h] for h in ts])
        z = float((x[-1] - x.mean()) / max(x.std(), 0.0001))
        long = "ETH" if z < 0 else "BTC"
        return {
            "z": z,
            "long": long,
            "apr": self.apr(t),
            "iv": self.iv.get(t),
            "funding": self.futures["ETH"].last_funding(t),
        }

    def realized(self, t, q, stress):
        a, b = t + HOUR, t + FOLD * HOUR
        short = self.futures["BTC" if q["long"] == "ETH" else "ETH"]
        long = self.eth if q["long"] == "ETH" else self.btc
        net = pair(long, short, a, b, stress)
        basis = derivative_trade(
            self.eth,
            self.futures["ETH"].marks,
            self.futures["ETH"].hourly,
            a,
            b,
            1 + stress,
            0.5 if stress else 1,
            0.005 if stress else 0,
        )
        if basis is None:
            raise ValueError("missing future quotes")
        out = {
            "pair": net,
            "basis": basis["trade_pnl"],
            "btc": spot([self.btc[a], self.btc[b]], 500, stress),
        }
        if q["iv"]:
            out["call_proxy"] = call(self.eth[a], self.eth[b], q["iv"], stress)
        if q["apr"]:
            name = max(q["apr"], key=q["apr"].get)
            rates = [self.apr(h).get(name) for h in range(a, b, HOUR)]
            out["missing_apy_hours"] = rates.count(None)
            growth = math.expm1(sum(math.log1p((y or 0.0) / 100) for y in rates) / 8760)
            out["lending"] = 1000 * growth * (0.7 if stress else 1) - 2 * (1 + stress)
        return out
