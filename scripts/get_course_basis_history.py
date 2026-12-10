"""Align public USDC perpetual marks and discrete funding with the LP market tape."""

import argparse
import csv
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from math import ceil, isfinite
from pathlib import Path
from urllib.parse import urlencode
from zipfile import ZipFile

from get_geometry_history import download

BINANCE = "https://data.binance.vision/data/futures/um/monthly"
BYBIT = "https://api.bybit.com/v5/market"
HYPERLIQUID = "https://api.hyperliquid.xyz/info"
FIRST = "ETHUSDC"
SECOND = "ETHPERP"


def archive_rows(url, sources):
    data = download(url)
    sha = hashlib.sha256(data).hexdigest()
    listed = download(url + ".CHECKSUM").decode().split()[0].lower()
    if listed != sha:
        raise ValueError(f"Binance checksum mismatch: {url}")
    sources[url] = sha
    with ZipFile(io.BytesIO(data)) as archive:
        if len(archive.namelist()) != 1:
            raise ValueError("Expected one CSV per source archive")
        records = csv.reader(archive.read(archive.namelist()[0]).decode().splitlines())
        return [r for r in records if r and r[0].isdigit()]


def collect_binance(months):
    prices, funding, sources = {}, [], {}
    for month in months:
        bars = f"{BINANCE}/markPriceKlines/{FIRST}/1h/{FIRST}-1h-{month}.zip"
        records = archive_rows(bars, sources)
        for row in records:
            prices[int(row[0]) // 1000 + 3600] = float(row[4])
        rates = f"{BINANCE}/fundingRate/{FIRST}/{FIRST}-fundingRate-{month}.zip"
        for row in archive_rows(rates, sources):
            funding.append((int(row[0]), float(row[2])))
    return prices, funding, sources


def bybit_fetch(route, args, sources):
    url = f"{BYBIT}/{route}?" + urlencode({"category": "linear", "symbol": SECOND, **args})
    payload = download(url)
    result = json.loads(payload)
    if result.get("retCode") != 0:
        raise ValueError(f"Bybit {route}: {result.get('retMsg', 'unknown API error')}")
    sources[url] = hashlib.sha256(payload).hexdigest()
    return result["result"]["list"]


def collect_bybit(start, end):
    prices, funding, sources = {}, {}, {}
    five_days = 5 * 86_400_000
    for left in range(start, end, five_days):
        right = min(left + five_days, end)
        bars = bybit_fetch("mark-price-kline", {
            "interval": 60, "start": left, "end": right - 1, "limit": 200,
        }, sources)
        rates = bybit_fetch("funding/history", {
            "startTime": left, "endTime": right - 1, "limit": 200,
        }, sources)
        for row in bars:
            prices[int(row[0]) // 1000 + 3600] = float(row[4])
        for row in rates:
            funding[int(row["fundingRateTimestamp"])] = float(row["fundingRate"])
    return prices, sorted(funding.items()), sources


def collect_hyperliquid(start, end):
    candles = {"type": "candleSnapshot", "req": {
        "coin": "ETH", "interval": "1h", "startTime": start, "endTime": end - 1,
    }}
    archive = download(HYPERLIQUID, candles)
    prices = {int(row["t"]) // 1000 + 3600: float(row["c"]) for row in json.loads(archive)}
    settlements = {}
    sources = {"hyperliquid:ETH:hourly_trade_candles": hashlib.sha256(archive).hexdigest()}
    span = 5 * 86_400_000
    for left in range(start, end, span):
        body = {"type": "fundingHistory", "coin": "ETH",
                "startTime": left, "endTime": min(left + span, end) - 1}
        data = download(HYPERLIQUID, body)
        sources[f"hyperliquid:ETH:funding:{left}"] = hashlib.sha256(data).hexdigest()
        for row in json.loads(data):
            when = int(row["time"])
            if left <= when < min(left + span, end):
                settlements[when] = float(row["fundingRate"])
    return prices, sorted(settlements.items()), sources


def aligned(venue, points, settlements, hours, funding_interval_hours=8):
    """Assign each settlement to its first observable hour without forward filling."""
    if not hours or any(t not in points or not isfinite(points[t]) or points[t] <= 0 for t in hours):
        raise ValueError(f"Incomplete marks for {venue}")
    moments = sorted(set(ts for ts, _ in settlements))
    max_gap_ms = funding_interval_hours * 3600_000 + 60_000
    if (len(moments) != len(settlements) or len(moments) < 2
            or moments[0] > hours[0] * 1000 + max_gap_ms
            or moments[-1] < hours[-1] * 1000 - max_gap_ms
            or any(b - a > max_gap_ms for a, b in zip(moments, moments[1:]))):
        raise ValueError(f"Funding history has a gap for {venue}")
    funded = {}
    hour_ns = 3600_000
    for when, rate in settlements:
        if not isfinite(rate) or abs(rate) >= 1:
            raise ValueError(f"Invalid funding for {venue}")
        stamp = ceil(when / hour_ns) * 3600
        funded[stamp] = funded.get(stamp, 0.0) + rate
    return {t: (points[t], funded.get(t, 0.0)) for t in hours}


def generate(history, out, allow_missing_second, second_venue):
    with history.open(newline="") as stream:
        timeline = [int(row["timestamp"]) for row in csv.DictReader(stream)]
    # The last mark of a monthly LP tape is midnight of the subsequent month.
    hours = timeline[:-1]
    if not hours or any(b - a != 3600 for a, b in zip(timeline, timeline[1:])):
        raise ValueError("LP tape must be contiguous")
    months = sorted({datetime.fromtimestamp(t - 3600, timezone.utc).strftime("%Y-%m")
                     for t in hours})
    start, end = (hours[0] - 3600) * 1000, timeline[-1] * 1000
    venues = {"bybit": (collect_bybit, f"Bybit {SECOND}", "mark candle", 8),
              "hyperliquid": (collect_hyperliquid, "Hyperliquid ETH", "trade candle close proxy", 1)}
    collect_second, venue_label, price_kind, interval = venues[second_venue]
    with ThreadPoolExecutor(max_workers=2) as executor:
        binance = executor.submit(collect_binance, months)
        another = executor.submit(collect_second, start, end)
        points, rates, sources = binance.result()
        first = aligned(FIRST, points, rates, hours)
        try:
            bpoints, brates, bsources = another.result()
            second = aligned(venue_label, bpoints, brates, hours, interval)
            sources.update(bsources)
            missing_second = None
        except (OSError, ValueError, KeyError) as error:
            if not allow_missing_second:
                raise
            second = {}
            missing_second = str(error)

    out.mkdir(parents=True, exist_ok=True)
    tape = out / "basis.csv"
    with tape.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("timestamp", "mark_a", "funding_a", "mark_b", "funding_b"))
        for t in hours:
            writer.writerow((t, *first[t], *second.get(t, ("", ""))))
    receipt = {
        "input_sha256": hashlib.sha256(history.read_bytes()).hexdigest(),
        "basis_sha256": hashlib.sha256(tape.read_bytes()).hexdigest(), "hours": len(hours),
        "quote_currency": "USDC", "venue_a": f"Binance {FIRST}", "venue_b": venue_label,
        "venue_b_price_kind": price_kind,
        "b_available": bool(second), "b_unavailable_reason": missing_second,
        "funding_events_a": sum(rate != 0 for _, rate in first.values()),
        "funding_events_b": sum(rate != 0 for _, rate in second.values()),
        "source_sha256": sources,
    }
    (out / "basis_manifest.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print({k: v for k, v in receipt.items() if k != "source_sha256"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", required=True, type=Path)
    parser.add_argument("--out", default=Path("runs/course-basis"), type=Path)
    parser.add_argument("--allow-missing-second", action="store_true")
    parser.add_argument("--second-venue", choices=("bybit", "hyperliquid"), default="bybit")
    args = parser.parse_args()
    generate(args.history, args.out, args.allow_missing_second, args.second_venue)
