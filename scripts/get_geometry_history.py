"""Build hourly Uniswap V3 history from finalized Ethereum logs and Binance closes."""

import argparse
import csv
import hashlib
import io
import json
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from geometry_market import Bar, POOL_FEE

POOL = "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8"  # USDC (token0) / WETH (token1)
SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
PORTAL = "https://portal.sqd.dev/datasets/ethereum-mainnet/finalized-stream"
RPC = (
    "https://ethereum-rpc.publicnode.com",
    "https://mainnet.gateway.tenderly.co",
    "https://eth.drpc.org",
)
BINANCE = "https://data.binance.vision/data/spot/monthly/klines/ETHUSDC/1h/ETHUSDC-1h-2025-01.zip"
START = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
SPLIT = int(datetime(2025, 1, 16, tzinfo=timezone.utc).timestamp())
END = int(datetime(2025, 2, 1, tzinfo=timezone.utc).timestamp())


def download(url, body=None, attempts=3):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(url, data=data, headers={
        "Content-Type": "application/json", "User-Agent": "defi-geometry-research/0.1",
    })
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=40) as response:
                return response.read()
        except (URLError, TimeoutError) as error:
            if attempt == attempts - 1:
                raise
            retry_after = error.headers.get("Retry-After", "") if isinstance(error, HTTPError) else ""
            rate_limited = isinstance(error, HTTPError) and error.code in (429, 529)
            delay = 5 if rate_limited else 1
            sleep(min(30, int(retry_after)) if retry_after.isdecimal() else delay * (attempt + 1))


def closest_block(timestamp):
    payload = json.loads(download(f"https://coins.llama.fi/block/ethereum/{timestamp}"))
    return int(payload["height"])


def read_blocks(bounds, pool=POOL, topics=(SWAP,)):
    first, last = bounds
    blocks = []
    while first <= last:
        response = download(PORTAL, {
            "type": "evm", "fromBlock": first, "toBlock": last,
            "fields": {"block": {"number": True, "timestamp": True}, "log": {
                "logIndex": True, "data": True, "address": True, "topics": True,
            }},
            "logs": [{"address": [pool], "topic0": list(topics)}],
        })
        page = [json.loads(line) for line in response.splitlines() if line.strip()]
        numbers = [int(block["header"]["number"]) for block in page]
        # SQD includes the endpoints of every covered range, even without logs.
        if not numbers or numbers[0] != first or numbers[-1] > last or numbers != sorted(set(numbers)):
            raise ValueError(f"Bad SQD range response {first}–{last}")
        blocks.extend(page)
        first = numbers[-1] + 1
    return blocks


def rpc(method, args):
    def request(index, params):
        return {"jsonrpc": "2.0", "id": index, "method": method, "params": params}

    queries = [request(index, params) for index, params in enumerate(args)]
    body = queries[0] if len(queries) == 1 else queries
    issues = []
    for url in RPC:
        try:
            replies = json.loads(download(url, body, attempts=2))
            if isinstance(replies, dict):
                replies = [replies]
            mapped = {row["id"]: row["result"] for row in replies if "result" in row}
            if set(mapped) != set(range(len(queries))) or any(x is None for x in mapped.values()):
                message = next((str(row["error"]) for row in replies if "error" in row), "")
                raise ValueError(f"Missing RPC results for {method}. {message}")
            return [mapped[index] for index in range(len(queries))]
        except (URLError, TimeoutError, ValueError, TypeError, KeyError) as error:
            issues.append(f"{url}: {error}")
    raise ValueError(f"{method} failed on all RPC providers: {' | '.join(issues)}")


def read_rpc_blocks(bounds, pool=POOL, topics=(SWAP,)):
    first, last = bounds
    try:
        logs, = rpc("eth_getLogs", [[{
            "fromBlock": hex(first), "toBlock": hex(last), "address": pool, "topics": [list(topics)],
        }]])
    except ValueError:
        if last - first < 64:
            raise
        middle = (first + last) // 2
        return (read_rpc_blocks((first, middle), pool, topics)
                + read_rpc_blocks((middle + 1, last), pool, topics))

    by_block = {}
    seen = set()
    for row in logs:
        number = int(row["blockNumber"], 16)
        index = int(row["logIndex"], 16)
        if not first <= number <= last or (number, index) in seen or row.get("removed"):
            raise ValueError("RPC returned a duplicate, removed or out-of-range log")
        seen.add((number, index))
        by_block.setdefault(number, []).append({**row, "logIndex": index})
    numbers = sorted(by_block)
    timestamp_by_block = {}
    check_headers = []
    for number in numbers:
        timestamps = {int(event["blockTimestamp"], 16) for event in by_block[number]
                      if event.get("blockTimestamp")}
        if len(timestamps) == 1 and all(event.get("blockTimestamp") for event in by_block[number]):
            timestamp_by_block[number] = timestamps.pop()
        else:
            check_headers.append(number)
    if numbers:
        check_headers = sorted(set(check_headers + [numbers[0], numbers[-1]]))

    for offset in range(0, len(check_headers), 25):
        batch = check_headers[offset:offset + 25]
        headers = rpc("eth_getBlockByNumber", [[hex(n), False] for n in batch])
        for number, header in zip(batch, headers, strict=True):
            events = by_block[number]
            if int(header["number"], 16) != number or any(e["blockHash"] != header["hash"] for e in events):
                raise ValueError("Historical block hash disagrees with Swap log")
            timestamp = int(header["timestamp"], 16)
            if number in timestamp_by_block and timestamp_by_block[number] != timestamp:
                raise ValueError("RPC block timestamp disagrees with Swap log")
            timestamp_by_block[number] = timestamp
    return [{"header": {"timestamp": timestamp_by_block[number], "number": number}, "logs": by_block[number]}
            for number in numbers]


def choose_source(begin, end):
    try:
        first_blocks = read_blocks((begin, min(begin + 1_999, end)))
    except (URLError, TimeoutError, ValueError) as error:
        print(f"SQD probe failed ({error}). Using archive JSON-RPC.", flush=True)
        return "rpc", begin, [], read_rpc_blocks
    return "sqd", min(begin + 2_000, end + 1), first_blocks, read_blocks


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


def binance_closes(archive, month="2025-01", start=START, end=END):
    closes = {}
    with ZipFile(io.BytesIO(archive)) as zip_file:
        rows = csv.reader(zip_file.read(f"ETHUSDC-1h-{month}.csv").decode().splitlines())
        for row in rows:
            if row[0] == "open_time":
                continue
            timestamp = int(row[0])
            seconds = timestamp // (10**6 if timestamp >= 10**15 else 10**3)
            closes[seconds + 3600] = float(row[4])
    if set(closes) != set(range(start + 3600, end + 1, 3600)):
        raise ValueError(f"Incomplete Binance {month} spot archive")
    return closes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", default="2025-01", help="calendar month, YYYY-MM")
    parser.add_argument("--out", type=Path, default=Path("runs/geometry"))
    parser.add_argument("--source", choices=("auto", "rpc"), default="auto",
                        help="Use archive JSON-RPC directly when SQD is overloaded")
    parser.add_argument("--events", action="store_true", help="Also publish normalized per-swap observations")
    args = parser.parse_args()
    date = datetime.strptime(args.month, "%Y-%m").replace(tzinfo=timezone.utc)
    month = date.strftime("%Y-%m")
    start = int(date.timestamp())
    end = start + 86400 * monthrange(date.year, date.month)[1]
    archive_url = BINANCE.replace("2025-01", month)
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    archive = download(archive_url)
    if args.events and hashlib.sha256(archive).hexdigest() != download(archive_url + ".CHECKSUM").decode().split()[0]:
        raise ValueError("Binance spot archive checksum mismatch")
    closes = binance_closes(archive, month, start, end)
    begin_block = closest_block(start - 12 * 3600) - 30
    end_block = closest_block(end) + 30
    print(f"Reading finalized pool logs over blocks {begin_block}–{end_block}", flush=True)
    if args.source == "rpc":
        source, next_block, first_batch, read_batch = "rpc", begin_block, [], read_rpc_blocks
    else:
        source, next_block, first_batch, read_batch = choose_source(begin_block, end_block)
    chunk = 4_000
    batches = [(n, min(n + chunk - 1, end_block)) for n in range(next_block, end_block + 1, chunk)]
    intervals = {}
    events = []

    def accumulate(blocks):
        count = 0
        for block in blocks:
            timestamp = int(block["header"]["timestamp"])
            if timestamp >= end:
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
                if timestamp >= start:
                    count += 1
                    if args.events:
                        events.append((timestamp, int(block["header"]["number"]), int(log_event["logIndex"]),
                                       price, liquidity, volume, fee))
        return count

    def read_with_fallback(bounds):
        try:
            return read_batch(bounds), source
        except (URLError, TimeoutError, ValueError) as error:
            if source == "rpc":
                raise
            print(f"SQD batch {bounds} failed ({error}). Using archive JSON-RPC.", flush=True)
            return read_rpc_blocks(bounds), "rpc"

    sources = {source}
    swap_count = accumulate(first_batch)
    with ThreadPoolExecutor(max_workers=2) as executor:
        for number, (blocks, used_source) in enumerate(executor.map(read_with_fallback, batches), 1):
            sources.add(used_source)
            swap_count += accumulate(blocks)
            if number % 12 == 0:
                print(f"Read {number}/{len(batches)} windows, {swap_count} {month} swaps", flush=True)

    prior = [timestamp for timestamp in intervals if timestamp <= start]
    if not prior:
        raise ValueError("No previous pool price available for the first bar")
    price, liquidity = intervals[max(prior)][:2]
    bars = []
    for bar_end, reference in sorted(closes.items()):
        if bar_end in intervals:
            price, liquidity, flow, volume, fees = intervals[bar_end]
        else:
            flow = volume = fees = 0.0
        bars.append(asdict(Bar(bar_end, reference, price, flow, volume, fees, liquidity)))

    result = out / "history.csv"
    with result.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(bars[0]))
        writer.writeheader()
        writer.writerows(bars)
    manifest = {
        "pool": POOL, "swap_logs": swap_count, "hours_with_swaps": sum(b["volume"] > 0 for b in bars),
        "first_block_queried": begin_block, "last_block_queried": end_block,
        "raw_query": {"sqd": PORTAL, "rpc": RPC, "topic0": SWAP, "sources": sorted(sources)},
        "reference_archive": archive_url, "reference_archive_sha256": hashlib.sha256(archive).hexdigest(),
        "normalized_sha256": hashlib.sha256(result.read_bytes()).hexdigest(),
        "train_start_utc_unix": start, "test_start_utc_unix": start + 15 * 86400,
        "end_utc_unix": end,
    }
    if args.events:
        event_file = out / "swap_events.csv"
        with event_file.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("timestamp", "block", "log_index", "pool", "liquidity", "volume", "fees"))
            writer.writerows(events)
        manifest["event_sha256"] = hashlib.sha256(event_file.read_bytes()).hexdigest()
    (out / "history_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
