"""Run or inspect a checkpointed stock-price batch."""

import argparse
from dataclasses import asdict
import json
import logging
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

from src.batch import RunState, inspect_run, run_batch

logger = logging.getLogger(__name__)


def run_pipeline(symbols: list[str], *, run_id: str | None = None, root: Path = Path("data")) -> RunState:
    # Import the live adapter only when fetching, so inspection needs no API keys.
    from src.extract import fetch_daily_prices

    run_id = run_id if run_id is not None else uuid4().hex
    next_request = 0.0

    def fetch(symbol: str):
        nonlocal next_request
        # Space attempts even after upstream failures. Avoid a delay after the final request.
        wait = next_request - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        next_request = time.monotonic() + 12
        return fetch_daily_prices(symbol)

    logger.info("Price batch %s", run_id)
    return run_batch(symbols, run_id, root, fetch)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", help="stable identifier to resume")
    parser.add_argument("--status", action="store_true", help="read a saved run without fetching prices")
    args = parser.parse_args()
    if args.status and not args.run_id:
        parser.error("--status requires --run-id")

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")
    try:
        if args.status:
            state = inspect_run(Path("data"), args.run_id)
        else:
            from src.config import STOCK_SYMBOLS
            state = run_pipeline(STOCK_SYMBOLS, run_id=args.run_id)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"Price batch stopped: {error}\n")
    print(json.dumps({**asdict(state), "complete": state.complete}, indent=2))
    return int(not state.complete and not args.status)


if __name__ == "__main__":
    raise SystemExit(main())
