"""Reconcile released paper research and exercise the forward state machine."""

import argparse
import json
import math
import tempfile
from pathlib import Path

import numpy as np
from collect_stress_inputs import anchor
from geometry_market import Bar
from paper_v4 import HOUR, MODEL, frozen_score, update
from run_v4 import report, tape_at
from v4_fees import apply_schedule
from v4_geometry import Selector, bocpd
from v4_markets import call, spot


def check_state():
    t = anchor("2026-01")
    marks = {t: 100, t + HOUR: 100, t + 120 * HOUR: 110}
    state = update({}, t, marks, lambda *_: 1, lambda: t + 30)
    assert "entry" not in state["log"][0]
    update(state, t, marks, lambda *_: -1, lambda: t + 10)
    assert len(state["log"]) == 1
    update(state, t + HOUR, marks)
    update(state, t + 120 * HOUR, marks, lambda *_: -1, lambda: t + 120 * HOUR + 30)
    assert math.isclose(state["log"][0]["pnl"], 50 - 0.00125 * 1050)
    assert state["log"][1]["action"] == "reserve"
    update(state, t + 1100 * HOUR, {t + 1100 * HOUR: 125})
    for fn in (
        lambda: update({}, t, {}, lambda *_: 0),
        lambda: update({}, t, marks, lambda *_: 1, lambda: t + HOUR),
    ):
        try:
            fn()
        except ValueError:
            pass
        else:
            raise AssertionError("stale or delayed decision")
    assert spot([100, 100], 500, True) == -2.5
    assert call(100, 50, 70, True) == call(100, 80, 70, True)
    assert 0 <= bocpd(np.arange(16)) <= 1
    for mode in ("ucb", "fixed", "thompson"):
        a = Selector(mode)
        ctx = np.ones(3)
        assert a.choose(1, ctx, {"bad": (900.0, 200.0)})[0] == "reserve"
        a.settle("reserve", ctx, 0, 0, 4)
        try:
            a.choose(3, ctx, {})
        except ValueError:
            pass
        else:
            raise AssertionError("overlap")


def check_fees():
    meta = {"pool": "test", "first_block_queried": 1, "last_block_queried": 4}
    proof = dict(
        pool="test",
        first_block=1,
        last_block=4,
        opening=[0, 0],
        closing=[6, 6],
        changes=[dict(block=2, index=3, denominators=[6, 6])],
    )
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "swaps.csv"
        path.write_text("timestamp,block,log_index\n1,2,2\n1,2,4\n")
        b = Bar(1, 1, 1, 0, 1, 6, 1)
        bars, groups = apply_schedule(meta, proof, [b], {1: [b, b]}, path)
        assert [x.fees for x in groups[1]] == [6, 5] and bars[0].fees == 11


def verify(folder, root):
    rows = [
        json.loads(line) for line in (folder / "ledger.jsonl").read_text().splitlines()
    ]
    saved = json.loads((folder / "results.json").read_text())
    model = json.loads(MODEL.read_text())
    assert len(rows) == 89 and all(
        a["end"] <= b["signal"] for a, b in zip(rows, rows[1:])
    )
    for r in rows:
        t = r["signal"]
        assert r["entry"] == t + HOUR and r["end"] == t + 120 * HOUR
        for case in ("base", "stress"):
            edge = r["excess"][case]
            assert edge["reserve"] == 0
            active = (r["score"] or 0) > 0
            expected = (
                spot([r["entry_price"], r["exit_price"]], 500, case == "stress")
                - r["benchmark"] / 10
                if active
                else 0
            )
            assert math.isclose(edge["ridge"], expected, abs_tol=1e-8)
            for k, (choice, scores) in r["decisions"].items():
                assert choice == max(scores, key=scores.get)
                assert edge[k] == edge[choice]
    for name, g in report(rows).items():
        for key, d in g["methods"].items():
            for field, value in d.items():
                target = saved[name]["methods"][key][field]
                if value is not None:
                    assert np.allclose(target, value, rtol=0, atol=1e-7)
                else:
                    assert target is None
    assert math.isclose(
        saved["known"]["methods"]["ridge"]["excess"], 108.38500656216911
    )
    if root:
        for m in sorted(set(r["month"] for r in rows)):
            tape = tape_at(root, m)
            for r in rows:
                if r["month"] != m:
                    continue
                t = r["signal"]
                marks = {k: v for k, v in tape.spot.items() if k <= t}
                events = {k: v for k, v in tape.tapes["base"][1].items() if k <= t}
                score = frozen_score(model, t, marks, events)
                assert (score is None and r["score"] is None) or math.isclose(
                    score, r["score"], abs_tol=1e-8
                )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path)
    p.add_argument("--folder", type=Path, default=Path("docs/v4"))
    args = p.parse_args()
    check_state()
    check_fees()
    verify(args.folder, args.root)
    print(
        "OK: clock, fees, risk, paper settlement, 89 paired windows and monthly bootstrap"
    )
