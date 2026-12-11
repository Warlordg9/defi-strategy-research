"""Rebuild one month of swap inputs and prove its historical fee schedule."""

import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import get_geometry_history as gh
from audit_v3_fee_protocol import TOPIC, abi_words, slot
from collect_v4 import MONTHS


def audit(first, last):
    with ThreadPoolExecutor(3) as ex:
        opening = ex.submit(slot, first - 1)
        closing = ex.submit(slot, last)
        batches = list(
            ex.map(
                lambda n: gh.read_rpc_blocks(
                    (n, min(n + 49_999, last)), topics=(TOPIC,)
                ),
                range(first, last + 1, 50_000),
            )
        )
    settings = opening.result()
    changes = []
    for batch in batches:
        for block in batch:
            for event in block["logs"]:
                a, b, c, d = abi_words(event["data"], 4)
                if (a, b) != settings:
                    raise ValueError("inconsistent protocol fee")
                settings = (c, d)
                changes.append(
                    dict(
                        block=block["header"]["number"],
                        index=event["logIndex"],
                        denominators=settings,
                    )
                )
    if closing.result() != settings:
        raise ValueError("incomplete protocol fee schedule")
    return dict(
        pool=gh.POOL,
        first_block=first,
        last_block=last,
        opening=opening.result(),
        closing=settings,
        changes=changes,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("runs"))
    parser.add_argument("--months", nargs="+", choices=MONTHS, default=MONTHS)
    args = parser.parse_args()
    for month in args.months:
        path = args.root / "pools" / ("active-" + month)
        if not (path / "history_manifest.json").exists():
            subprocess.run(
                [
                    sys.executable,
                    gh.__file__,
                    "--month",
                    month,
                    "--events",
                    "--source",
                    "rpc",
                    "--out",
                    str(path),
                ],
                check=True,
            )
        meta = json.loads((path / "history_manifest.json").read_text())
        result = audit(meta["first_block_queried"], meta["last_block_queried"])
        (path / "proof.json").write_text(json.dumps(result))
        print(month, result, flush=True)


if __name__ == "__main__":
    main()
