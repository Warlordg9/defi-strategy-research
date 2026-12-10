"""Build the January 2025 pilot from finalized Ethereum logs and Binance spot closes."""

import csv
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import sleep
from urllib.error import URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from geometry_market import Bar, POOL_FEE

POOL = "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8"  # USDC (token0) / WETH (token1)
SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
PORTAL = "https://portal.sqd.dev/datasets/ethereum-mainnet/stream"
BINANCE = "https://data.binance.vision/data/spot/monthly/klines/ETHUSDC/1h/ETHUSDC-1h-2025-01.zip"
START = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
SPLIT = int(datetime(2025, 1, 16, tzinfo=timezone.utc).timestamp())
END = int(datetime(2025, 2, 1, tzinfo=timezone.utc).timestamp())


def download(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(url, data=data, headers={
        "Content-Type": "application/json", "User-Agent": "defi-geometry-research/0.1",
    })
    for attempt in range(3):
        try:
            with urlopen(request, timeout=40) as response:
                return response.read()
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            sleep(1 + 2 * attempt)


def closest_block(timestamp):
    payload = json.loads(download(f"https://coins.llama.fi/block/ethereum/{timestamp}"))
    return int(payload["height"])


def read_blocks(bounds):
    first, last = bounds
    response = download(PORTAL, {
        "type": "evm", "fromBlock": first, "toBlock": last, "includeAllBlocks": True,
        "fields": {"block": {"number": True, "timestamp": True}, "log": {
            "logIndex": True, "data": True, "address": True, "topics": True,
        }},
        "logs": [{"address": [POOL], "topic0": [SWAP]}],
    })
    blocks = [json.loads(line) for line in response.splitlines() if line.strip()]
    numbers = [int(block["header"]["number"]) for block in blocks]
    if numbers != list(range(first, last + 1)):
        raise ValueError(f"Incomplete SQD range {first}–{last}")
    return blocks


def signed(word):
    value = int(word, 16)
    return value - 2**256 if value >= 2**255 else value


def decode_swap(log_event):
    if log_event["address"].lower() != POOL or log_event["topics"][0].lower() != SWAP:
        raise ValueError("Unexpected event in pool history")
    data = log_event["data"].removeprefix("0x")
    if len(data) != 320:
        raise ValueError("Expected five ABI words in Swap")
    amount0 = signed(data[:64]) / 10**6
    amount1 = signed(data[64:128]) / 10**18
    sqrt_price = int(data[128:192], 16) / 2**96
    liquidity = int(data[192:256], 16)
    price = 10**12 / sqrt_price**2
    volume = max(abs(amount0), abs(amount1) * price)
    fee_notional = (max(0.0, amount0) + max(0.0, amount1) * price) * POOL_FEE
    if not 100 < price < 100_000 or liquidity <= 0 or volume <= 0:
        raise ValueError("Implausible pool observation")
    return price, liquidity, amount0, volume, fee_notional


def binance_closes(archive):
    closes = {}
    with ZipFile(io.BytesIO(archive)) as zip_file:
        rows = csv.reader(zip_file.read("ETHUSDC-1h-2025-01.csv").decode().splitlines())
        for row in rows:
            if row[0] == "open_time":
                continue
            timestamp = int(row[0])
            seconds = timestamp // (10**6 if timestamp >= 10**15 else 10**3)
            closes[seconds + 3600] = float(row[4])
    if set(closes) != set(range(START + 3600, END + 1, 3600)):
        raise ValueError("Incomplete Binance January 2025 spot archive")
    return closes


def main():
    out = Path("runs/geometry")
    out.mkdir(parents=True, exist_ok=True)
    archive = download(BINANCE)
    closes = binance_closes(archive)
    begin_block = closest_block(START - 12 * 3600) - 30
    end_block = closest_block(END) + 30
    print(f"Reading finalized pool logs over blocks {begin_block}–{end_block}", flush=True)
    batches = [(n, min(n + 11_999, end_block)) for n in range(begin_block, end_block + 1, 12_000)]
    intervals = {}
    swap_count = 0
    with ThreadPoolExecutor(max_workers=4) as executor:
        for blocks in executor.map(read_blocks, batches):
            for block in blocks:
                timestamp = int(block["header"]["timestamp"])
                if timestamp >= END:
                    continue
                interval_end = (timestamp // 3600 + 1) * 3600
                logs = sorted(block.get("logs", []), key=lambda row: row["logIndex"])
                for log_event in logs:
                    price, liquidity, flow, volume, fee = decode_swap(log_event)
                    entry = intervals.setdefault(interval_end, [0.0] * 5)
                    entry[:2] = price, liquidity
                    entry[2] += flow
                    entry[3] += volume
                    entry[4] += fee
                    swap_count += START <= timestamp < END

    prior = [timestamp for timestamp in intervals if timestamp <= START]
    if not prior:
        raise ValueError("No previous pool price available for the first bar")
    price, liquidity = intervals[max(prior)][:2]
    bars = []
    for end, reference in sorted(closes.items()):
        if end in intervals:
            price, liquidity, flow, volume, fees = intervals[end]
        else:
            flow = volume = fees = 0.0
        bars.append(asdict(Bar(end, reference, price, flow, volume, fees, liquidity)))

    result = out / "history.csv"
    with result.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(bars[0]))
        writer.writeheader()
        writer.writerows(bars)
    manifest = {
        "pool": POOL, "swap_logs": swap_count, "hours_with_swaps": sum(b["volume"] > 0 for b in bars),
        "first_block_queried": begin_block, "last_block_queried": end_block,
        "raw_query": {"url": PORTAL, "topic0": SWAP, "include_all_blocks": True},
        "reference_archive": BINANCE, "reference_archive_sha256": hashlib.sha256(archive).hexdigest(),
        "normalized_sha256": hashlib.sha256(result.read_bytes()).hexdigest(),
        "train_start_utc_unix": START, "test_start_utc_unix": SPLIT, "end_utc_unix": END,
    }
    (out / "history_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
