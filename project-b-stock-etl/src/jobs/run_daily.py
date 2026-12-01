from __future__ import annotations

import logging
import sys
from datetime import date
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from src.config import STOCK_SYMBOLS

from src.notify.sendgrid_emailer import send_email
from src.pipeline import run_pipeline
from src.fx import fetch_fx_rate, upsert_fx_rate
from src.reporting.summary import build_summary, format_email
from src.reporting.daily_report import generate_daily_report_md
from src.reporting.pdf_report import generate_daily_report_pdf

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)

logger = logging.getLogger(__name__)

DB_PATH = Path("data") / "market_data.db"
REPORTS_DIR = Path("data") / "reports"


def main() -> int:
    """Run the daily job: stocks ETL + FX fetch, generate MD/PDF reports, email attachments."""
    load_dotenv()
    logger.info("Starting run_daily")

    symbols = STOCK_SYMBOLS
    logger.info("Symbols configured: %s", symbols)

    price_run = None

    # 1) Run ETL
    try:
        logger.info("Running ETL for symbols: %s", symbols)
        price_run = run_pipeline(symbols)
    except Exception as error:
        logger.error("Price batch stopped (%s)", type(error).__name__)
    etl_ok = price_run is not None and price_run.complete
    completed = price_run.completed_symbols if price_run else []
    if etl_ok:
        logger.info("All price symbols completed.")

    # 1b) Fetch + store FX rate (2nd data source)
    try:
        fx = fetch_fx_rate("USD", "THB")
        upsert_fx_rate(str(DB_PATH), fx)
        logger.info(
            "Stored FX %s/%s=%s on %s", fx.base, fx.quote, fx.rate, fx.rate_date
        )
    except Exception:
        # Do not fail the run if FX is unavailable.
        logger.exception("FX fetch/store failed.")

    # 2) Build summary + attachments
    if price_run:
        remaining = [item.symbol for item in price_run.symbols if item.status != "completed"]
        run_notes = (f"Price run ID: {price_run.run_id}",)
        if remaining:
            run_notes += (f"Unfinished price symbols: {', '.join(remaining)}",)
    else:
        run_notes = ("Price batch stopped before a run summary was available.",)
    # Attach only CSVs from symbols that completed in this invocation's price batch.
    summary = build_summary(completed, run_notes=run_notes)
    body = format_email(summary)
    subject = f"Stock ETL Report — {date.today().isoformat()}"
    if not etl_ok:
        subject += " [INCOMPLETE]"

    # 2b) Generate markdown daily report
    report_path: Optional[str] = None
    if etl_ok:
        try:
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            report_path = generate_daily_report_md(symbols)
            logger.info("Generated daily report: %s", report_path)
        except Exception:
            logger.exception("Failed to generate daily report.")
    else:
        logger.warning(
            "Skipping markdown report because ETL did not complete successfully."
        )

    # 2c) Generate PDF daily report
    pdf_report_path: Optional[str] = None
    if etl_ok:
        try:
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            pdf_report_path = generate_daily_report_pdf(symbols)
            logger.info("Generated PDF report: %s", pdf_report_path)
        except Exception:
            logger.exception("Failed to generate PDF report.")
    else:
        logger.warning("Skipping PDF report because ETL did not complete successfully.")

    # 3) Send email
    attachments = list(summary.processed_csv_files)
    if report_path:
        attachments.append(report_path)
    if pdf_report_path:
        attachments.append(pdf_report_path)

    try:
        send_email(subject=subject, body_text=body, attachments=attachments)
        logger.info("Email queued via SendGrid.")
    except Exception:
        logger.exception("Failed to send email via SendGrid.")
    return int(not etl_ok)


if __name__ == "__main__":
    raise SystemExit(main())
