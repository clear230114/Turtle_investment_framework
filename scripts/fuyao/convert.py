"""Type, unit, date and row-order conversions between fuyao and Tushare shapes.

Two conversions in here are load-bearing and easy to get wrong:

1. **Millisecond timestamp → 8-character ``YYYYMMDD`` string.** Downstream code
   never parses dates; it slices them positionally
   (``df["end_date"].str[4:6] == "06"``, ``.str.endswith("1231")``,
   ``.str[:4]``). So the output must be a zero-padded 8-char ``str`` — not a
   ``datetime``, not an ``int``, and never ``YYYY-MM-DD``.

2. **The conversion must use China Standard Time, not UTC.** fuyao's
   ``period_end_ms`` / ``date_ms`` / ``ex_date_ms`` are Asia/Shanghai midnight.
   Converting via UTC rolls back one day, turning ``20241231`` into
   ``20241230`` and breaking every report-period test downstream.

   A fixed UTC+8 offset is used rather than ``zoneinfo("Asia/Shanghai")``:
   Windows ships no system tz database (``zoneinfo`` would need the ``tzdata``
   wheel), and China has observed no DST since 1991, so a fixed offset is exact
   for all market data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, List, Optional

import pandas as pd

#: China Standard Time. Fixed offset — see module docstring.
CST = timezone(timedelta(hours=8))

def ms_to_yyyymmdd(ms: Any) -> Optional[str]:
    """Convert an Asia/Shanghai millisecond timestamp to ``"YYYYMMDD"``.

    Returns None for null / non-numeric input so callers can keep the value
    missing rather than inventing a date.
    """
    if ms is None:
        return None
    try:
        value = int(ms)
    except (TypeError, ValueError):
        return None
    # Integer floor-divide instead of /1000.0: avoids float rounding landing on
    # the wrong side of midnight for timestamps far from the epoch.
    dt = datetime.fromtimestamp(value // 1000, tz=CST)
    return dt.strftime("%Y%m%d")


def yyyymmdd_to_ms(date_str: Any, end_of_day: bool = False) -> Optional[int]:
    """Convert ``"YYYYMMDD"`` (or ``"YYYY-MM-DD"``) to an Asia/Shanghai ms stamp.

    Args:
        date_str: 8-digit date, with or without separators.
        end_of_day: When True, return 23:59:59.999 instead of 00:00:00 — needed
            for inclusive ``end`` bounds, since fuyao windows are timestamp
            comparisons and a midnight ``end`` would drop that day's bar.
    """
    if date_str is None:
        return None
    raw = str(date_str).strip().replace("-", "").replace("/", "")
    if len(raw) != 8 or not raw.isdigit():
        return None
    dt = datetime(int(raw[:4]), int(raw[4:6]), int(raw[6:8]), tzinfo=CST)
    if end_of_day:
        dt = dt + timedelta(hours=23, minutes=59, seconds=59, milliseconds=999)
    return int(dt.timestamp() * 1000)


def to_float(value: Any) -> Optional[float]:
    """Coerce a fuyao scalar to float, preserving missing as None.

    The indicators endpoint returns numbers as *strings*, and ``null`` means
    "not disclosed". Empty strings and unparseable text are treated as missing
    rather than as ``0.0`` — zero-filling a financial series silently changes
    every ratio computed from it.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return None if pd.isna(result) else result
    text = str(value).strip().replace(",", "")
    if not text or text.lower() in {"none", "null", "nan", "--", "-"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None

def sort_desc(df: pd.DataFrame, by: str = "end_date") -> pd.DataFrame:
    """Force newest-first ordering, the contract every consumer assumes.

    Roughly a dozen sites in ``tushare_modules/financials.py`` take ``.iloc[0]``
    as "the latest period", and ``_cagr`` documents its input as
    ``[latest, ..., oldest]`` — a reversed frame silently inverts every growth
    rate rather than raising. So ordering is enforced here, once, for all
    adapters, instead of being trusted from upstream.
    """
    if df.empty or by not in df.columns:
        return df
    return (df.sort_values(by, ascending=False, kind="mergesort")
              .reset_index(drop=True))


def ensure_columns(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    """Guarantee every expected column exists, filling absent ones with NA.

    fuyao omits fields Tushare supplied. Downstream code does ``df["goodwill"]``
    directly in places, so a missing column would raise ``KeyError`` and abort a
    whole section. An all-NA column instead flows through ``_safe_float`` and
    surfaces as「-」in the rendered table, which is the honest outcome.
    """
    cols = list(columns)
    out = df.copy()
    for col in cols:
        if col not in out.columns:
            out[col] = pd.NA
    ordered = cols + [c for c in out.columns if c not in cols]
    return out[ordered]


def empty_frame(columns: Iterable[str]) -> pd.DataFrame:
    """An empty DataFrame that still carries the expected column names.

    Used for the six capabilities fuyao does not have. ``.empty`` is True so
    consumers take their placeholder branch, yet ``df["col"]`` still works.
    """
    return pd.DataFrame({col: pd.Series(dtype="object") for col in columns})


def nan_if_non_positive(value: Any) -> float:
    """Map ``<= 0`` and missing to NaN — the Tushare ``pe_ttm`` convention.

    The screener rejects loss-makers with ``df["pe_ttm"].notna()``. Tushare
    returns NaN for them; fuyao's docs state a valuation multiple "may be
    negative, reflecting losses". Left as a negative number, a loss-making stock
    passes the "PE below threshold" filter *and* sorts to the very top, because
    negative is smaller than any positive PE. That is a wrong answer produced
    silently, so it is normalised here.
    """
    result = to_float(value)
    if result is None or result <= 0:
        return float("nan")
    return result


def first_or_none(items: Optional[List[Any]]) -> Optional[Any]:
    return items[0] if items else None


