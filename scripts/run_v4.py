"""Five-day historical replay. No private endpoints or live orders."""

import argparse
import json
from collections import defaultdict
from math import ceil
from pathlib import Path

import numpy as np
import run_fml_router as f
from collect_v4 import MONTHS
from threadpoolctl import threadpool_limits
from v4_geometry import Manifold, Selector, descriptor
from v4_markets import Markets, lp, spot

H = f.HOUR
MODES = ("fixed", "ucb", "thompson")


def tape_at(root, m):
    path = root / "pools" / ("active-" + m)
    return f.Tape(path, f.read(path / "proof.json"))


def geometry(tape, row):
    i = row["i"]
    return descriptor(tape.bars[i - 97 : i], tape.regimes[row["start"]])


def calibrate(root, rates):
    training = {m: tape_at(root, m) for m in f.TRAIN}
    threshold, regime = f.calibration_data(training)
    rows = f.label_rows(training, rates, threshold, regime)
    raw = []
    y = []
    for tape in training.values():
        for j in range(21):
            t = tape.bars[118 + j * 24].timestamp
            raw.append(geometry(tape, tape.at(t)))
            y.append(spot([tape.spot[t + H], tape.spot[t + 120 * H]], 500, False))
    return threshold, regime, f.train_models(rows), Manifold().fit(raw, y)


def linear_config(threshold, regime, models):
    model = models["ridge_regime"][0][0]
    scaler, ridge = model.steps[0][1], model.steps[1][1]
    return dict(
        threshold=threshold,
        regime=vars(regime),
        center=scaler.mean_.tolist(),
        scale=scaler.scale_.tolist(),
        weights=ridge.coef_.tolist(),
        bias=float(ridge.intercept_),
    )


def proposals(raw, signals, q, geo, carry):
    r, _, vol, hmm, w, change, cusum = raw[:7]
    warning = int(hmm > 0.85) + int(w > 1) + int(change > 0.5) + int(cusum > 7)
    size = float(np.clip(22 / max(0.01, vol), 100, 700)) * (0.5 if warning >= 2 else 1)
    offers = {}

    def add(name, value, loss):
        if value is not None:
            offers[name] = (float(value), float(loss))

    signal = signals.get("ridge_regime", {}).get("base")
    if signal is not None and signal > 0:
        add("dynamic", size / 500 * signal - carry, 2 * vol * size)
        if signals["ridge_regime"]["stress"] > 0:
            add("lp", signals["ridge_regime"]["stress"], max(90, vol * 1700))
    if r > 0:
        add("trend", size * (r * 0.4 - 0.0025) - carry, 2 * vol * size)
    if geo > 0:
        add("geometry", geo - carry, 1000 * vol)
    if abs(q["z"]) > 1.5:
        add("pair", 400 * (0.006 * abs(q["z"]) - 0.004) - carry, 85)
    if q["funding"] is not None:
        add("basis", 750 * (q["funding"] - 0.004) - carry, 15)
    if q["apr"]:
        add(
            "lending",
            1000 * ((1 + max(q["apr"].values()) / 100) ** (119 / 8760) - 1) - 2 - carry,
            6,
        )
    if warning >= 3:
        offers = {k: v for k, v in offers.items() if k in ("basis", "lending")}
    return size, warning, offers


def gross_paths(tape, row, markets, q, size, case):
    t = row["start"]
    path = np.array([tape.spot[t + h * H] for h in range(1, 121)])
    stress = case == "stress"
    eth = spot(path, 500, stress)
    return {
        **markets.realized(t, q, stress),
        "eth": eth,
        "ridge": eth,
        "geometry": eth,
        "dynamic": spot(path, size, stress),
        "trend": spot(path, size, stress),
        "vol_target": spot(path, size, stress),
        "delay": spot(path[2:], 500, stress),
        "lp": lp(tape, row["i"], case),
        "hedged": lp(tape, row["i"], case, markets.futures["ETH"], 100),
        "reserve": 0.0,
    }


def simulate(root, months, save_model=None):
    rates = f.rate_series(root / "aux/dgs3mo.csv")
    threshold, regime, models, graph = calibrate(root, rates)
    if save_model:
        save_model.write_text(
            json.dumps(linear_config(threshold, regime, models), indent=2) + "\n"
        )
    agents = {m: Selector(m) for m in MODES}
    records = []
    shadow = defaultdict(list)
    risk_nav = peak = 10000.0
    locked = False
    for month in months:
        tape = tape_at(root, month)
        tape.prepare(threshold, regime)
        markets = Markets(root / "aux", month, tape)
        for j in range(5):
            t = f.anchor(month) + j * 120 * H
            if t + 120 * H > max(tape.spot):
                continue
            row = tape.at(t)
            raw = geometry(tape, row)
            geo, cluster, dim = graph.forecast(raw)
            signals = f.predict(models, row)
            q = markets.quotes(t)
            rate_date, rate = f.opening_yield(*rates, t)
            carry = f.carry(1000, rate, 120)
            size, warning, offers = proposals(raw, signals, q, geo, carry)
            score = signals.get("ridge_regime", {}).get("base")
            active = score is not None and score > 0
            ctx = np.array(
                [1.0, np.tanh(raw[0] * 10), raw[3], min(raw[2] * 10, 2), warning / 4]
            )
            decisions = {m: a.choose(t, ctx, offers) for m, a in agents.items()}
            flags = {
                "reserve": False,
                "ridge": active,
                "delay": active,
                "lp_signal": active,
                "eth": True,
                "btc": True,
                "dynamic": active,
                "vol_target": True,
                "trend": bool(raw[0] > 0),
                "geometry": geo > 0,
                "lp": True,
                "hedged": True,
                "pair": abs(q["z"]) > 1.5,
                "lending": bool(q["apr"]),
                "basis": True,
                "call_proxy": bool(q["iv"]),
            }
            # A separate, exploratory risk committee. Use only previously closed
            # shadow trades, never the current window or its future stress label.
            utilities = {"reserve": 0.0}
            if not locked and warning < 3:
                for name, (expected, loss) in offers.items():
                    past = shadow[name][-24:]
                    n = max(1, ceil(len(past) * 0.2))
                    tail = -float(np.mean(sorted(past)[:n])) if past else loss
                    if len(past) >= 5 and sum(past[-5:]) < -100:
                        continue
                    if max(loss, tail) > 155:
                        continue
                    utilities[name] = expected - 0.1 * max(tail, 0.5 * loss)
            decisions["risk"] = (max(utilities, key=utilities.get), utilities)
            outcomes = {}
            for case in f.FEES:
                gross = gross_paths(tape, row, markets, q, size, case)
                gross["lp_signal"] = gross["lp"]
                edge = {
                    k: float(gross[k] - carry) if enabled else 0.0
                    for k, enabled in flags.items()
                }
                for m, (name, _) in decisions.items():
                    edge[m] = edge[name]
                outcomes[case] = edge
            for name in offers:
                shadow[name].append(outcomes["base"][name])
            risk_nav += 10 * carry + outcomes["base"]["risk"]
            peak = max(peak, risk_nav)
            locked = locked or risk_nav < max(9500, peak * 0.97)
            for m, (name, _) in decisions.items():
                flags[m] = name != "reserve"
                if m == "risk":
                    continue
                agents[m].settle(
                    name,
                    ctx,
                    outcomes["base"][m],
                    offers.get(name, (0, 0))[0],
                    row["end"],
                )
            p = [tape.spot[t + h * H] for h in range(1, 121)]
            records.append(
                dict(
                    month=month,
                    signal=t,
                    entry=t + H,
                    end=row["end"],
                    group=(
                        ("extra25" if month < "2026" else "extra26")
                        if j == 4
                        else "prior"
                        if month < "2026"
                        else "known"
                    ),
                    rate_date=rate_date,
                    rate=rate,
                    benchmark=carry * 10,
                    score=score,
                    geo=geo,
                    cluster=cluster,
                    dimension=dim,
                    descriptor=raw.tolist(),
                    market=q,
                    apy_missing=gross.get("missing_apy_hours", 0),
                    size=size,
                    warning=warning,
                    offers=offers,
                    decisions=decisions,
                    flags=flags,
                    excess=outcomes,
                    entry_price=p[0],
                    exit_price=p[-1],
                    max_adverse_eth=min(p) / p[0] - 1,
                    max_favorable_eth=max(p) / p[0] - 1,
                )
            )
        print(month, len(records), flush=True)
    return records


def summarize(rows):
    out = {}
    bench = sum(r["benchmark"] for r in rows)
    for k in rows[0]["flags"]:
        x = np.array([r["excess"]["base"][k] for r in rows])
        stress = np.array([r["excess"]["stress"][k] for r in rows])
        n = sum(int(r["flags"][k]) for r in rows)
        interest = sum(r["benchmark"] * (0.9 if r["flags"][k] else 1.0) for r in rows)
        equity = np.r_[10000.0, 10000 + np.cumsum(x + [r["benchmark"] for r in rows])]
        peak = np.maximum.accumulate(equity)
        blocks = np.array(
            [
                [
                    sum(r["excess"]["base"][k] for r in rows if r["month"] == m),
                    sum(1 for r in rows if r["month"] == m),
                ]
                for m in sorted(set(r["month"] for r in rows))
            ]
        )
        sums = blocks[
            np.random.default_rng(33).integers(len(blocks), size=(10000, len(blocks)))
        ].sum(axis=1)
        ci = np.quantile(sums[:, 0] / sums[:, 1], [0.025, 0.975])
        out[k] = dict(
            entries=n,
            wins=int(sum(x > 0)),
            net=bench + x.sum(),
            excess=x.sum(),
            mean=x.mean(),
            cash_interest=interest,
            no_interest=bench + x.sum() - interest,
            stress=bench + stress.sum(),
            stress_edge=stress.sum(),
            worst=min(x),
            es20=np.mean(sorted(x)[: ceil(len(x) / 5)]),
            dd_close_pct=100 * max(1 - equity / peak),
            sharpe_window=x.mean() / x.std(ddof=1)
            if len(x) > 1 and x.std() > 1e-10
            else None,
            monthly_ci=ci.tolist(),
            without_best=x.sum() - max(0, max(x)),
        )
    return out


def report(rows):
    out = {}
    for group in ("known", "prior", "extra25", "extra26", "all"):
        seq = [r for r in rows if group == "all" or r["group"] == group]
        if not seq:
            continue
        scores = summarize(seq)
        ridge = scores["ridge"]
        s = [r for r in seq if r["flags"]["ridge"]]
        # Scenario PnLs are applied to the same entry set. A gap replaces one exit.
        jumps = {
            str(h): sum(spot([1, 1 + h], 500, True) - r["benchmark"] / 10 for r in s)
            for h in (-0.4, -0.2, 0, 0.2, 0.4)
        }
        for name, fn in [
            ("spot", lambda z: spot([1, 1 + z], 500, False)),
            ("call_proxy", lambda z: 500 * max(z, 0)),
        ]:
            jumps[name + "_gamma_20"] = (fn(0.2) + fn(-0.2) - 2 * fn(0)) / 0.04
        out[group] = dict(
            windows=len(seq),
            methods=scores,
            shocks_excess=jumps,
            passes=bool(
                ridge["mean"] > 2
                and ridge["stress_edge"] > 0
                and ridge["monthly_ci"][0] > 0
            ),
            worst_single_gap_net=ridge["stress"]
            - max(
                [0]
                + [500 * 0.30 * 0.9975 * r["exit_price"] / r["entry_price"] for r in s]
            ),
            usdc_depeg_2pct_net=ridge["net"] - 20 * bool(s),
        )
    return out


def dump(v):
    return json.dumps(
        v,
        ensure_ascii=False,
        allow_nan=False,
        default=lambda x: x.item(),
        separators=(",", ":"),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("runs"))
    parser.add_argument("--out", type=Path, default=Path("runs/v4"))
    parser.add_argument("--months", nargs="+", default=MONTHS[3:])
    args = parser.parse_args()
    if sorted(set(args.months)) != args.months or any(
        m not in MONTHS[3:] for m in args.months
    ):
        parser.error("use ordered unique test months")
    dst = args.out
    dst.mkdir(parents=True, exist_ok=True)
    rows = simulate(args.root, args.months, dst / "model.json")
    (dst / "ledger.jsonl").write_text("".join(dump(x) + "\n" for x in rows))
    summary = report(rows)
    (dst / "results.json").write_text(dump(summary) + "\n")
    for key, s in summary.items():
        print(key, s["windows"], s["methods"]["ridge"])
    paths = [
        p
        for p in (args.root / "aux").glob("*")
        if p.name.startswith(("BTC", "ETHperp", "iv-", "7da", "aa7", "dgs"))
    ]
    paths.extend(
        p
        for m in (*f.TRAIN, *args.months)
        for p in (args.root / "pools" / ("active-" + m)).glob("*")
        if p.is_file()
    )
    (dst / "manifest.json").write_text(
        dump({str(p.relative_to(args.root)): f.sha256(p) for p in sorted(paths)}) + "\n"
    )


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
