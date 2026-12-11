# DeFi Strategy Factory · Strategy Review

**How much did trading add once the idle capital and execution costs were accounted for?** This offline tool lets a research team challenge a strategy before committing capital. The sample compares 20 alternatives on identical five-day windows. You can also evaluate your own fixed-capital CSV locally.

[Download the offline ZIP](https://github.com/Warlordg9/defi-strategy-research/raw/refs/heads/main/docs/Strategy_Review.zip) · [One-page report](review-report.pdf) · [Sample CSV](../examples/review/ridge.csv) · [Reference JSON](../examples/review/expected.json)

Extract the ZIP and open Strategy_Review.html in a browser. The app and detailed research notes are in Russian. **Разобрать решение** opens a decision, **Стресс** applies the adverse assumptions, **Загрузить CSV** imports a statement and **Отчёт** lets you print the overview to PDF.

## Reproduce the sample

Run from the repository root with Python 3.10 or 3.12. The review module only uses the standard library.

```bash
python3 -m review verify
python3 -m review explain 2025-06-20
python3 -m review explain 2026-02-05
python3 -m review audit examples/review/ridge.csv | diff -u examples/review/expected.json -
python3 -m unittest discover -s tests -v
```

The first command recomputes 89 Ridge decisions using stored pre-decision features and frozen coefficients. It checks the winning route and outcome of each of four allocation rules against logged candidate scores. It also checks the snapshot hashes. [Full market replay](v4.md) requires external archives and a separate scientific environment.

## What changed the decision

A 10,000 USDC model portfolio earned 735.75 USDC in the historical Ridge example. Net trading contributed 259.72 and modelled interest 476.03. The full-capital DGS3MO proxy earned 484.27. The excess, computed before rounding, fell from 251.47 to 232.38 when spot costs doubled. The multi-agent risk selector earned 175.32 above the benchmark, but excluding its best month turned that into a 27.16 shortfall.

The study covers 445 included days between June 2025 and November 2026 with no compounding. The sample includes 44 hypothesis-selection windows, and Ridge entered just 15 times. These simulated results cannot establish future profitability. The separate paper monitor never submits orders.

## Pilot scope

Bring one anonymised CSV with a constant capital base and ordered, non-overlapping UTC intervals. Each row reports gross trading P&L, nonnegative costs, interest and benchmark income in USDC. The application validates the layout and recomputes the accounting. It cannot authenticate fills or infer missing trades. The browser processes your file locally. For integration, run `python3 -m review serve` and POST the CSV as text/csv to http://127.0.0.1:8090/v1/review from a local client.

The proposed first pilot tests whether an analyst can reproduce a second report without developer assistance in less than half their current preparation time. The customer retains the data and independently checks three intervals against their records. This is a proposed acceptance test. No customer adoption or savings are claimed.
