"""Collect checksummed ETH derivative data and on-chain Aave V3 indices for the stress study."""

import argparse
import csv
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from calendar import monthrange
from pathlib import Path
from urllib.error import HTTPError

from get_course_basis_history import archive_rows, collect_hyperliquid
from get_course_lending import NORMALIZED_INCOME, POOL, USDC
from get_geometry_history import closest_block, download, rpc


MONTHS = ("2025-03", "2025-04", "2025-05", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11")
DATED = {
    "2025-03": ("250328", "250627"), "2025-04": ("250627",), "2025-05": ("250627",),
    "2026-07": ("260925",), "2026-08": ("260925",), "2026-09": ("260925", "261225"),
    "2026-10": ("261225",), "2026-11": ("261225",),
}
DELIVERY_ONLY = {"2025-06": "250627", "2025-09": "250926", "2025-12": "251226",
                 "2026-03": "260327", "2026-06": "260626"}
ARCHIVE = "https://data.binance.vision/data"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS3MO"
FRED_RANGES = (("2025-02-20", "2026-09-30"), ("2026-09-25", "2026-11-30"))
AUSDC = "0x98c23e9d8f34fefb1b7bd6a91b7ff122f4e16f5c"


def anchor(month):
    day = datetime.fromisoformat(month + "-01").replace(tzinfo=timezone.utc)
    return int((day + timedelta(hours=119)).timestamp())


def derivative_month(month):
    sources = {}
    folder = f"{ARCHIVE}/futures/um/monthly"
    spot = archive_rows(f"{ARCHIVE}/spot/monthly/klines/ETHUSDT/1h/ETHUSDT-1h-{month}.zip", sources)
    spot_usdc = archive_rows(f"{ARCHIVE}/spot/monthly/klines/ETHUSDC/1h/ETHUSDC-1h-{month}.zip", sources)
    marks = archive_rows(f"{folder}/markPriceKlines/ETHUSDC/1h/ETHUSDC-1h-{month}.zip", sources)
    rates = archive_rows(f"{folder}/fundingRate/ETHUSDC/ETHUSDC-fundingRate-{month}.zip", sources)
    prices = {}
    unavailable = {}
    for suffix in DATED[month]:
        symbol = f"ETHUSDT_{suffix}"
        try:
            rows = archive_rows(f"{folder}/klines/{symbol}/1h/{symbol}-1h-{month}.zip", sources)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            unavailable[symbol] = 404
            continue
        prices[suffix] = [[int(r[0]) // 1000 + 3600, float(r[4]), float(r[5])] for r in rows]
    return {"spot_usdt": [[int(r[0]) // 1_000_000 + 3600, float(r[4])] for r in spot],
            "spot_usdc": [[int(r[0]) // 1_000_000 + 3600, float(r[4])] for r in spot_usdc],
            "perp_mark_usdc": [[int(r[0]) // 1000 + 3600, float(r[4])] for r in marks],
            "funding_ms": [[int(r[0]), float(r[2])] for r in rates],
            "dated_usdt": prices, "unavailable_contracts": unavailable, "source_sha256": sources}


def delivery_month(item):
    month, suffix = item
    sources = {}
    symbol = "ETHUSDT_" + suffix
    spot = archive_rows(f"{ARCHIVE}/spot/monthly/klines/ETHUSDT/1h/ETHUSDT-1h-{month}.zip", sources)
    rows = archive_rows(f"{ARCHIVE}/futures/um/monthly/klines/{symbol}/1h/{symbol}-1h-{month}.zip", sources)
    return month, {"spot_usdt": [[int(r[0]) // 1_000_000 + 3600, float(r[4])] for r in spot],
                   "dated_usdt": {suffix: [[int(r[0]) // 1000 + 3600, float(r[4]), float(r[5])] for r in rows]},
                   "source_sha256": sources}


def hyperliquid_month(month):
    start = datetime.fromisoformat(month + "-01").replace(tzinfo=timezone.utc)
    end = start + timedelta(days=monthrange(start.year, start.month)[1])
    prices, funding, sources = collect_hyperliquid(int(start.timestamp() * 1000), int(end.timestamp() * 1000))
    return month, {"perp_mark_usdc": list(prices.items()), "funding_ms": funding, "source_sha256": sources}


def onchain_index(stamp):
    block_number = closest_block(stamp)
    for _ in range(12):
        block, = rpc("eth_getBlockByNumber", [[hex(block_number), False]])
        observed = int(block["timestamp"], 16)
        if observed <= stamp:
            break
        block_number -= 1
    else:
        raise ValueError(f"No nonfuture Ethereum block at {stamp}")
    if stamp - observed > 180:
        raise ValueError(f"Stale Aave snapshot at {stamp}")
    index, free = rpc("eth_call", [
        [{"to": POOL, "data": NORMALIZED_INCOME + USDC.zfill(64)}, hex(block_number)],
        [{"to": "0x" + USDC, "data": "0x70a08231" + AUSDC[2:].lower().zfill(64)}, hex(block_number)],
    ])
    if int(index, 16) < 10**27:
        raise ValueError("Invalid Aave normalized income")
    return {"index_ray": int(index, 16), "free_usdc_proxy": int(free, 16) / 10**6,
            "block": block_number, "block_hash": block["hash"], "observed_utc": observed}


def store(path, result):
    path.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


def collect(args):
    args.out.mkdir(parents=True, exist_ok=True)
    if args.part == "derivatives":
        with ThreadPoolExecutor(max_workers=8) as executor:
            for month, tape in zip(MONTHS, executor.map(derivative_month, MONTHS), strict=True):
                store(args.out / f"derivatives-{month}.json", tape)
                print(month, len(tape["spot_usdt"]), len(tape["funding_ms"]),
                      list(tape["dated_usdt"]), tape["unavailable_contracts"], flush=True)
        for venue, host, pair in (("um", "fapi.binance.com", "ETHUSDT"), ("cm", "dapi.binance.com", "ETHUSD")):
            url = f"https://{host}/futures/data/delivery-price?pair={pair}"
            try:
                payload = download(url, attempts=2)
                result = json.loads(payload)
                if isinstance(result, list):
                    store(args.out / f"delivery-{venue}.json", {"source": url, "sha256": hashlib.sha256(payload).hexdigest(),
                                                                "observations": result})
            except (OSError, ValueError) as exc:
                print(f"{venue} delivery feed unavailable: {exc}", flush=True)
    elif args.part == "hyperliquid":
        with ThreadPoolExecutor(max_workers=5) as executor:
            for month, tape in executor.map(hyperliquid_month, MONTHS[3:]):
                store(args.out / f"hyperliquid-{month}.json", tape)
                print(month, len(tape["perp_mark_usdc"]), len(tape["funding_ms"]), flush=True)
    elif args.part == "delivery":
        with ThreadPoolExecutor(max_workers=5) as executor:
            for month, tape in executor.map(delivery_month, DELIVERY_ONLY.items()):
                store(args.out / f"delivery-only-{month}.json", tape)
                print(month, list(tape["dated_usdt"]), flush=True)
    elif args.part == "lp-fees":
        from audit_v3_fee_protocol import audit

        paths = sorted(args.out.glob("active-*/history_manifest.json"))
        if not paths:
            raise ValueError("No LP manifests to audit")
        with ThreadPoolExecutor(max_workers=2) as executor:
            audited = executor.map(audit, (json.loads(path.read_text()) for path in paths))
            result = {path.parent.name.removeprefix("active-"): proof for path, proof in zip(paths, audited, strict=True)}
        store(args.out / "protocol-fees.json", result)
    elif args.part == "aave":
        dates = [anchor(month) + step * 5 * 86400 for month in MONTHS for step in range(6)]
        results = {}
        with ThreadPoolExecutor(max_workers=5) as executor:
            for stamp, index in zip(dates, executor.map(onchain_index, dates), strict=True):
                results[str(stamp)] = index
                store(args.out / "aave-index.json", results)
                if len(results) % 6 == 0:
                    print("Aave", len(results), "observations", flush=True)
    else:
        combined = {}
        for start, end in FRED_RANGES:
            result = download(f"{FRED}&cosd={start}&coed={end}")
            for row in csv.DictReader(result.decode().splitlines()):
                day, value = row["observation_date"], row["DGS3MO"]
                if value and combined.get(day) and value != combined[day]:
                    raise ValueError(f"Treasury vintages disagree for {day}")
                combined[day] = value or combined.get(day, "")
        if not combined or max(combined) < "2026-11-29":
            raise ValueError("Incomplete Treasury tape")
        result = ("observation_date,DGS3MO\n" +
                  "".join(f"{day},{combined[day]}\n" for day in sorted(combined))).encode()
        (args.out / "dgs3mo.csv").write_bytes(result)
        print("FRED", len(combined), hashlib.sha256(result).hexdigest(), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--part", choices=("derivatives", "hyperliquid", "delivery", "aave", "lp-fees", "rates"), required=True)
    collect(parser.parse_args())
