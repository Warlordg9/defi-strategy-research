"""Allocate symmetric protocol fees per Swap, including changes within an hour."""

from csv import DictReader
from dataclasses import replace

from run_active_validation import protocol_fraction


def apply_schedule(meta, proof, bars, groups, path):
    changes = iter(proof["changes"])
    event = next(changes, None)
    rate = proof["opening"]

    def fraction():
        return protocol_fraction(
            meta, dict(proof, opening=rate, closing=rate, changes=[])
        )

    factor = fraction()
    out = {}
    updated = []
    with path.open() as stream:
        tape = iter(DictReader(stream))
        for bar in bars:
            items = []
            for swap in groups.get(bar.timestamp, ()):
                row = next(tape)
                key = int(row["block"]), int(row["log_index"])
                if int(row["timestamp"]) != swap.timestamp:
                    raise ValueError("swap order")
                while event and (event["block"], event["index"]) < key:
                    rate = event["denominators"]
                    factor = fraction()
                    event = next(changes, None)
                items.append(replace(swap, fees=swap.fees * factor))
            if items:
                out[bar.timestamp] = items
            updated.append(replace(bar, fees=sum(s.fees for s in items)))
        if next(tape, None) is not None:
            raise ValueError("extra swaps")
    return updated, out
