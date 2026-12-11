"""Concentration, paired month resampling and intrawindow ETH mark risk."""

import csv
import json
from itertools import product
from pathlib import Path
from statistics import mean

import numpy as np
from run_v4 import H
from v4_markets import spot


def audit(rows, method):
    months = sorted({r["month"] for r in rows})
    monthly = {
        m: sum(r["excess"]["base"][method] for r in rows if r["month"] == m)
        for m in months
    }
    x = [r["excess"]["base"][method] for r in rows]
    nonzero = [x for x in monthly.values() if abs(x) > 1e-8]
    null = [
        sum(a * b for a, b in zip(nonzero, s))
        for s in product((-1, 1), repeat=len(nonzero))
    ]
    pairs = [sum(list(monthly.values())[j : j + 2]) for j in range(0, len(months), 2)]
    pair_null = [
        sum(a * b for a, b in zip(pairs, s))
        for s in product((-1, 1), repeat=len(pairs))
    ]
    return dict(
        monthly=monthly,
        remove_best_month=sum(x) - max(monthly.values()),
        remove_top3=sum(sorted(x)[:-3]),
        signflip=mean(v >= sum(x) - 1e-9 for v in null),
        paired_signflip=mean(v >= sum(x) - 1e-9 for v in pair_null),
        high_vol=sum(v for v, r in zip(x, rows) if r["descriptor"][3] >= 0.5),
        quiet=sum(v for v, r in zip(x, rows) if r["descriptor"][3] < 0.5),
    )


def hourly(rows, root):
    equity = peak = 10000.0
    worst = 0.0
    by_month = {}
    for r in rows:
        t = r["signal"]
        m = r["month"]
        if m not in by_month:
            with (root / "pools" / ("active-" + m) / "history.csv").open() as stream:
                by_month[m] = {
                    int(z["timestamp"]): float(z["reference"])
                    for z in csv.DictReader(stream)
                }
        marks = by_month[m]
        for j in range(1, 121):
            value = equity + r["benchmark"] * j / 120
            if r["flags"]["ridge"]:
                value += (
                    spot([marks[t + H], marks[t + j * H]], 500, False)
                    - r["benchmark"] * j / 1200
                )
            peak = max(peak, value)
            worst = max(worst, 1 - value / peak)
        assert (
            abs(value - equity - r["benchmark"] - r["excess"]["base"]["ridge"]) < 1e-7
        )
        equity = value
    return worst * 100


def main():
    rows = list(map(json.loads, Path("docs/v4/ledger.jsonl").read_text().splitlines()))
    result = {k: audit(rows, k) for k in ("ridge", "risk", "fixed")}
    result["ridge"]["hourly_drawdown_pct"] = hourly(rows, Path("runs"))
    for k in ("ridge", "risk"):
        x = np.array([r["excess"]["base"][k] for r in rows])
        result[k]["distribution"] = {
            str(j): float(np.quantile(x, j)) for j in (0.05, 0.5, 0.95)
        }
    Path("docs/v4/sensitivity.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
