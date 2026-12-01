import logging
import sys
import time
from src.config import STOCK_SYMBOLS
from src.load import persist_prices
from src.extract import fetch_daily_prices
from src.transform import transform_prices

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


def run_pipeline(symbols: list[str]) -> None:
    """Run the stock ETL pipeline for the given list of symbols."""
    try:
        logger.info("Starting the stock ETL pipeline.")

        for symbol in symbols:
            try:
                df = fetch_daily_prices(symbol)
                df = transform_prices(df)
                result = persist_prices(df, symbol)
                logger.info("%s: inserted=%s replayed=%s conflicts=%s",
                            symbol, result.inserted, result.replayed, result.conflicts)
                if result.conflicts:
                    logger.warning("%s: source changes retained in price_discrepancies", symbol)

                preview = result.prices.tail(10).reset_index(drop=True)
                preview.index = preview.index + 1
                logger.info("\n%s", preview)

                # Respect Alpha Vantage free-tier rate limits
                time.sleep(12)

            except Exception:
                logger.exception("Failed processing symbol: %s", symbol)
                continue

        logger.info("Pipeline run completed.")

    except Exception:
        logger.exception("An error occurred during the pipeline execution.")
        raise


def main() -> None:
    """CLI entry point for the stock ETL pipeline."""
    run_pipeline(STOCK_SYMBOLS)


if __name__ == "__main__":
    main()
