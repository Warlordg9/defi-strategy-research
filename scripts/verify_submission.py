"""Verify an extracted historical artifact against the checked-in course results."""
import argparse
import json
from pathlib import Path

from run_course_factory import source_digest
from run_strategy_factory import audit_rows

ROOT = Path(__file__).resolve().parents[1]
FOLD_METRICS = ("pnl_if_closed_usdc", "sleeve_drawdown_pct", "turnover_if_closed_usdc", "signal_fills")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def match(name, actual, expected):
    if actual != expected:
        raise ValueError(f"{name} differs from the published reference")


def published_folds(full):
    return [
        {**fold, "results": {
            route: {key: measures[key] for key in FOLD_METRICS}
            for route, measures in fold["results"].items()
        }}
        for fold in full
    ]


def verify(root, period, reference):
    expected = reference["periods"][period]
    summary = read_json(root / "summary.json")
    match("commit.txt", (root / "commit.txt").read_text().strip(), reference["replay_commit"])
    match("summary.json", summary, expected["summary"])
    match("folds.json", published_folds(read_json(root / "folds.json")), expected["folds"])

    source = expected["summary"]["input"]
    market_file = "combined.csv" if period == "february" else "history.csv"
    inputs = {market_file: "lp_sha256", "basis.csv": "basis_sha256",
              "execution.csv": "execution_sha256"}
    if "lending_sha256" in source:
        inputs["lending.json"] = "lending_sha256"
    for filename, key in inputs.items():
        match(filename, source_digest(root / filename), source[key])
    basis = read_json(root / "basis_manifest.json")
    match("Basis manifest LP hash", basis["input_sha256"], source["lp_sha256"])
    match("Basis manifest basis hash", basis["basis_sha256"], source["basis_sha256"])
    execution = read_json(root / "execution_manifest.json")
    expected_execution = source["execution"]
    match("Execution manifest", {key: execution[key] for key in expected_execution}, expected_execution)

    with (root / "decisions.jsonl").open(encoding="utf-8") as stream:
        audit_rows((json.loads(line) for line in stream), expected["summary"]["ledger_head_sha256"])
    return len(expected["folds"])


if __name__ == "__main__":
    reference = read_json(ROOT / "docs" / "replay-results.json")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("period", choices=reference["periods"])
    parser.add_argument("archive", type=Path, help="directory containing the extracted artifact")
    args = parser.parse_args()
    try:
        count = verify(args.archive, args.period, reference)
    except (KeyError, OSError, ValueError, TypeError) as error:
        parser.exit(1, f"{args.period}: {error}\n")
    print(f"{args.period}: inputs, summary, {count} folds and decision ledger verified.")
