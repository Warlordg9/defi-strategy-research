"""Read the Aave V3 Ethereum USDC supply index at comparison endpoints."""

import argparse
import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from get_geometry_history import closest_block, rpc

POOL = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"
USDC = "a0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
NORMALIZED_INCOME = "0xd15e0053"


def observation(timestamp):
    n = closest_block(timestamp)
    for _ in range(12):
        block, = rpc("eth_getBlockByNumber", [[hex(n), False]])
        observed = int(block["timestamp"], 16)
        if observed <= timestamp:
            break
        n -= 1
    else:
        raise ValueError("Could not locate a block at or before the snapshot")
    if timestamp - observed > 180:
        raise ValueError("Stale lending reference block")
    value, = rpc("eth_call", [[{"to": POOL, "data": NORMALIZED_INCOME + USDC.zfill(64)}, hex(n)]])
    ray = int(value, 16)
    if ray < 10**27:
        raise ValueError("Bad normalized income")
    return {"block": n, "hash": block["hash"], "observed_utc": observed, "index_ray": ray}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--basis", type=Path, required=True)
    parser.add_argument("--test-start", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    start = int(datetime.strptime(args.test_start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    with args.basis.open(newline="") as stream:
        dates = [int(row["timestamp"]) for row in csv.DictReader(stream)]
    if not dates or start not in dates or dates[-1] <= start:
        raise ValueError("Lending comparison dates disagree with the basis tape")
    opening, closing = observation(start), observation(dates[-1])
    if closing["index_ray"] < opening["index_ray"]:
        raise ValueError("Normalized income decreased")
    result = {"pool": POOL, "asset": "0x" + USDC, "window_start": start, "window_end": dates[-1],
              "opening": opening, "closing": closing, "opening_index_ray": opening["index_ray"],
              "closing_index_ray": closing["index_ray"]}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(result)


if __name__ == "__main__":
    main()
