"""Summarize paired monthly tests without treating folds as independent IID draws."""

import argparse
import json
from itertools import product
from pathlib import Path
from random import Random
from statistics import mean, median

from run_active_validation import POLICIES, PROTOCOLS


MONTHS = ("2025-03", "2025-04", "2025-05", "2026-07", "2026-08", "2026-09")


def paired(month_means):
    n = len(month_means)
    point = mean(month_means)
    rng = Random(21)
    draws = sorted(mean(rng.choices(month_means, k=n)) for _ in range(4096))
    permuted = (mean(sign * edge for sign, edge in zip(signs, month_means, strict=True))
                for signs in product((-1, 1), repeat=n))
    p = sum(abs(x) >= abs(point) - 1e-12 for x in permuted) / 2**n
    return {"mean_usdc": point, "monthly_cluster_bootstrap_95_usdc": [draws[102], draws[3993]],
            "symmetric_cluster_sign_flip_p": p, "positive_months": sum(x > 0 for x in month_means)}


def summarize(datasets):
    sources = {dataset["month"]: dataset for dataset in datasets}
    if sorted(sources) != list(MONTHS) or len(datasets) != len(MONTHS):
        raise ValueError("All six frozen months must appear exactly once")
    if any(len(x["folds"]) != 5 for x in sources.values()):
        raise ValueError("Each frozen month must have five complete folds")
    report = {}
    for protocol in PROTOCOLS:
        monthly = {month: {policy: [fold["results"][protocol][policy] for fold in sources[month]["folds"]]
                           for policy in POLICIES} for month in MONTHS}
        pooled = {policy: [row for month in MONTHS for row in monthly[month][policy]] for policy in POLICIES}
        if any(row["pnl_usdc"] is None for rows in pooled.values() for row in rows):
            raise ValueError("At least one terminal model unwind did not execute")
        metrics = {policy: {
            "mean_pnl_usdc": mean(r["pnl_usdc"] for r in rows),
            "median_pnl_usdc": median(r["pnl_usdc"] for r in rows),
            "worst_five_mean_usdc": mean(sorted(r["pnl_usdc"] for r in rows)[:5]),
            "mean_drawdown_pct": mean(r["sleeve_drawdown_pct"] for r in rows),
            "max_drawdown_pct": max(r["sleeve_drawdown_pct"] for r in rows),
            "mean_turnover_usdc": mean(r["turnover_usdc"] for r in rows),
            "resets": sum(r["resets"] for r in rows),
            "band_changes": sum(r["band_changes"] for r in rows),
            "risk_locks": sum(r["risk_locked"] for r in rows),
        } for policy, rows in pooled.items()}
        edges = {month: mean(row["pnl_usdc"] for row in rows["adaptive"])
                 - mean(row["pnl_usdc"] for row in rows["fixed_balanced"]) for month, rows in monthly.items()}
        report[protocol] = {"controls": metrics, "adaptive_minus_fixed_monthly": edges,
                            "primary_contrast": paired(list(edges.values()))}
    return {"months": list(MONTHS), "folds": 5 * len(MONTHS),
            "sources": {month: sources[month]["inputs"] for month in MONTHS}, "results": report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = summarize([json.loads(path.read_text()) for path in sorted(args.input.glob("*/summary.json"))])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print("ACTIVE_VALIDATION", json.dumps(report, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    main()
