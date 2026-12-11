"""Bundle a single offline application from verified public replay records."""

import json

from .api import PAGE
from .core import DEMO, ROOT, replay, verify


def bundle():
    ref = verify()
    csv_data, history = replay()
    rows = []
    for r in history:
        x = {
            k: r[k]
            for k in (
                "signal",
                "end",
                "group",
                "benchmark",
                "score",
                "entry_price",
                "exit_price",
                "flags",
                "excess",
                "proof",
                "rate",
                "rate_date",
                "warning",
            )
        }
        x["route"] = {k: d[0] for k, d in r["decisions"].items()}
        rows.append(x)
    data = dict(
        ref=ref,
        rows=rows,
        csv=csv_data.decode(),
        hash=json.loads((DEMO / "checksums.json").read_text())["docs/v4/ledger.jsonl"],
    )
    web = ROOT / "review/web"
    template = (web / "index.html").read_text(encoding="utf-8")
    page = template.replace(
        "/*CSS*/", (web / "review.css").read_text(encoding="utf-8")
    ).replace("/*JS*/", (web / "review.js").read_text(encoding="utf-8"))
    return page.replace(
        "/*DATA*/null",
        json.dumps(data, allow_nan=False, separators=(",", ":")).replace(
            "<", r"\u003c"
        ),
    )


def build():
    PAGE.write_bytes(bundle().encode())
    print(PAGE)
