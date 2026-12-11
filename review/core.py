"""Deterministic accounting for the pilot contract. All internal amounts are micro-USDC."""

import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples/review"
MICRO = 10**6
LIMIT = 512 * 1024
HEADER = "start_utc,end_utc,capital_usdc,entered,gross_usdc,cost_usdc,interest_usdc,benchmark_usdc"
DATE = "%Y-%m-%dT%H:%M:%SZ"
NAMES = [
    "fee_rate",
    "volatility",
    "direction",
    "turnover",
    "basis",
    "age",
    "stress_probability",
]


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime(DATE)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def amount(x):
    if not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,6})?", x):
        raise ValueError("invalid decimal amount")
    v = int(Decimal(x) * MICRO)
    if abs(v) > 10**12:
        raise ValueError("amount exceeds 1,000,000")
    return v


def money(n):
    return format(Decimal(n) / MICRO, ".6f")


def parse(data):
    if len(data) > LIMIT:
        raise ValueError("file exceeds 512 KiB")
    lines = (
        data.decode("utf-8-sig").replace("\r\n", "\n").removesuffix("\n").split("\n")
    )
    if lines[0] != HEADER or not 2 <= len(lines) <= 1001:
        raise ValueError("expected exact CSV header and 1–1,000 rows")
    result = []
    for i, line in enumerate(lines[1:], 2):
        try:
            a, b, c, flag, g, f, r, h = line.split(",")
            start, end = [
                datetime.strptime(t, DATE).replace(tzinfo=timezone.utc) for t in (a, b)
            ]
            if (
                start.strftime(DATE) != a
                or end.strftime(DATE) != b
                or start.year < 2000
                or end.year > 2100
                or a >= b
                or (result and a < result[-1]["end"])
            ):
                raise ValueError("invalid UTC dates or overlapping intervals")
            cap, gross, cost, interest, benchmark = map(amount, (c, g, f, r, h))
            if cap <= 0 or (result and cap != result[0]["capital"]):
                raise ValueError("capital must be positive and constant")
            if flag not in ("0", "1") or cost < 0 or (flag == "0" and (gross or cost)):
                raise ValueError("inconsistent trade or cost")
            result.append(
                dict(
                    start=a,
                    end=b,
                    capital=cap,
                    entered=int(flag),
                    gross=gross,
                    cost=cost,
                    interest=interest,
                    benchmark=benchmark,
                )
            )
        except ValueError as exc:
            raise ValueError(f"line {i}: {exc}") from exc
    return result


def summarize(rows, multiplier=1):
    if multiplier not in (1, 2):
        raise ValueError("fee multiplier must be 1 or 2")
    months = defaultdict(int)
    gross = cost = interest = benchmark = wins = entries = 0
    peak = nav = rows[0]["capital"]
    drawdown = 0
    for r in rows:
        net = r["gross"] - multiplier * r["cost"] + r["interest"]
        edge = net - r["benchmark"]
        nav += net
        peak = max(peak, nav)
        drawdown = max(drawdown, (peak - nav) / peak)
        months[r["start"][:7]] += edge
        entries += r["entered"]
        wins += int(r["entered"] and edge > 0)
        gross += r["gross"]
        cost += multiplier * r["cost"]
        interest += r["interest"]
        benchmark += r["benchmark"]
    net = gross - cost + interest
    excess = net - benchmark
    best = max(months, key=months.get)
    return dict(
        windows=len(rows),
        entries=entries,
        winning_entries=wins,
        capital=money(rows[0]["capital"]),
        trade_net=money(gross - cost),
        cost=money(cost),
        interest=money(interest),
        net=money(net),
        benchmark=money(benchmark),
        excess=money(excess),
        best_month=best,
        without_best_month=money(excess - months[best]),
        drawdown_pct=round(100 * drawdown, 6),
    )


def audit(data):
    rows = parse(data)
    return {
        "schema": "review.v1",
        "currency": "USDC",
        "sha256": digest(data),
        "start": rows[0]["start"],
        "end": rows[-1]["end"],
        "base": summarize(rows),
        "double_cost": summarize(rows, 2),
    }


def decompose(model, vector):
    if vector is None:
        return None, None
    if any(
        len(v) != len(NAMES)
        for v in [vector, model["weights"], model["center"], model["scale"]]
    ):
        raise ValueError("feature count")
    terms = {
        name: w * (x - c) / s
        for name, w, x, c, s in zip(
            NAMES, model["weights"], vector, model["center"], model["scale"]
        )
    }
    return model["bias"] + sum(terms.values()), terms


def close(a, b):
    if not math.isclose(a, b, abs_tol=1e-8, rel_tol=0):
        raise ValueError(f"reconciliation failed: {a} versus {b}")


def replay():
    model = json.loads((ROOT / "docs/v4-model.json").read_text())
    features = json.loads((DEMO / "features.json").read_text())
    lines = [HEADER]
    history = []
    for line in (ROOT / "docs/v4/ledger.jsonl").read_text().splitlines():
        r = json.loads(line)
        t = r["signal"]
        score, terms = decompose(model, features[str(t)])
        if score is not None and r["score"] is not None:
            close(score, r["score"])
        elif score != r["score"]:
            raise ValueError("unavailable features")
        active = score is not None and score > 0
        if (
            active != r["flags"]["ridge"]
            or r["entry"] != t + 3600
            or r["end"] != t + 432000
        ):
            raise ValueError("execution mismatch")
        if r["rate_date"] >= utc(t)[:10]:
            raise ValueError("future rate")
        bm = 10000 * r["rate"] / 100 * 5 / 365
        close(bm, r["benchmark"])
        interest = bm * (0.9 if active else 1.0)
        ratio = r["exit_price"] / r["entry_price"]
        gross = 500 * (ratio - 1) if active else 0
        cost = 500 * 0.00125 * (1 + ratio) if active else 0
        for key, mult in [("base", 1), ("stress", 2)]:
            close(gross - cost * mult + interest - bm, r["excess"][key]["ridge"])
        if set(r["decisions"]) != {"fixed", "ucb", "thompson", "risk"}:
            raise ValueError("incomplete agent set")
        for agent, (winner, scores) in r["decisions"].items():
            if (
                scores.get("reserve") != 0
                or not all(math.isfinite(x) for x in scores.values())
                or max(scores, key=scores.get) != winner
                or r["flags"][agent] != (winner != "reserve")
            ):
                raise ValueError(f"inconsistent route: {agent}")
            for outcomes in r["excess"].values():
                close(outcomes[agent], outcomes[winner])
        lines.append(
            ",".join(
                [
                    utc(t),
                    utc(r["end"]),
                    "10000",
                    str(int(active)),
                    *[f"{v:.6f}" for v in (gross, cost, interest, bm)],
                ]
            )
        )
        r["proof"] = {
            "terms": terms,
            "bias": model["bias"],
            "gross": gross,
            "cost": cost,
            "interest": interest,
        }
        history.append(r)
    if len(history) != 89 or len(features) != 89:
        raise ValueError("incomplete replay")
    return ("\n".join(lines) + "\n").encode(), history


def verify():
    data, _ = replay()
    if data != (DEMO / "ridge.csv").read_bytes() or audit(data) != json.loads(
        (DEMO / "expected.json").read_text()
    ):
        raise ValueError("reference export differs")
    for path, sha in json.loads((DEMO / "checksums.json").read_text()).items():
        if digest((ROOT / path).read_bytes()) != sha:
            raise ValueError(f"snapshot mismatch: {path}")
    return audit(data)
