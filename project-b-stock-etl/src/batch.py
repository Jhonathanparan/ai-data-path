"""Checkpoint price batches independently of provider and reporting code."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import sqlite3

import pandas as pd

from src.load import LoadResult, persist_prices, validate_symbol
from src.quality import DataQualityError
from src.transform import transform_prices

logger = logging.getLogger(__name__)
DB_NAME = "market_data.db"
LOCK_NAME = "market_etl.lock.sqlite3"


@dataclass(frozen=True)
class SymbolState:
    symbol: str
    status: str
    attempts: int
    inserted: int
    replayed: int
    conflicts: int
    error_type: str | None
    updated_at: str
    error_code: str | None = None


@dataclass(frozen=True)
class RunState:
    run_id: str
    symbols: tuple[SymbolState, ...]

    @property
    def complete(self) -> bool:
        return all(item.status == "completed" for item in self.symbols)

    @property
    def completed_symbols(self) -> list[str]:
        return [item.symbol for item in self.symbols if item.status == "completed"]


def prepare_run(connection: sqlite3.Connection, run_id: str, symbols: list[str]) -> None:
    with connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS etl_runs (
                run_id TEXT PRIMARY KEY,
                symbol_order TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS etl_symbols (
                run_id TEXT NOT NULL REFERENCES etl_runs(run_id),
                symbol TEXT NOT NULL,
                position INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'running', 'failed', 'completed')),
                attempts INTEGER NOT NULL DEFAULT 0,
                inserted INTEGER NOT NULL DEFAULT 0,
                replayed INTEGER NOT NULL DEFAULT 0,
                conflicts INTEGER NOT NULL DEFAULT 0,
                error_type TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                error_code TEXT,
                PRIMARY KEY(run_id, symbol)
            );
        """)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(etl_symbols)")}
        if "error_code" not in columns:
            connection.execute("ALTER TABLE etl_symbols ADD COLUMN error_code TEXT")
        existing = connection.execute("SELECT symbol_order FROM etl_runs WHERE run_id=?", (run_id,)).fetchone()
        if existing is not None:
            if json.loads(existing[0]) != symbols:
                raise ValueError("this run ID belongs to a different ordered symbol list")
            return
        connection.execute("INSERT INTO etl_runs VALUES (?, ?)", (run_id, json.dumps(symbols)))
        connection.executemany(
            "INSERT INTO etl_symbols(run_id, symbol, position) VALUES (?,?,?)",
            ((run_id, symbol, position) for position, symbol in enumerate(symbols)),
        )


def snapshot(connection: sqlite3.Connection, run_id: str) -> RunState:
    # Status can inspect a checkpoint written by the previous version without migrating it.
    columns = {row[1] for row in connection.execute("PRAGMA table_info(etl_symbols)")}
    error_column = "error_code" if "error_code" in columns else "NULL"
    rows = connection.execute(
        f"""SELECT symbol, status, attempts, inserted, replayed, conflicts, error_type, updated_at, {error_column}
           FROM etl_symbols WHERE run_id=? ORDER BY position""",
        (run_id,),
    ).fetchall()
    if not rows:
        raise ValueError(f"no price checkpoints for run {run_id}")
    return RunState(run_id, tuple(SymbolState(*row) for row in rows))


def inspect_run(root: Path, run_id: str) -> RunState:
    db = root / DB_NAME
    if not db.is_file():
        raise ValueError(f"no price checkpoints for run {run_id}")
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='etl_symbols'"
        ).fetchone()
        if exists is None:
            raise ValueError(f"no price checkpoints for run {run_id}")
        return snapshot(connection, run_id)


def mark_finished(
    connection: sqlite3.Connection, run_id: str, symbol: str,
    result: LoadResult | None, error_type: str | None, error_code: str | None = None,
) -> None:
    status = "failed" if result is None else "completed"
    counts = (0, 0, 0) if result is None else (result.inserted, result.replayed, result.conflicts)
    with connection:
        connection.execute(
            """UPDATE etl_symbols
               SET status=?, inserted=?, replayed=?, conflicts=?, error_type=?, error_code=?, updated_at=CURRENT_TIMESTAMP
               WHERE run_id=? AND symbol=?""",
            (status, *counts, error_type, error_code, run_id, symbol),
        )


def run_batch(
    symbols: list[str], run_id: str, root: Path, fetch: Callable[[str], pd.DataFrame],
) -> RunState:
    """Ingest unfinished symbols and return their persisted outcome."""
    if not run_id.strip() or not symbols or len(symbols) != len(set(symbols)):
        raise ValueError("provide a run ID and a nonempty list of distinct symbols")
    for symbol in symbols:
        validate_symbol(symbol)

    root.mkdir(parents=True, exist_ok=True)
    # Separate the workspace lock from the ledger so the batch can commit each checkpoint.
    with closing(sqlite3.connect(root / LOCK_NAME, timeout=1)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise RuntimeError("another price batch is using this data directory") from error
            raise
        with closing(sqlite3.connect(root / DB_NAME)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            prepare_run(connection, run_id, symbols)
            completed = set(snapshot(connection, run_id).completed_symbols)
            for symbol in symbols:
                if symbol in completed:
                    continue
                with connection:
                    connection.execute(
                        """UPDATE etl_symbols SET status='running', attempts=attempts+1,
                           error_type=NULL, error_code=NULL, updated_at=CURRENT_TIMESTAMP
                           WHERE run_id=? AND symbol=?""",
                        (run_id, symbol),
                    )
                try:
                    prices = transform_prices(fetch(symbol))
                    if prices.empty:
                        raise DataQualityError("empty_prices", "source returned no price rows")
                    result = persist_prices(prices, symbol, str(root))
                except Exception as error:
                    # Provider error text can include URLs containing API keys.
                    error_type = type(error).__name__
                    error_code = error.code if isinstance(error, DataQualityError) else None
                    mark_finished(connection, run_id, symbol, None, error_type, error_code)
                    logger.warning("%s: price attempt failed (%s)", symbol, error_code or error_type)
                else:
                    # An interruption before this marker safely replays the ledger and export.
                    mark_finished(connection, run_id, symbol, result, None)
                    logger.info("%s: inserted=%d replayed=%d conflicts=%d", symbol,
                                result.inserted, result.replayed, result.conflicts)
                    if result.conflicts:
                        logger.warning("%s: source changes retained in price_discrepancies", symbol)
            return snapshot(connection, run_id)
