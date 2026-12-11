"""Public market data only. Track forward ETH paper signals without retroactive entries."""

import argparse
import json
import math
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

import get_geometry_history as gh
from fml_signals import RegimeFilter, dollar_bars, features, samples_at
from geometry_market import Bar
from run_active_validation import HOUR
from v4_markets import spot

MODEL = Path(__file__).resolve().parents[1] / "docs/v4-model.json"


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def quote_map(hour):
    for host in ["data-api.binance.vision", "api.binance.com"]:
        try:
            url = f"https://{host}/api/v3/klines?symbol=ETHUSDC&interval=1h&limit=1000"
            candles = json.loads(gh.download(url, attempts=1))
            quotes = {
                int(r[0]) // 1000 + HOUR: float(r[4])
                for r in candles
                if int(r[6]) < hour * 1000
            }
            if hour in quotes and all(
                math.isfinite(p) and p > 0 for p in quotes.values()
            ):
                return quotes
        except (URLError, TimeoutError, KeyError, ValueError, TypeError):
            continue
    raise ValueError("ETHUSDC closed quote missing")


def frozen_score(model, signal, prices, events):
    bars = dollar_bars(events, model["threshold"])
    x = features(samples_at(bars, signal), signal, prices[signal])
    if x is None:
        return None
    h = RegimeFilter(**model["regime"])
    p = 0.5
    start = int(
        datetime.fromtimestamp(signal, timezone.utc).replace(day=1, hour=0).timestamp()
    )
    for t in range(start + 2 * HOUR, signal + 1, HOUR):
        p = h.update(p, math.log(prices[t] / prices[t - HOUR]))
    result = model["bias"] + sum(
        w * (v - c) / s
        for v, w, c, s in zip(
            (*x, p), model["weights"], model["center"], model["scale"], strict=True
        )
    )
    if not math.isfinite(result):
        raise ValueError("bad score")
    return result


def fetch_score(t, prices):
    # Rebuild the month from its origin. Protocol changes within the live month
    # require review. In that case do not issue a forward decision.
    from collect_v4_pool import audit

    gh.RPC = (gh.RPC[1], gh.RPC[0], gh.RPC[2])
    start = int(
        datetime.fromtimestamp(t, timezone.utc).replace(day=1, hour=0).timestamp()
    )
    first = gh.closest_block(start) - 10
    last = gh.closest_block(t) + 5
    (header,) = gh.rpc("eth_getBlockByNumber", [["finalized", False]])
    if int(header["number"], 16) < last:
        raise ValueError("wait for finality")
    proof = audit(first, last)
    a, b = proof["opening"]
    if proof["changes"] or a != b or a not in (0, *range(4, 11)):
        raise ValueError("fee audit")
    events = defaultdict(list)
    with ThreadPoolExecutor(3) as ex:
        for batch in ex.map(
            lambda i: gh.read_rpc_blocks((i, min(i + 7999, last))),
            range(first, last + 1, 8000),
        ):
            for block in batch:
                ts = block["header"]["timestamp"]
                if start <= ts < t:
                    for log in sorted(block["logs"], key=lambda x: x["logIndex"]):
                        price, liq, flow, volume, fee = gh.decode_swap(log)
                        events[(ts // HOUR + 1) * HOUR].append(
                            Bar(
                                ts,
                                price,
                                price,
                                flow,
                                volume,
                                fee * (1 - 1 / a if a else 1),
                                liq,
                            )
                        )
    if not events or t - max(events) > 6 * HOUR:
        raise ValueError("stale pool")
    return frozen_score(json.loads(MODEL.read_text()), t, prices, events)


def update(state, now, prices, score_fn=fetch_score, clock=time.time):
    hour = now // HOUR * HOUR
    if state.get("asof", 0) > hour or hour not in prices:
        raise ValueError("stale update")
    state.update(asof=hour, close=prices[hour], utc=stamp(hour))
    rows = state.setdefault("log", [])
    for r in rows:
        t = r["signal"]
        if r["action"] != "paper_eth" or "exit" in r:
            continue
        if t + HOUR <= hour:
            if "entry" not in r:
                r["entry"] = prices[t + HOUR]
            if t + 120 * HOUR <= hour:
                r["exit"] = prices[t + 120 * HOUR]
                r["pnl"] = spot([r["entry"], r["exit"]], 500, False)
            else:
                r["mark_pnl"] = spot([r["entry"], prices[hour]], 500, False)
            if "exit" in r:
                r.pop("mark_pnl", None)
    dt = datetime.fromtimestamp(hour, timezone.utc)
    if (
        dt.day in (5, 10, 15, 20)
        and dt.hour == 23
        and not any(r["signal"] == hour for r in rows)
    ):
        score = score_fn(hour, prices)
        observed = int(clock())
        if observed >= hour + HOUR:
            raise ValueError("entry cutoff passed")
        rows.append(
            dict(
                signal=hour,
                created=observed,
                score=score,
                action="paper_eth" if score is not None and score > 0 else "reserve",
            )
        )
    return state


def summary(state):
    rows = state["log"]
    total = sum(r.get("pnl", 0) for r in rows)
    msg = [
        "## DeFi Strategy Factory • paper ETH",
        f"Closed candle {state['utc']} · ETH/USDC {state['close']:.2f}",
        f"Closed trading PnL {total:+.2f} USDC · excludes reserve interest. No orders.",
        "Signal UTC | Decision | Entry | Exit | Net or mark",
        "---|---|---:|---:|---:",
    ]
    for r in rows[-20:]:
        msg.append(
            f"{stamp(r['signal'])} | {r['action']} | {r.get('entry', '–')} | {r.get('exit', '–')} | {r.get('pnl', r.get('mark_pnl', 0)):+.2f}"
        )
    return "\n\n".join(msg[:3]) + "\n\n" + "\n".join(msg[3:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("runs/paper/state.json"))
    path = parser.parse_args().state
    path.parent.mkdir(parents=True, exist_ok=True)
    state = json.loads(path.read_text()) if path.exists() else {}
    now = int(time.time())
    update(state, now, quote_map(now // HOUR * HOUR))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, allow_nan=False, indent=2) + "\n")
    tmp.replace(path)
    print(summary(state))


if __name__ == "__main__":
    main()
