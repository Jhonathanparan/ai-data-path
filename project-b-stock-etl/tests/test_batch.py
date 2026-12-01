from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from src.batch import DB_NAME, LOCK_NAME, inspect_run, run_batch
from src.reporting.summary import build_summary


def fixture_prices() -> pd.DataFrame:
    return pd.DataFrame({
        "date": ["2025-01-03"], "open": [101], "high": [106],
        "low": [100], "close": [105], "volume": [1200],
    })


class BatchCheckpointTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_failed_symbol_retries_and_completed_symbols_are_skipped(self):
        def first_attempt(symbol):
            if symbol == "B":
                raise OSError("provider URL with private query")
            return fixture_prices()

        first = run_batch(["A", "B", "C"], "morning", self.root, first_attempt)
        self.assertFalse(first.complete)
        self.assertEqual(first.completed_symbols, ["A", "C"])
        self.assertEqual(first.symbols[1].error_type, "OSError")
        self.assertEqual(inspect_run(self.root, "morning"), first)

        calls = []

        def retry(symbol):
            calls.append(symbol)
            return fixture_prices()

        recovered = run_batch(["A", "B", "C"], "morning", self.root, retry)
        self.assertTrue(recovered.complete)
        self.assertEqual(calls, ["B"])
        self.assertEqual([row.attempts for row in recovered.symbols], [1, 2, 1])
        self.assertIsNone(recovered.symbols[1].error_type)
        self.assertEqual(run_batch(["A", "B", "C"], "morning", self.root, retry), recovered)
        self.assertEqual(calls, ["B"])

    def test_interruption_after_write_replays_the_existing_ledger_row(self):
        with patch("src.batch.mark_finished", side_effect=SystemExit(75)):
            with self.assertRaises(SystemExit):
                run_batch(["A"], "interrupted", self.root, lambda _: fixture_prices())
        self.assertEqual(inspect_run(self.root, "interrupted").symbols[0].status, "running")
        resumed = run_batch(["A"], "interrupted", self.root, lambda _: fixture_prices())
        record = resumed.symbols[0]
        self.assertEqual((record.status, record.attempts, record.inserted, record.replayed),
                         ("completed", 2, 0, 1))
        with closing(sqlite3.connect(self.root / DB_NAME)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)

    def test_empty_fetch_is_incomplete_and_keeps_old_csv_out_of_summary(self):
        run_batch(["A", "B"], "yesterday", self.root, lambda _: fixture_prices())
        current = run_batch(["A", "B"], "today", self.root,
                            lambda key: fixture_prices() if key == "A" else pd.DataFrame())
        self.assertFalse(current.complete)
        summary = build_summary(
            current.completed_symbols, str(self.root / "processed"), str(self.root / DB_NAME),
            run_notes=("Unfinished price symbols: B",),
        )
        self.assertEqual([Path(path).name for path in summary.processed_csv_files], ["prices_A.csv"])
        self.assertIn("Unfinished price symbols: B", summary.notes)

    def test_existing_run_rejects_different_scope(self):
        run_batch(["A", "B"], "scope", self.root, lambda _: fixture_prices())
        with self.assertRaisesRegex(ValueError, "different ordered symbol list"):
            run_batch(["B", "A"], "scope", self.root, lambda _: self.fail("unexpected provider call"))

    def test_inspection_of_unknown_run_is_read_only(self):
        with self.assertRaisesRegex(ValueError, "no price checkpoints"):
            inspect_run(self.root, "unknown")
        self.assertFalse((self.root / DB_NAME).exists())

    def test_quality_failure_keeps_previous_ledger_and_export(self):
        run_batch(["A"], "good", self.root, lambda _: fixture_prices())
        export = self.root / "processed/prices_A.csv"
        previous = export.read_bytes()
        valid = fixture_prices().assign(date="2025-01-04")
        invalid = fixture_prices().assign(date="2025-01-05", close=107)
        outcome = run_batch(["A"], "bad", self.root,
                            lambda _: pd.concat([valid, invalid], ignore_index=True))
        record = inspect_run(self.root, "bad").symbols[0]
        self.assertFalse(outcome.complete)
        self.assertEqual((record.status, record.error_code), ("failed", "inconsistent_ohlc"))
        self.assertEqual(export.read_bytes(), previous)
        with closing(sqlite3.connect(self.root / DB_NAME)) as connection:
            self.assertEqual(connection.execute("SELECT date, close FROM prices").fetchall(),
                             [("2025-01-03", 105)])

    def test_legacy_checkpoints_can_be_inspected_and_resumed(self):
        old = run_batch(["A"], "old", self.root, lambda _: pd.DataFrame())
        self.assertFalse(old.complete)
        with closing(sqlite3.connect(self.root / DB_NAME)) as connection:
            connection.execute("ALTER TABLE etl_symbols DROP COLUMN error_code")
        restored = inspect_run(self.root, "old").symbols[0]
        self.assertIsNone(restored.error_code)
        self.assertEqual(restored.attempts, 1)
        resumed = run_batch(["A"], "old", self.root, lambda _: fixture_prices())
        self.assertTrue(resumed.complete)
        self.assertEqual(resumed.symbols[0].attempts, 2)

    def test_concurrent_writer_is_blocked_before_provider_call(self):
        with closing(sqlite3.connect(self.root / LOCK_NAME)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(RuntimeError, "another price batch"):
                run_batch(["A"], "locked", self.root, lambda _: self.fail("unexpected provider call"))
        self.assertFalse((self.root / DB_NAME).exists())


if __name__ == "__main__":
    unittest.main()
