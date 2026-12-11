"""Replay a fixed width on the adaptive policy's recorded reset decision times."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean

from backtest_geometry import load_history
from run_active_validation import FOLD, load_events, lp_fee_tape, replay, sha256
from run_strategy_factory import audit_rows
from summarize_active_validation import MONTHS, paired


def compare(source):
    receipt = json.loads((source / "summary.json").read_text())
    history, event_file = source / "history.csv", source / "swap_events.csv"
    if (sha256(history) != receipt["inputs"]["normalized_sha256"]
            or sha256(event_file) != receipt["inputs"]["event_sha256"]):
        raise ValueError("Timing audit requires the exact frozen market tape")
    bars = load_history(history)
    events = load_events(event_file, bars)
    bars, events = lp_fee_tape(bars, events, receipt["inputs"].get("lp_fee_fraction", 1.0))
    starts = {bar.timestamp: index for index, bar in enumerate(bars)}
    journal = defaultdict(list)
    with (source / "decisions.jsonl").open() as stream:
        for line in stream:
            row = json.loads(line)
            index = row.pop("fold")
            if row.pop("policy") == "adaptive":
                journal[index].append(row)
    comparisons = []
    for fold in receipt["folds"]:
        left = starts[fold["start"]]
        actual = fold["results"]["primary"]["adaptive"]
        rows = journal[left]
        audit_rows(rows, expected=actual["ledger_sha256"])
        times = {row["signal"] for row in rows if row["attempt"] == "reset"}
        fixed, _ = replay(bars, events, left, left + FOLD, "fixed_balanced", "primary", reset_schedule=times)
        comparisons.append({"start": fold["start"], "attempts": len(times), "fixed": fixed,
                            "adaptive_pnl_usdc": actual["pnl_usdc"], "adaptive_resets": actual["resets"],
                            "adaptive_minus_fixed_usdc": actual["pnl_usdc"] - fixed["pnl_usdc"]})
    return receipt["month"], comparisons


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    cohorts = dict(compare(path.parent) for path in sorted(args.input.glob("*/summary.json")))
    if sorted(cohorts) != list(MONTHS):
        raise SystemExit("Timing audit requires every frozen month")
    monthly = {month: mean(fold["adaptive_minus_fixed_usdc"] for fold in comparisons)
               for month, comparisons in cohorts.items()}
    summary = {"monthly_edges_usdc": monthly, "contrast": paired(list(monthly.values())),
               "adaptive_resets": sum(f["adaptive_resets"] for c in cohorts.values() for f in c),
               "fixed_resets": sum(f["fixed"]["resets"] for c in cohorts.values() for f in c)}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({**summary, "folds": cohorts}, indent=2, allow_nan=False) + "\n")
    print("TIMING_ABLATION", json.dumps(summary, separators=(",", ":"), allow_nan=False))
