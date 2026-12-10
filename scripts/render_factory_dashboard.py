"""Render audited replay runs as a portable dashboard with embedded data."""

import argparse
import json
from pathlib import Path

from run_strategy_factory import audit_rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args()
    runs = []
    for path in args.runs:
        summary = json.loads((path / "summary.json").read_text())
        with (path / "decisions.jsonl").open() as stream:
            rows = [json.loads(line) for line in stream]
        audit_rows(rows, summary["ledger_head_sha256"])
        runs.append({"summary": summary, "rows": rows})
    payload = json.dumps(runs, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    template = Path(__file__).with_name("factory-dashboard.html").read_text()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(template.replace("<!-- REPLAY_DATA -->", payload.replace("<", "\\u003c")))
    print(args.out)


if __name__ == "__main__":
    main()
