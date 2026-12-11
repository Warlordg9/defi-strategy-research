"""Collect checksummed ETH hedging data and on-chain fee proof for the FML replay."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

from get_course_basis_history import archive_rows, collect_hyperliquid


HOLDOUT = tuple(f"2026-{month:02}" for month in range(1, 7))
FUTURES = "https://data.binance.vision/data/futures/um/monthly"
CONTRACT = "ETHUSDC"


def futures(month):
    prefix = f"{FUTURES}/markPriceKlines/{CONTRACT}/1h/{CONTRACT}-1h"
    source = {}
    marks = archive_rows(f"{prefix}-{month}.zip", source)
    rates = archive_rows(f"{FUTURES}/fundingRate/{CONTRACT}/{CONTRACT}-fundingRate-{month}.zip", source)
    return {
        "marks": [[int(row[0]) // 1000 + 3600, float(row[4])] for row in marks],
        "funding_ms": [[int(row[0]), float(row[2])] for row in rates],
        "source_sha256": source,
    }


def hedge_month(month):
    out = {"binance": futures(month), "hyperliquid": None}
    if month == "2026-06":
        start = datetime(2026, 6, 1, tzinfo=timezone.utc)
        end = datetime(2026, 6, 27, tzinfo=timezone.utc)
        try:
            marks, rates, source = collect_hyperliquid(int(start.timestamp() * 1000), int(end.timestamp() * 1000))
        except (URLError, ValueError, KeyError) as error:
            out["hyperliquid_missing"] = str(error)
        else:
            out["hyperliquid"] = {"marks": list(marks.items()), "funding_ms": rates, "source_sha256": source}
    return month, out


def write(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def audit_archives(directory):
    from audit_v3_fee_protocol import POOL, TOPIC, abi_words, slot, read_rpc_blocks

    def audit(month):
        tape = json.loads((directory / f"active-{month}" / "history_manifest.json").read_text())
        first, last = tape["first_block_queried"], tape["last_block_queried"]
        intervals = [(left, min(left + 49_999, last)) for left in range(first, last + 1, 50_000)]
        with ThreadPoolExecutor(max_workers=4) as executor:
            snapshots = [executor.submit(slot, boundary) for boundary in (first - 1, last)]
            batches = list(executor.map(lambda bounds: read_rpc_blocks(bounds, topics=(TOPIC,)), intervals))
            opening, closing = (snapshot.result() for snapshot in snapshots)
        settings = opening
        changes = []
        for batch in batches:
            for block in batch:
                for event in block["logs"]:
                    old0, old1, new0, new1 = abi_words(event["data"], 4)
                    if settings != (old0, old1):
                        raise ValueError(f"{month}: discontinuous fee protocol")
                    settings = new0, new1
                    changes.append({"block": block["header"]["number"], "log_index": event["logIndex"],
                                    "fee_denominators": settings})
        if settings != closing:
            raise ValueError(f"{month}: terminal fee protocol mismatch")
        return {"opening": opening, "closing": closing, "changes": changes,
                "fee_protocol_zero_throughout": opening == closing == (0, 0) and not changes,
                "first_block": first, "last_block": last, "pool": POOL}

    proofs = {}
    for month in HOLDOUT:
        proofs[month] = audit(month)
        write(directory / "protocol-fees.json", proofs)
        print(month, proofs[month]["opening"], proofs[month]["changes"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--part", choices=("hedges", "fees"), required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.part == "fees":
        audit_archives(args.out)
    else:
        with ThreadPoolExecutor(max_workers=6) as executor:
            for month, tape in executor.map(hedge_month, HOLDOUT):
                write(args.out / f"hedges-{month}.json", tape)
                print(month, len(tape["binance"]["marks"]), bool(tape["hyperliquid"]), flush=True)


if __name__ == "__main__":
    main()
