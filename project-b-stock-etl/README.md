# Market Data ETL

[![Market Data ETL checks](https://github.com/Jhonathanparan/ai-data-path/actions/workflows/market-data-etl.yml/badge.svg)](https://github.com/Jhonathanparan/ai-data-path/actions/workflows/market-data-etl.yml)

Load daily equity prices and FX rates into SQLite and generate a report. The pipeline distinguishes an identical retry from a provider changing a price it already supplied. It keeps the original observation, stores the discrepancy for review, and exports the accepted value.

## Run the offline demo

Use Python 3.11 or later in a virtual environment. The demo only needs pandas and uses a temporary database with fictional prices.

```bash
python -m pip install -r requirements-demo.txt
python -m src.jobs.checkpoint_demo
python -m src.jobs.replay_demo
python -m unittest discover -v
```

The checkpoint demo exits after the second symbol starts. A separate process resumes the same batch, fetches only the unfinished symbol, and verifies four price rows.

The replay demo compares an identical retry with a provider correction. It submits a revised close of **104.00** twice. Both the ledger and CSV retain **105.00**, with one entry in the discrepancy journal. It then prints the generated market report.

## How recovery works

| Situation | What gets persisted |
| --- | --- |
| New symbol and date | Insert the price under the unique `(symbol, date)` key. |
| Identical retry | Keep the existing price and count one replay. |
| Same key, different values | Keep the existing price and record the old and new values. The same pair gets one audit entry. |
| Failure partway through a symbol | Roll back the price and journal writes for that symbol together. |
| CSV fails after SQLite commits | Keep the previous file. A retry rebuilds the export from the accepted rows. |

[Price loading](src/load.py) takes a SQLite write transaction before comparing existing and incoming rows so concurrent writers use the same reference value. It publishes CSVs through a temporary file on the same filesystem. SQLite and CSV are separate writes, so a retry is the recovery mechanism between them. Older databases with duplicate dates retain the earliest stored row and audit differing alternatives.

## Inspect or resume a price run

[The batch runner](src/batch.py) stores the ordered symbol list and each symbol's most recent status, attempt count, and error type in SQLite. It marks a symbol complete after both the price write and CSV export succeed. If the process exits before that marker, the next attempt replays safely. A database lock keeps concurrent batches from racing on the same export paths.

```bash
python -m src.pipeline --run-id morning-batch --status
python -m src.pipeline --run-id morning-batch
```

Use the ID printed by your original run and the same configured symbol order to resume it. The status command reads the checkpoint without contacting a provider. A symbol left in `running` shows that its last attempt started and never recorded a result. Stock ingestion exits nonzero if any symbol remains unfinished.

FX uses an upsert keyed by date and currency pair. It can refresh independently of the stock-price policy. The [tests](tests/test_load.py) cover replay, conflicting corrections, concurrent writers, rollback, the older schema, CSV recovery, and first-time FX setup.

## Reject invalid source data

The [data contract](src/quality.py) checks the entire symbol batch before opening the price write transaction. It requires daily dates, positive finite OHLC prices, open and close within the reported low and high, and whole nonnegative volume. A rejected row leaves both the ledger and the previous CSV intact. The run status records an error code such as `inconsistent_ohlc` alongside the failed symbol. FX writes also require a valid date, currency pair, and positive finite rate.

GitHub Actions runs the offline tests and both demos on Python 3.11 and 3.14. Tests cover invalid source data, recovery after process exit, and previous checkpoint formats.

## Run against live providers

```bash
python -m pip install -r requirements.txt
cp .env.example .env
python -m src.jobs.run_daily
```

Fill in the Alpha Vantage and SendGrid settings from [the example](.env.example). The daily job loads stock prices, pulls FX from Frankfurter, generates Markdown and PDF reports after the price batch finishes, and attempts email delivery. On a partial price run it marks the summary incomplete, attaches only the CSVs from completed symbols, and exits nonzero. Use `python -m src.pipeline` to resume price ingestion on its own. The [shell wrapper](scripts/run_daily.sh) can be run by macOS launchd after creating a `.venv` in this project directory.

The database is `data/market_data.db`. [SQL examples](sql/) show row counts, latest prices, and daily returns. For example:

```bash
sqlite3 -header -column data/market_data.db < sql/03_daily_returns.sql
```

The demo exercises the ingest, export, and reporting code using synthetic inputs. It avoids live API and email calls.

[SQLite transaction semantics](https://www.sqlite.org/lang_transaction.html) · [SQLite conflict handling](https://www.sqlite.org/lang_upsert.html)
