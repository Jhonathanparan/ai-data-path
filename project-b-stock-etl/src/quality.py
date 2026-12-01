"""Validate daily market data before a batch can change the ledger."""

from decimal import Decimal, InvalidOperation
import math

import pandas as pd

PRICE_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


class DataQualityError(ValueError):
    """Validation failure with a stable code safe to save in the run ledger."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def require_price_columns(df: pd.DataFrame) -> None:
    missing = [column for column in PRICE_COLUMNS if column not in df]
    if missing or not df.columns.is_unique:
        detail = f"missing columns: {', '.join(missing)}" if missing else "duplicate column names"
        raise DataQualityError("price_schema", detail)


def parse_price_dates(values: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(values):
        raise DataQualityError("invalid_price_date", "daily price dates cannot be numeric timestamps")
    try:
        dates = pd.to_datetime(values, errors="raise")
        # The ledger is daily. Truncating intraday times would merge distinct rows.
        if dates.isna().any() or (dates != dates.dt.normalize()).any():
            raise ValueError("expected a calendar date or midnight")
    except (AttributeError, TypeError, ValueError) as error:
        raise DataQualityError("invalid_price_date", "daily price dates must be valid and date-only") from error
    return dates


def price_rows(df: pd.DataFrame) -> list[tuple]:
    require_price_columns(df)
    dates = parse_price_dates(df["date"]).dt.strftime("%Y-%m-%d")
    rows = []
    for day, values in zip(dates, df[PRICE_COLUMNS[1:]].itertuples(index=False, name=None)):
        try:
            open_, high, low, close = map(float, values[:4])
        except (TypeError, ValueError, OverflowError) as error:
            raise DataQualityError("invalid_ohlc", f"{day}: OHLC prices must be numeric") from error
        prices = (open_, high, low, close)
        if any(isinstance(value, bool) for value in values[:4]) or any(
            not math.isfinite(value) or value <= 0 for value in prices
        ):
            raise DataQualityError("invalid_ohlc", f"{day}: equity prices must be positive and finite")
        if not low <= min(open_, close) <= max(open_, close) <= high:
            raise DataQualityError("inconsistent_ohlc", f"{day}: open and close must lie between low and high")
        try:
            volume = Decimal(str(values[4]))
        except InvalidOperation as error:
            raise DataQualityError("invalid_volume", f"{day}: invalid share volume") from error
        if not volume.is_finite() or not 0 <= volume <= 2**63 - 1 or volume != volume.to_integral_value():
            raise DataQualityError("invalid_volume", f"{day}: share volume must be a nonnegative whole number")
        rows.append((day, *prices, int(volume)))
    return rows
