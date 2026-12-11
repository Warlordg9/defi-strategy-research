"""Regression for a recovered intrahour shock and a stale exit observation."""

from dataclasses import replace
from math import isclose

from backtest_geometry import observe_pool
from factory_agents import make_sleeve, quoted_execution
from geometry_market import Bar
from run_active_validation import HOUR, replay


def main():
    epoch = 1_755_648_000
    open_at = 120
    bars = [Bar(epoch + i * HOUR, 2500, 2500, 0, 1000, 0, 10**17) for i in range(145)]
    events = {bar.timestamp: [replace(bar, timestamp=bar.timestamp - 3)] for bar in bars}
    crash = bars[open_at + 1]
    events[crash.timestamp] = [replace(crash, timestamp=crash.timestamp - 30, pool=1100, reference=1100),
                               replace(crash, timestamp=crash.timestamp - 3)]
    stale = bars[open_at + 2]
    events.pop(stale.timestamp)
    bars[open_at + 2] = replace(stale, volume=0)
    summary, journal = replay(bars, events, open_at, len(bars), "passive", "primary")
    assert journal[0]["fill"] == "open"
    assert journal[1]["risk_lock"] and journal[1]["fill"] is None
    assert journal[2]["attempt"] == "close" and journal[2]["fill"] is None
    assert journal[3]["fill"] == "close" and summary["executed"]["close"] == 1
    assert not any(row["fill"] == "open" for row in journal[1:])
    hourly, _ = replay(bars, events, open_at, len(bars), "passive", "hourly_accrual")
    assert not hourly["risk_locked"]
    quote = replace(bars[0], fees=0, volume=0)
    results = []
    for fee in (100.0, 100.0 * 5 / 6):
        entity = make_sleeve(1000)
        observe_pool(entity, quote)
        assert quoted_execution(entity, quote, "open", .045)[0]
        results.append(observe_pool(entity, replace(quote, volume=100_000, fees=fee)))
    assert results[0] > 0 and isclose(results[1] / results[0], 5 / 6)
    print("Recovered intrahour drawdown latches risk; a stale exit retries on a fresh bar")


if __name__ == "__main__":
    main()
