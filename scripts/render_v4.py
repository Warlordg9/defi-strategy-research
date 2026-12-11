"""Generate a self-contained offline viewer from the published ledger."""

import json
from datetime import datetime, timezone
from pathlib import Path

src = Path(__file__).resolve()
folder = src.parents[1] / "docs/v4"
rows = []
for line in (folder / "ledger.jsonl").read_text().splitlines():
    r = json.loads(line)
    x = {k: r[k] for k in ("group", "excess", "benchmark", "flags")}
    x["date"] = datetime.fromtimestamp(r["signal"], timezone.utc).date().isoformat()
    x["route"] = {k: v[0] for k, v in r["decisions"].items()}
    rows.append(x)
template = src.with_name("v4-dashboard.html").read_text()
(folder / "DeFi_Factory.html").write_text(
    template.replace(
        "/*REPLAY*/[]",
        json.dumps(rows, separators=(",", ":"), allow_nan=False).replace(
            "<", r"\u003c"
        ),
    )
)
