"""Load price batches into SQLite and export their authoritative CSV rows."""

from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

import pandas as pd

PRICE_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


@dataclass(frozen=True)
class LoadResult:
    inserted: int
    replayed: int
    conflicts: int
    prices: pd.DataFrame


def validate_symbol(symbol: str) -> None:
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9^][A-Za-z0-9.^=_-]*", symbol):
        raise ValueError("symbol must be a ticker without path separators")


def save_dataframe_csv(df: pd.DataFrame, symbol: str, base_dir: str = "data") -> None:
    """Replace the per-symbol CSV using a temporary file on the same filesystem."""
    if df.empty:
        return
    validate_symbol(symbol)
    processed = Path(base_dir) / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    target = processed / f"prices_{symbol}.csv"
    with TemporaryDirectory(prefix=".price-export-", dir=processed) as staging:
        staged = Path(staging) / target.name
        df.to_csv(staged, index=False)
        staged.replace(target)


def price_rows(df: pd.DataFrame) -> list[tuple]:
    dates = pd.to_datetime(df["date"], errors="raise")
    if dates.isna().any():
        raise ValueError("price dates must be present")
    rows = []
    for date, values in zip(dates.dt.strftime("%Y-%m-%d"),
                            df[PRICE_COLUMNS[1:]].itertuples(index=False, name=None)):
        prices = tuple(map(float, values[:4]))
        if any(not math.isfinite(price) for price in prices):
            raise ValueError(f"{date}: OHLC prices must be finite")
        try:
            volume = Decimal(str(values[4]))
        except InvalidOperation as error:
            raise ValueError(f"{date}: invalid share volume") from error
        if not volume.is_finite() or not 0 <= volume <= 2**63 - 1 or volume != volume.to_integral_value():
            raise ValueError(f"{date}: share volume must be a nonnegative whole number")
        rows.append((date, *prices, int(volume)))
    return rows


def record_discrepancy(
    connection: sqlite3.Connection, symbol: str, date: str, stored: tuple, incoming: tuple,
) -> None:
    # The payload pair is the event identity. Identical retries keep one audit row.
    connection.execute(
        """
        INSERT INTO price_discrepancies (symbol, date, stored_values, incoming_values)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(symbol, date, stored_values, incoming_values) DO NOTHING
        """,
        (symbol, date, json.dumps(stored), json.dumps(incoming)),
    )


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS prices (
            symbol TEXT NOT NULL, date TEXT NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume INTEGER
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS price_discrepancies (
            symbol TEXT NOT NULL, date TEXT NOT NULL,
            stored_values TEXT NOT NULL, incoming_values TEXT NOT NULL,
            first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, date, stored_values, incoming_values)
        )
        """
    )
    unique_index = "CREATE UNIQUE INDEX IF NOT EXISTS idx_prices_symbol_date ON prices(symbol, date)"
    try:
        connection.execute(unique_index)
    except sqlite3.IntegrityError:
        # A pre-index database can contain duplicate dates. Preserve the first
        # row and record divergent alternatives before removing duplicates.
        duplicates = connection.execute(
            """
            SELECT p.symbol, p.date, k.open, k.high, k.low, k.close, k.volume,
                   p.open, p.high, p.low, p.close, p.volume
            FROM prices AS p
            JOIN (
                SELECT symbol, date, MIN(rowid) AS keep_id FROM prices GROUP BY symbol, date
            ) AS keys ON keys.symbol = p.symbol AND keys.date = p.date
            JOIN prices AS k ON k.rowid = keys.keep_id
            WHERE p.rowid <> k.rowid
            """
        )
        for symbol, date, *values in duplicates:
            kept, extra = tuple(values[:5]), tuple(values[5:])
            if kept != extra:
                record_discrepancy(connection, symbol, date, kept, extra)
        connection.execute(
            "DELETE FROM prices WHERE rowid NOT IN (SELECT MIN(rowid) FROM prices GROUP BY symbol, date)"
        )
        connection.execute(unique_index)


def save_dataframe_sqlite(
    df: pd.DataFrame, symbol: str, db_path: str = "data/market_data.db",
) -> LoadResult:
    """Commit one symbol batch, retaining the original price on a conflicting replay."""
    if df.empty:
        return LoadResult(0, 0, 0, df.copy())
    validate_symbol(symbol)
    rows = price_rows(df)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    inserted = replayed = conflicts = 0
    accepted: dict[str, tuple] = {}
    with closing(sqlite3.connect(db_path)) as connection, connection:
        # Serialize the read/compare/write sequence so concurrent loaders see
        # the same authoritative row and commit audit evidence with the batch.
        connection.execute("BEGIN IMMEDIATE")
        ensure_schema(connection)
        for date, *values in rows:
            incoming = tuple(values)
            stored = connection.execute(
                "SELECT open, high, low, close, volume FROM prices WHERE symbol=? AND date=?",
                (symbol, date),
            ).fetchone()
            if stored is None:
                connection.execute(
                    "INSERT INTO prices (symbol, date, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)",
                    (symbol, date, *incoming),
                )
                stored = incoming
                inserted += 1
            elif stored == incoming:
                replayed += 1
            else:
                record_discrepancy(connection, symbol, date, stored, incoming)
                conflicts += 1
            accepted[date] = stored
    prices = pd.DataFrame([(date, *values) for date, values in sorted(accepted.items())], columns=PRICE_COLUMNS)
    return LoadResult(inserted, replayed, conflicts, prices)


def persist_prices(df: pd.DataFrame, symbol: str, base_dir: str = "data") -> LoadResult:
    """Commit the ledger first so a retry can always rebuild the CSV from it."""
    result = save_dataframe_sqlite(df, symbol, str(Path(base_dir) / "market_data.db"))
    save_dataframe_csv(result.prices, symbol, base_dir)
    return result
