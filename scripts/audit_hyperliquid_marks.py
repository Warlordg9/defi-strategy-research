"""Measure price-proxy errors against public Hyperliquid derivative-ticker samples."""

import argparse
import csv
import gzip
import hashlib
import json
from datetime import datetime, timezone
from io import BytesIO, TextIOWrapper
from math import isfinite, log
from pathlib import Path
from statistics import median

from get_geometry_history import download


HOUR = 3600
MAX_AGE = 120


def asof_prices(payload, start):
    closes = {start + offset * HOUR for offset in range(1, 25)}
    by_hour = {}
    with TextIOWrapper(gzip.GzipFile(fileobj=BytesIO(payload)), newline="") as stream:
        for row in csv.DictReader(stream):
            if row["exchange"] != "hyperliquid" or row["symbol"] != "ETH":
                raise ValueError("Unexpected market in reference sample")
            if not row.get("index_price") or not row.get("mark_price"):
                continue
            observed = max(int(row["timestamp"]), int(row["local_timestamp"]))
            close = (observed // (HOUR * 1_000_000) + 1) * HOUR
            lag = close - observed / 1_000_000
            mark, index = float(row["mark_price"]), float(row["index_price"])
            if (close in closes and 0 < lag <= MAX_AGE and min(mark, index) > 0
                    and isfinite(mark) and isfinite(index)
                    and (close not in by_hour or by_hour[close][0] <= observed)):
                by_hour[close] = (observed, mark, index)
    return by_hour


def read_hourly(path):
    with path.open(newline="") as stream:
        return {int(row["timestamp"]): row for row in csv.DictReader(stream)}


def audit(month, source, out):
    day = datetime.strptime(month + "-01", "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start = int(day.timestamp())
    url = f"https://datasets.tardis.dev/v1/hyperliquid/derivative_ticker/{day:%Y/%m/%d}/ETH.csv.gz"
    raw = download(url)
    observed = asof_prices(raw, start)
    spot = read_hourly(source / "history.csv")
    bases = read_hourly(source / "basis.csv")
    rows = []
    for hour, (stamp, mark, index) in sorted(observed.items()):
        if hour not in spot or hour not in bases or not bases[hour]["mark_b"]:
            continue
        ref = float(spot[hour]["reference"])
        trade = float(bases[hour]["mark_b"])
        rate = float(bases[hour]["funding_b"])
        rows.append({"timestamp": hour, "source_age_seconds": hour - stamp / 1_000_000,
                     "mark": mark, "oracle": index, "mark_proxy": trade, "oracle_proxy": ref,
                     "funding_rate": rate, "mark_error_bps": 10_000 * log(trade / mark),
                     "oracle_error_bps": 10_000 * log(ref / index),
                     "long_one_eth_funding_delta_usdc": -rate * (ref - index)})
    if len(rows) < 20:
        raise ValueError(f"Insufficient matched reference observations: {len(rows)}")
    if not any(row["funding_rate"] for row in rows):
        raise ValueError("No funding settlement has a matched reference observation")
    report = {"month": month, "hours": len(rows), "url": url, "raw_sha256": hashlib.sha256(raw).hexdigest(),
              "max_sample_age_seconds": max(m["source_age_seconds"] for m in rows),
              "mark_median_abs_bps": median(abs(m["mark_error_bps"]) for m in rows),
              "mark_max_abs_bps": max(abs(m["mark_error_bps"]) for m in rows),
              "oracle_median_abs_bps": median(abs(m["oracle_error_bps"]) for m in rows),
              "oracle_max_abs_bps": max(abs(m["oracle_error_bps"]) for m in rows),
              "long_one_eth_funding_delta_usdc": sum(m["long_one_eth_funding_delta_usdc"] for m in rows)}
    out.mkdir(parents=True, exist_ok=True)
    (out / "mark-audit.json").write_text(json.dumps({**report, "rows": rows}, indent=2) + "\n")
    print("HL_MARK_AUDIT", json.dumps(report, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--month", required=True)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    audit(args.month, args.source, args.out)
