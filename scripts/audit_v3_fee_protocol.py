"""Verify historical V3 LP fee-protocol settings against archived chain state."""

import argparse
import json
from pathlib import Path

from eth_utils import keccak

from get_geometry_history import POOL, read_rpc_blocks, rpc


TOPIC = "0x" + keccak(text="SetFeeProtocol(uint8,uint8,uint8,uint8)").hex()


def abi_words(raw, expected):
    raw = raw.removeprefix("0x")
    if len(raw) != expected * 64:
        raise ValueError("Invalid ABI response length")
    return [int(raw[i:i + 64], 16) for i in range(0, len(raw), 64)]


def slot(block):
    raw, = rpc("eth_call", [[{"to": POOL, "data": "0x3850c7bd"}, hex(block)]])
    word = abi_words(raw, 7)[5]
    if not 0 <= word <= 255:
        raise ValueError("Invalid packed feeProtocol")
    return word & 15, word >> 4


def audit(receipt):
    first, last = receipt["first_block_queried"], receipt["last_block_queried"]
    opening, closing = slot(first - 1), slot(last)
    changes = []
    settings = opening
    for left in range(first, last + 1, 25_000):
        blocks = read_rpc_blocks((left, min(left + 24_999, last)), topics=(TOPIC,))
        for item in blocks:
            for event in item["logs"]:
                old0, old1, new0, new1 = abi_words(event["data"], 4)
                if (old0, old1) != settings:
                    raise ValueError("Fee event chain differs from historical slot0")
                settings = (new0, new1)
                changes.append({"block": item["header"]["number"], "log_index": event["logIndex"],
                                "fee_denominators": settings})
    if settings != closing:
        raise ValueError("Historical slot0 closing value differs from the event chain")
    return {"opening": opening, "closing": closing, "changes": changes,
            "fee_protocol_zero_throughout": opening == closing == (0, 0) and not changes,
            "first_block": first, "last_block": last, "pool": POOL}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    results = {path.parent.name.removeprefix("active-"): audit(json.loads(path.read_text()))
               for path in sorted(args.input.glob("*/history_manifest.json"))}
    if len(results) != 6:
        raise ValueError("Six data manifests are required for an on-chain audit")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2) + "\n")
    print("PROTOCOL_FEE_AUDIT", json.dumps(results, separators=(",", ":")))
