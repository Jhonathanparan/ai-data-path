"""Replay an interrupted market-data import and audit a source correction."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import pandas as pd

from src.fx import FxRate, upsert_fx_rate
from src.load import LoadResult, persist_prices
from src.reporting.daily_report import generate_daily_report_md
from src.transform import transform_prices

SYMBOLS = ["DEMO-A", "DEMO-B"]
FIXTURE = [
    ("2025-01-03", 101, 106, 100, 105, 1200),
    ("2025-01-02", 98, 102, 97, 100, 1000),
]


def load_symbol(symbol: str, root: Path, *, correction: bool = False) -> LoadResult:
    prices = transform_prices(pd.DataFrame(
        FIXTURE, columns=["date", "open", "high", "low", "close", "volume"]
    ))
    if correction:
        prices.loc[prices.index[-1], "close"] = 104
    return persist_prices(prices, symbol, str(root))


def snapshot(db_path: Path) -> tuple[list, list]:
    with closing(sqlite3.connect(db_path)) as connection:
        return (
            connection.execute("SELECT * FROM prices ORDER BY symbol, date").fetchall(),
            connection.execute("SELECT * FROM fx_rates ORDER BY rate_date, base, quote").fetchall(),
        )


def main() -> None:
    with TemporaryDirectory(prefix="market-etl-demo-") as temp_dir:
        root = Path(temp_dir)
        db_path = root / "market_data.db"
        fx = FxRate("2025-01-03", "USD", "THB", 34.5, "fixture", "2025-01-03T00:00:00Z")

        # Simulate a run stopping after its first committed symbol.
        initial = load_symbol(SYMBOLS[0], root)
        retried = load_symbol(SYMBOLS[0], root)
        remaining = load_symbol(SYMBOLS[1], root)
        if (initial.inserted, retried.replayed, remaining.inserted) != (2, 2, 2):
            raise RuntimeError("retry did not distinguish committed rows from missing rows")
        upsert_fx_rate(str(db_path), fx)
        recovered = snapshot(db_path)

        for symbol in SYMBOLS:
            load_symbol(symbol, root)
        upsert_fx_rate(str(db_path), fx)
        replayed = snapshot(db_path)

        expected_keys = [(symbol, day) for symbol in SYMBOLS
                         for day in ("2025-01-02", "2025-01-03")]
        if [row[:2] for row in recovered[0]] != expected_keys or len(recovered[1]) != 1:
            raise RuntimeError("recovery did not persist the complete fixture batch")
        if recovered != replayed:
            raise RuntimeError("replay changed persisted rows")

        print("Recovered 4 price rows and 1 FX row. Replay left all database rows identical.")
        for _ in range(2):
            correction = load_symbol(SYMBOLS[0], root, correction=True)
            if (correction.inserted, correction.replayed, correction.conflicts) != (0, 1, 1):
                raise RuntimeError("source correction was not identified")
        with closing(sqlite3.connect(db_path)) as connection:
            events = connection.execute(
                "SELECT stored_values, incoming_values FROM price_discrepancies"
            ).fetchall()
        if len(events) != 1 or snapshot(db_path) != recovered:
            raise RuntimeError("correction was overwritten or its audit record was duplicated")
        stored, incoming = map(json.loads, events[0])
        csv = pd.read_csv(root / "processed" / f"prices_{SYMBOLS[0]}.csv")
        if (stored[3], incoming[3], csv["close"].iloc[-1]) != (105, 104, 105):
            raise RuntimeError("the CSV and ledger disagree on the accepted close")
        print("Conflicting close 104.00 was logged once. SQLite and CSV retain 105.00.")
        report = generate_daily_report_md(
            SYMBOLS, str(db_path), str(root / "market-report.md")
        )
        print(Path(report).read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
