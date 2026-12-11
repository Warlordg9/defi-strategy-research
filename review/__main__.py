"""Customer-facing CLI. No scientific dependencies required."""

import argparse
import json
from pathlib import Path

from .core import LIMIT, audit, replay, utc, verify


def main():
    parser = argparse.ArgumentParser(prog="python -m review")
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser(
        "verify", help="Recompute all 89 Ridge decisions and validate the snapshot"
    )
    cmd.add_parser("audit", help="Review a fixed-capital CSV").add_argument(
        "csv", type=Path
    )
    cmd.add_parser("explain", help="Trace a decision").add_argument(
        "day", help="UTC date, e.g. 2026-02-05"
    )
    cmd.add_parser("build", help="Rebuild the standalone browser app")
    serve = cmd.add_parser("serve", help="Serve the dashboard and API on loopback")
    serve.add_argument("--port", type=int, default=8090)
    serve.add_argument(
        "--container",
        action="store_true",
        help="Bind all interfaces inside Docker only",
    )
    args = parser.parse_args()
    try:
        if args.command == "verify":
            output = verify()
        elif args.command == "audit":
            with args.csv.open("rb") as stream:
                output = audit(stream.read(LIMIT + 1))
        elif args.command == "explain":
            verify()
            _, history = replay()
            row = next((r for r in history if utc(r["signal"])[:10] == args.day), None)
            if row is None:
                raise ValueError("no decision on this date")
            trade = row["flags"]["ridge"]
            output = dict(
                signal=utc(row["signal"]),
                decision="ETH" if trade else "reserve",
                score=row["score"],
                entry=utc(row["entry"]) if trade else None,
                end=utc(row["end"]),
                entry_price=row["entry_price"] if trade else None,
                exit_price=row["exit_price"] if trade else None,
                excess=row["excess"]["base"]["ridge"],
                benchmark=row["benchmark"],
                agents={
                    k: dict(
                        route=winner, scores=scores, excess=row["excess"]["base"][k]
                    )
                    for k, (winner, scores) in row["decisions"].items()
                },
                **row["proof"],
            )
        elif args.command == "build":
            from .build import build

            build()
            return
        else:
            from .api import serve

            serve(args.port, args.container)
            return
        print(json.dumps(output, indent=2, allow_nan=False))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
