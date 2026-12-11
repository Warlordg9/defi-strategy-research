"""Attribute historical cash abstention to mean edge, economic hurdle or uncertainty."""

import argparse
import json
from collections import Counter, defaultdict
from math import isfinite
from pathlib import Path
from statistics import median


def attribute(rows, summary):
    decisions = Counter(row["decision"] for row in rows)
    if dict(decisions) != summary["factory"]["decision_counts"]:
        raise ValueError("Journal and summary disagree on decision counts")
    threshold = summary["settings"]["min_edge_usdc"]
    bins = Counter({"nonpositive_mean": 0, "below_economic_hurdle": 0, "below_confidence_hurdle": 0,
                    "admitted": 0})
    by_route = defaultdict(list)
    for row in rows:
        candidates = row["candidates"]
        if not candidates:
            continue
        for route, candidate in candidates.items():
            values = candidate["mean_net_usdc"], candidate["lower_net_usdc"]
            if not all(isfinite(x) for x in values):
                raise ValueError("Nonfinite candidate score")
            by_route[route].append(values)
        mean = max(x["mean_net_usdc"] for x in candidates.values())
        lower = max(x["lower_net_usdc"] for x in candidates.values())
        if lower > threshold:
            bins["admitted"] += 1
        elif mean <= 0:
            bins["nonpositive_mean"] += 1
        elif mean <= threshold:
            bins["below_economic_hurdle"] += 1
        else:
            bins["below_confidence_hurdle"] += 1
    return {"candidate_decisions": sum(bins.values()), "reasons": dict(bins),
            "by_route": {route: {"evaluations": len(values), "mean_edge_median_usdc": median(x[0] for x in values),
                                 "mean_edge_max_usdc": max(x[0] for x in values),
                                 "lower_bound_max_usdc": max(x[1] for x in values)}
                         for route, values in by_route.items()},
            "other_decisions": dict(decisions), "threshold_usdc": threshold}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    with (args.source / "decisions.jsonl").open() as stream:
        rows = [json.loads(line) for line in stream]
    result = attribute(rows, json.loads((args.source / "summary.json").read_text()))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print("FACTORY_ABSTENTION", json.dumps(result, separators=(",", ":"), allow_nan=False))
