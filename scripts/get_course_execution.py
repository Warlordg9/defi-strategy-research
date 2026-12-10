"""Collect separate execution references and ingest sampled Hyperliquid context."""

import argparse
import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from get_course_basis_history import BINANCE, FIRST, HYPERLIQUID, archive_rows
from get_geometry_history import download


def collection(basis, out, context=None):
    with basis.open(newline="") as stream:
        market = list(csv.DictReader(stream))
    hours = [int(row["timestamp"]) for row in market]
    if not hours or any(right - left != 3600 for left, right in zip(hours, hours[1:])):
        raise ValueError("An hourly basis tape is required")
    months = sorted({datetime.fromtimestamp(t - 3600, timezone.utc).strftime("%Y-%m") for t in hours})
    hashes = {}
    venue_a = {}
    for month in months:
        url = f"{BINANCE}/klines/{FIRST}/1h/{FIRST}-1h-{month}.zip"
        for row in archive_rows(url, hashes):
            venue_a[int(row[0]) // 1000 + 3600] = (float(row[4]), float(row[7]))
    if not set(hours).issubset(venue_a):
        raise ValueError("Binance transaction-price history is incomplete")

    has_b = any(row["mark_b"] for row in market)
    venue_b = {}
    if has_b:
        query = {"type": "candleSnapshot", "req": {"coin": "ETH", "interval": "1h",
                 "startTime": (hours[0] - 3600) * 1000, "endTime": hours[-1] * 1000 - 1}}
        raw = download(HYPERLIQUID, query)
        hashes["hyperliquid:ETH:candleSnapshot"] = hashlib.sha256(raw).hexdigest()
        for row in json.loads(raw):
            close = float(row["c"])
            venue_b[int(row["t"]) // 1000 + 3600] = (close, float(row["v"]) * close)
        if not set(hours).issubset(venue_b):
            raise ValueError("Hyperliquid transaction-price history is incomplete")

    marks = {}
    if context:
        raw = context.read_bytes()
        hashes["independently_supplied_venue_context"] = hashlib.sha256(raw).hexdigest()
        with context.open(newline="") as stream:
            for row in csv.DictReader(stream):
                t = int(row["timestamp"])
                if t in marks:
                    raise ValueError("Duplicate Hyperliquid context hour")
                marks[t] = float(row["mark"]), float(row["oracle"])
        if not has_b or not set(hours).issubset(marks):
            raise ValueError("Supplied Hyperliquid context must cover every evaluated hour")

    out.mkdir(parents=True, exist_ok=True)
    result = out / "execution.csv"
    with result.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("timestamp", "trade_a", "volume_a", "trade_b", "volume_b", "venue_mark_b", "oracle_b"))
        for t in hours:
            writer.writerow((t, *venue_a[t], *venue_b.get(t, ("", "")), *marks.get(t, ("", ""))))
    manifest = {
        "execution_sha256": hashlib.sha256(result.read_bytes()).hexdigest(),
        "basis_sha256": hashlib.sha256(basis.read_bytes()).hexdigest(),
        "a_execution": "Binance ETHUSDC hourly trade close",
        "b_execution": "Hyperliquid ETH hourly trade close" if has_b else None,
        "b_valuation": ("supplied sampled mark" if context else "trade-close proxy") if has_b else None,
        "b_funding_notional": ("supplied sampled oracle" if context else "Binance ETHUSDC spot proxy") if has_b else None,
        "volume": "Binance quote volume and Hyperliquid base volume valued at hourly close",
        "raw_sha256": hashes,
    }
    (out / "execution_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--basis", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--context", type=Path, help="Closed-hour timestamp,mark,oracle CSV")
    args = p.parse_args()
    collection(args.basis, args.out, args.context)
