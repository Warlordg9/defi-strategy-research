"""A small artifact fixture exercises integrity checks without market data or credentials."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from run_course_factory import source_digest
from run_strategy_factory import chain_rows
from verify_submission import FOLD_METRICS, published_folds, verify


class ArchiveChecks(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        source = {}
        for file, key in (("history.csv", "lp_sha256"), ("basis.csv", "basis_sha256"),
                          ("execution.csv", "execution_sha256"), ("lending.json", "lending_sha256")):
            path = self.root / file
            path.write_text(file)
            source[key] = source_digest(path)
        provenance = {k: source[k] for k in ("basis_sha256", "execution_sha256")}
        source["execution"] = provenance
        self.save("execution_manifest.json", provenance)
        self.save("basis_manifest.json", {"input_sha256": source["lp_sha256"],
                                         "basis_sha256": source["basis_sha256"]})
        rows = list(chain_rows([{"nav_usdc": 100}, {"nav_usdc": 99}]))
        self.ledger = self.root / "decisions.jsonl"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        summary = {"input": source, "ledger_head_sha256": rows[-1]["event_sha256"]}
        self.save("summary.json", summary)
        self.folds = [{"start": 0, "end": 3600, "width": .1,
                       "results": {"factory": {**dict.fromkeys(FOLD_METRICS, 0), "resets": 0}}}]
        self.save("folds.json", self.folds)
        (self.root / "commit.txt").write_text("test-commit\n")
        self.reference = {"replay_commit": "test-commit", "periods": {
            "october": {"summary": summary, "folds": published_folds(self.folds)}}}

    def save(self, name, obj):
        (self.root / name).write_text(json.dumps(obj))

    def check(self):
        return verify(self.root, "october", self.reference)

    def test_valid(self):
        self.assertEqual(self.check(), 1)

    def test_changed_input(self):
        (self.root / "basis.csv").write_text("different")
        with self.assertRaisesRegex(ValueError, "basis.csv"):
            self.check()

    def test_changed_fold(self):
        self.folds[0]["results"]["factory"]["signal_fills"] = 1
        self.save("folds.json", self.folds)
        with self.assertRaisesRegex(ValueError, "folds.json"):
            self.check()

    def test_truncated_ledger(self):
        self.ledger.write_text(self.ledger.read_text().splitlines()[0] + "\n")
        with self.assertRaisesRegex(ValueError, "Ledger head"):
            self.check()


if __name__ == "__main__":
    unittest.main()
