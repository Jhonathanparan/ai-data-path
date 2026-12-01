from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

import pandas as pd

from src.fx import FxRate, get_latest_fx_rate, upsert_fx_rate
from src.load import PRICE_COLUMNS, persist_prices, save_dataframe_sqlite
from src.quality import DataQualityError


def price(date: str = "2025-01-03", close: float = 105, volume: int = 1200) -> tuple:
    return date, 101, 106, 100, close, volume


def batch(*rows: tuple) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=PRICE_COLUMNS)


class PriceLoadTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "market_data.db"

    def query(self, sql: str) -> list:
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute(sql).fetchall()

    def test_changed_replay_keeps_csv_and_ledger_on_same_authoritative_value(self):
        first = persist_prices(batch(price()), "DEMO", str(self.root))
        replay = persist_prices(batch(price()), "DEMO", str(self.root))
        self.assertEqual((first.inserted, replay.replayed), (1, 1))
        for _ in range(2):
            correction = persist_prices(batch(price(close=104)), "DEMO", str(self.root))
            self.assertEqual(correction.conflicts, 1)
        self.assertEqual(self.query("SELECT close FROM prices"), [(105,)])
        audit = self.query("SELECT stored_values, incoming_values FROM price_discrepancies")
        self.assertEqual(len(audit), 1)
        self.assertEqual([json.loads(payload)[3] for payload in audit[0]], [105, 104])
        self.assertEqual(pd.read_csv(self.root / "processed/prices_DEMO.csv")["close"].tolist(), [105])

    def test_duplicate_dates_in_one_batch_export_only_the_first_value(self):
        result = persist_prices(batch(price(), price(close=104), price()), "DEMO", str(self.root))
        self.assertEqual((result.inserted, result.replayed, result.conflicts), (1, 1, 1))
        self.assertEqual(result.prices["close"].tolist(), [105])
        self.assertEqual(self.query("SELECT COUNT(*) FROM price_discrepancies"), [(1,)])

    def test_failure_rolls_back_new_price_and_discrepancy_together(self):
        save_dataframe_sqlite(batch(price()), "DEMO", str(self.db))
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER test_failure BEFORE INSERT ON prices
                WHEN NEW.date = '2025-01-05'
                BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture failure"):
            save_dataframe_sqlite(batch(price(close=104), price("2025-01-04"), price("2025-01-05")),
                                  "DEMO", str(self.db))
        self.assertEqual(self.query("SELECT date, close FROM prices"), [("2025-01-03", 105)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM price_discrepancies"), [(0,)])

    def test_legacy_duplicates_keep_earliest_price_and_preserve_other_indexes(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("""
                CREATE TABLE prices (
                    symbol TEXT NOT NULL, date TEXT NOT NULL,
                    open REAL, high REAL, low REAL, close REAL, volume INTEGER
                )
            """)
            connection.execute("CREATE INDEX prices_old_close ON prices(close)")
            connection.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?,?)",
                                   [("DEMO", *price()), ("DEMO", *price(close=104)), ("DEMO", *price())])
        result = save_dataframe_sqlite(batch(price()), "DEMO", str(self.db))
        self.assertEqual(result.replayed, 1)
        self.assertEqual(self.query("SELECT close FROM prices"), [(105,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM price_discrepancies"), [(1,)])
        self.assertIn(("prices_old_close",), self.query("SELECT name FROM sqlite_schema WHERE type='index'"))

    def test_concurrent_corrections_keep_a_single_audit_record(self):
        save_dataframe_sqlite(batch(price()), "DEMO", str(self.db))
        barrier = Barrier(2)

        def retry():
            barrier.wait(timeout=5)
            return save_dataframe_sqlite(batch(price(close=104)), "DEMO", str(self.db)).conflicts

        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.submit(retry), workers.submit(retry)
            self.assertEqual((first.result(), second.result()), (1, 1))
        self.assertEqual(self.query("SELECT close FROM prices"), [(105,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM price_discrepancies"), [(1,)])

    def test_csv_failure_leaves_previous_export_and_retry_repairs_it(self):
        target = self.root / "processed/prices_DEMO.csv"
        persist_prices(batch(price()), "DEMO", str(self.root))
        original = target.read_bytes()
        updated = batch(price(), price("2025-01-04"))
        with patch.object(pd.DataFrame, "to_csv", side_effect=OSError("fixture write failure")):
            with self.assertRaisesRegex(OSError, "fixture write failure"):
                persist_prices(updated, "DEMO", str(self.root))
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(self.query("SELECT COUNT(*) FROM prices"), [(2,)])
        self.assertEqual(persist_prices(updated, "DEMO", str(self.root)).replayed, 2)
        self.assertEqual(len(pd.read_csv(target)), 2)

    def test_invalid_values_fail_before_creating_ledger(self):
        for row in (price(close=float("inf")), price(volume=1.25), price(date=None)):
            with self.subTest(row=row):
                with self.assertRaises(ValueError):
                    save_dataframe_sqlite(batch(row), "DEMO", str(self.db))
                self.assertFalse(self.db.exists())

    def test_price_contract_rejects_bad_schema_timestamps_and_high_low_values(self):
        cases = [
            (batch(price()).drop(columns="volume"), "price_schema"),
            (batch(price(date="2025-01-03 10:00")), "invalid_price_date"),
            (batch(price(date=123)), "invalid_price_date"),
            (batch(price(close=107)), "inconsistent_ohlc"),
            (batch(price(close=0)), "invalid_ohlc"),
            (batch(price()).assign(high=99), "inconsistent_ohlc"),
        ]
        for frame, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(DataQualityError) as raised:
                    save_dataframe_sqlite(frame, "DEMO", str(self.db))
                self.assertEqual(raised.exception.code, expected)
                self.assertFalse(self.db.exists())

    def test_reporting_handles_absent_fx_and_first_fx_write(self):
        self.assertIsNone(get_latest_fx_rate(str(self.db)))
        self.assertFalse(self.db.exists())
        save_dataframe_sqlite(batch(price()), "DEMO", str(self.db))
        self.assertIsNone(get_latest_fx_rate(str(self.db)))
        fx = FxRate("2025-01-03", "USD", "THB", 34.5, "fixture", "2025-01-03T00:00:00Z")
        upsert_fx_rate(str(self.db), fx)
        upsert_fx_rate(str(self.db), fx)
        self.assertEqual(get_latest_fx_rate(str(self.db)), ("2025-01-03", 34.5))
        self.assertEqual(self.query("SELECT COUNT(*) FROM fx_rates"), [(1,)])

    def test_invalid_fx_cannot_overwrite_previous_rate(self):
        fx = FxRate("2025-01-03", "USD", "THB", 34.5, "fixture", "2025-01-03T00:00:00Z")
        upsert_fx_rate(str(self.db), fx)
        for rate in (-1, 0, float("nan"), float("inf")):
            with self.subTest(rate=rate):
                invalid = FxRate(fx.rate_date, fx.base, fx.quote, rate, fx.source, fx.fetched_at)
                with self.assertRaises(DataQualityError) as raised:
                    upsert_fx_rate(str(self.db), invalid)
                self.assertEqual(raised.exception.code, "invalid_fx")
        self.assertEqual(get_latest_fx_rate(str(self.db)), ("2025-01-03", 34.5))


if __name__ == "__main__":
    unittest.main()
