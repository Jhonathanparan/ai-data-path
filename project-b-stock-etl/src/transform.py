"""Normalize provider types and preserve ordering for daily price rows."""

import pandas as pd

from src.quality import PRICE_COLUMNS, DataQualityError, parse_price_dates, require_price_columns


def transform_prices(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df.copy()

    require_price_columns(df)
    out = df.copy()
    out["date"] = parse_price_dates(out["date"])
    for column in PRICE_COLUMNS[1:]:
        try:
            out[column] = pd.to_numeric(out[column], errors="raise")
        except (TypeError, ValueError) as error:
            code = "invalid_volume" if column == "volume" else "invalid_ohlc"
            raise DataQualityError(code, f"{column} must be numeric") from error

    # Preserve provider order for duplicate dates so the first observation wins.
    return out.sort_values("date", kind="stable").reset_index(drop=True)
