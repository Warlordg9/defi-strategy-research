"""Rebuild the compact, pre-decision feature vectors from verified local tapes."""

import argparse
import json
from pathlib import Path

from fml_signals import RegimeFilter
from run_v4 import tape_at


def export(root):
    model = json.loads(Path("docs/v4-model.json").read_text())
    features = {}
    month = None
    for line in Path("docs/v4/ledger.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row["month"] != month:
            month = row["month"]
            tape = tape_at(root, month)
            tape.prepare(model["threshold"], RegimeFilter(**model["regime"]))
        features[row["signal"]] = tape.at(row["signal"])["regime"]
    return json.dumps(features, indent=2, allow_nan=False) + "\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path("runs"))
    p.add_argument("--out", type=Path, default=Path("examples/review/features.json"))
    args = p.parse_args()
    args.out.write_text(export(args.root))
