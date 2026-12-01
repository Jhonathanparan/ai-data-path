"""Interrupt a synthetic batch in one process and resume from another."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

import pandas as pd

from src.batch import DB_NAME, inspect_run, run_batch

RUN_ID = "checkpoint-demo"
SYMBOLS = ["DEMO-A", "DEMO-B"]


def worker(root: Path, phase: str) -> None:
    def fetch(symbol: str) -> pd.DataFrame:
        if phase == "interrupt" and symbol == SYMBOLS[1]:
            raise SystemExit(75)
        if phase == "resume" and symbol == SYMBOLS[0]:
            raise AssertionError(f"{symbol} was already checkpointed")
        print(f"Fetched {symbol}")
        return pd.DataFrame({
            "date": ["2025-01-02", "2025-01-03"],
            "open": [98, 101], "high": [102, 106], "low": [97, 100],
            "close": [100, 105], "volume": [1000, 1200],
        })

    result = run_batch(SYMBOLS, RUN_ID, root, fetch)
    if not result.complete:
        raise SystemExit("batch remains incomplete")


def demo() -> None:
    with TemporaryDirectory(prefix="market-checkpoint-") as directory:
        root = Path(directory)
        command = [sys.executable, "-B", "-m", "src.jobs.checkpoint_demo", "--workspace", directory]
        stopped = subprocess.run([*command, "--phase", "interrupt"], capture_output=True, text=True, timeout=30)
        saved = inspect_run(root, RUN_ID)
        if stopped.returncode != 75 or [item.status for item in saved.symbols] != ["completed", "running"]:
            raise RuntimeError(f"interruption checkpoint differed: {saved}, {stopped.stderr}")
        print("Interrupted process: DEMO-A completed; DEMO-B started but did not finish.")

        resumed = subprocess.run([*command, "--phase", "resume"], capture_output=True, text=True, timeout=30)
        recovered = inspect_run(root, RUN_ID)
        if (
            resumed.returncode or resumed.stdout.strip() != "Fetched DEMO-B"
            or not recovered.complete or [item.attempts for item in recovered.symbols] != [1, 2]
        ):
            raise RuntimeError(f"checkpoint did not recover: {recovered}, {resumed.stderr}")
        with closing(sqlite3.connect(root / DB_NAME)) as connection:
            count = connection.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        if count != 4:
            raise RuntimeError(f"expected four prices after resume, got {count}")
        print("New process: fetched DEMO-B only. Both symbols complete with 4 price rows.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("interrupt", "resume"), help=argparse.SUPPRESS)
    parser.add_argument("--workspace", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.phase:
        if args.workspace is None:
            parser.error("--phase requires --workspace")
        worker(args.workspace, args.phase)
    else:
        demo()


if __name__ == "__main__":
    main()
