"""Reconstruct hourly Uniswap V2 reserves and LP-token supply from Ethereum."""

import argparse
import csv
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from get_geometry_history import START, END, read_rpc_blocks, rpc

POOL = "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc"
SYNC = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 64
PAIR = "0x" + POOL[2:].zfill(64)
GET_RESERVES = "0x0902f1ac"
TOTAL_SUPPLY = "0x18160ddd"


def state_at(block):
    reserves, supply = rpc("eth_call", [[{"to": POOL, "data": selector}, hex(block)]
                                      for selector in (GET_RESERVES, TOTAL_SUPPLY)])
    return (*reserve_words(reserves), int(supply, 16))


def reserve_words(data):
    data = data.removeprefix("0x")
    if len(data) < 128:
        raise ValueError("Invalid pair reserves")
    return int(data[:64], 16), int(data[64:128], 16)


def apply_logs(state, block):
    r0, r1, supply = state
    for event in sorted(block.get("logs", []), key=lambda row: row["logIndex"]):
        if event["address"].lower() != POOL:
            raise ValueError("Wrong pool in V2 history")
        topics = [topic.lower() for topic in event["topics"]]
        if topics[0] == SYNC:
            r0, r1 = reserve_words(event["data"])
        elif topics[0] == TRANSFER and len(topics) == 3:
            if topics[1] == ZERO:
                supply += int(event["data"], 16)
            elif topics[1] == PAIR and topics[2] == ZERO:
                supply -= int(event["data"], 16)
        else:
            raise ValueError("Unexpected event in V2 history")
    if min(r0, r1, supply) <= 0:
        raise ValueError("Non-positive reconstructed pool state")
    return r0, r1, supply


def generate(v3_manifest, out):
    manifest = json.loads(v3_manifest.read_text())
    first, last = manifest["first_block_queried"], manifest["last_block_queried"]
    state = state_at(first - 1)
    start_snapshot = state
    segment = 4_000
    spans = [(n, min(n + segment - 1, last)) for n in range(first, last + 1, segment)]
    rows = []
    end = START + 3600

    def v2_blocks(bounds):
        return read_rpc_blocks(bounds, POOL, (SYNC, TRANSFER))

    def capture(ts):
        r0, r1, supply = state
        rows.append((ts, r0 / 10**6, r1 / 10**18, supply / 10**18))

    with ThreadPoolExecutor(max_workers=2) as executor:
        for index, blocks in enumerate(executor.map(v2_blocks, spans), 1):
            for block in blocks:
                timestamp = block["header"]["timestamp"]
                while end <= min(timestamp, END):
                    capture(end)
                    end += 3600
                state = apply_logs(state, block)
            if index % 12 == 0:
                print(f"V2: read {index}/{len(spans)} windows", flush=True)
    while end <= END:
        capture(end)
        end += 3600
    closing_snapshot = state_at(last)
    if state != closing_snapshot:
        raise ValueError("Reconstructed V2 reserves or supply disagree with final archive state")

    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("timestamp", "reserve_usdc", "reserve_weth", "total_supply"))
        writer.writerows(rows)
    receipt = {
        "pool": POOL, "first_block_queried": first, "last_block_queried": last, "hours": len(rows),
        "opening_reserves_and_supply_raw": start_snapshot,
        "verified_final_reserves_and_supply_raw": closing_snapshot,
        "normalized_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
    }
    out.with_suffix(".manifest.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v3-manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("runs/lp-project/v2.csv"))
    args = parser.parse_args()
    generate(args.v3_manifest, args.out)


if __name__ == "__main__":
    main()
