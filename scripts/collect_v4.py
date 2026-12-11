"""Historical auxiliary markets. Check Binance hashes before using quotes."""

import argparse
import json
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from get_course_basis_history import archive_rows
from get_geometry_history import download

MONTHS = [f"2025-{n:02}" for n in range(3, 13)] + [f"2026-{n:02}" for n in range(1, 12)]
ROOT = "https://data.binance.vision/data"

POOLS = {
    "aave": "aa70268e-4b52-42bf-a116-608b370f9501",
    "compound": "7da72d09-56ca-4ec5-a45f-59114353e487",
}


def market(key, month):
    start = datetime.fromisoformat(month + "-01").replace(tzinfo=timezone.utc)
    a = int(start.timestamp())
    b = a + 86400 * monthrange(start.year, start.month)[1]
    if key == "iv":
        url = (
            "https://www.deribit.com/api/v2/public/get_volatility_index_data"
            f"?currency=ETH&start_timestamp={a * 1000}&end_timestamp={b * 1000}&resolution=3600"
        )
        return {
            "source": url,
            "data": [
                [int(t) // 1000 + 3600, float(c)]
                for t, _, _, _, c in json.loads(download(url))["result"]["data"]
                if a <= t / 1000 < b
            ],
        }
    sources = {}
    if key in ("BTC", "ETH"):
        sym = key + "USDC"
        url = f"{ROOT}/spot/monthly/klines/{sym}/1h/{sym}-1h-{month}.zip"
        rows = archive_rows(url, sources)
        values = [
            [int(x[0]) // 1000000 + 3600, float(x[4]), float(x[7]), float(x[10])]
            for x in rows
        ]
    else:
        sym = key[:3] + "USDT"
        url = f"{ROOT}/futures/um/monthly"
        prices = archive_rows(
            f"{url}/markPriceKlines/{sym}/1h/{sym}-1h-{month}.zip", sources
        )
        funding = archive_rows(
            f"{url}/fundingRate/{sym}/{sym}-fundingRate-{month}.zip", sources
        )
        return {
            "sources": sources,
            "marks": [[int(x[0]) // 1000 + 3600, float(x[4])] for x in prices],
            "funding_ms": [[int(x[0]), float(x[2])] for x in funding],
        }
    if [v[0] for v in values] != list(range(a + 3600, b + 1, 3600)):
        raise ValueError(f"Incomplete {key} {month}")
    return {"sources": sources, "data": values}


def repair(out, symbol):
    # The published June 2026 monthly archive omits one day. Never forward fill marks.
    path = out / f"{symbol}perp-2026-06.json"
    obj = json.loads(path.read_text())
    marks = dict(obj["marks"])
    if len(marks) == 720:
        return
    ticker = symbol + "USDT"
    url = f"{ROOT}/futures/um/daily/markPriceKlines/{ticker}/1h/{ticker}-1h-2026-06-29.zip"
    for row in archive_rows(url, obj["sources"]):
        t = int(row[0]) // 1000 + 3600
        if t in marks and marks[t] != float(row[4]):
            raise ValueError("conflicting marks")
        marks[t] = float(row[4])
    if len(marks) != 720:
        raise ValueError("unresolved mark gap")
    obj["marks"] = sorted(marks.items())
    path.write_text(json.dumps(obj))


def collect(out):
    out.mkdir(parents=True, exist_ok=True)
    for uid in POOLS.values():
        path = out / f"{uid}.json"
        if not path.exists():
            path.write_bytes(download("https://yields.llama.fi/chart/" + uid))

    def grab(pair):
        key, m = pair
        path = out / f"{key}-{m}.json"
        if path.exists():
            return
        try:
            value = market(key, m)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(value, allow_nan=False))
            tmp.replace(path)
            print(key, m, "OK", flush=True)
        except Exception as exc:
            print(key, m, repr(exc), flush=True)

    with ThreadPoolExecutor(7) as ex:
        list(
            ex.map(
                grab,
                [(k, m) for k in ("BTC", "iv", "BTCperp", "ETHperp") for m in MONTHS],
            )
        )

    for symbol in ("BTC", "ETH"):
        repair(out, symbol)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    collect(p.parse_args().out)
