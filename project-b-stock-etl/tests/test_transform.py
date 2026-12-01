import unittest

import pandas as pd

from src.transform import transform_prices


class TransformTests(unittest.TestCase):
    def test_transform_sorts_dates_and_converts_ohlcv(self):
        raw = pd.DataFrame({
            "date": ["2026-01-03", "2026-01-01", "2026-01-02"],
            "open": ["10", "8", "9"], "high": ["11", "9", "10"],
            "low": ["9", "7", "8"], "close": ["10.5", "8.5", "9.5"],
            "volume": ["1000", "800", "900"],
        })
        result = transform_prices(raw)
        self.assertEqual(list(result), list(raw))
        self.assertTrue(result["date"].is_monotonic_increasing)
        for col in ("open", "high", "low", "close", "volume"):
            self.assertTrue(pd.api.types.is_numeric_dtype(result[col]), col)


if __name__ == "__main__":
    unittest.main()
