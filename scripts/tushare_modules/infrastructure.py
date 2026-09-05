"""Turtle Investment Framework - InfrastructureMixin.

Utility methods: display formatting, period selection, store helpers.
"""

import pandas as pd

from format_utils import format_number
from fuyao import derive


class InfrastructureMixin:
    """Mixin providing infrastructure utilities for TushareClient."""

    def _unit_label(self) -> str:
        """Amount unit for display: 百万元.

        Was currency-dispatched (百万港元 / 百万美元) when the collector also
        covered HK and US listings. The scope is A-share only now, so there is one
        reporting currency and this is a constant. It stays a method rather than a
        module constant because ~35 call sites embed it in table headers and prose,
        and an accessor keeps those readable.
        """
        return "百万元"

    def _price_unit(self) -> str:
        """Price unit for display: 元. Constant for the same reason as
        :meth:`_unit_label`."""
        return "元"

    def _prepare_display_periods(self, df, max_annual=5):
        """Select up to max_annual annual reports + any newer interim reports.

        Returns (display_df, column_labels) where column_labels are like:
        ["2025Q3", "2025H1", "2025Q1", "2024", "2023", "2022", "2021", "2020"]
        """
        if df.empty:
            return df, []

        df = df.drop_duplicates(subset=["end_date"])

        fy_month_str = f"{self._fy_end_month:02d}"

        # Split into annual (FY end month) and non-annual
        annual = df[df["end_date"].str[4:6] == fy_month_str].copy()
        non_annual = df[df["end_date"].str[4:6] != fy_month_str].copy()

        # Sort annual descending, take top max_annual
        annual = annual.sort_values("end_date", ascending=False).head(max_annual)

        latest_annual_date = annual["end_date"].max() if not annual.empty else "00000000"

        # Keep only non-annual entries strictly newer than latest annual
        interim = non_annual[non_annual["end_date"] > latest_annual_date].copy()
        interim = interim.sort_values("end_date", ascending=False)

        # Build labels
        fy_month = self._fy_end_month

        def _label(end_date):
            mm = end_date[4:6]
            mmdd = end_date[4:]
            year = end_date[:4]
            if mm == fy_month_str:
                return year
            elif mmdd == "0630":
                return f"{year}H1"
            elif mmdd == "0331":
                return f"{year}Q1"
            elif mmdd == "0930":
                return f"{year}Q3"
            else:
                return f"{year}_{mmdd}"

        # Combine: interim (desc) + annual (desc)
        display_df = pd.concat([interim, annual], ignore_index=True)
        if display_df.empty:
            return display_df, []

        labels = [_label(d) for d in display_df["end_date"]]
        return display_df, labels

    # --- Feature #90-92: Derived metrics (Section 17) ---

    @staticmethod
    def _safe_float(val) -> float | None:
        """Convert a value to float, returning None for NaN/None."""
        if val is None:
            return None
        try:
            f = float(val)
            return None if f != f else f  # NaN check
        except (TypeError, ValueError):
            return None

    def _get_annual_df(self, store_key: str) -> pd.DataFrame:
        """Get stored DataFrame filtered to annual periods only."""
        df = self._store.get(store_key)
        if df is None or df.empty:
            return pd.DataFrame()
        fy_month_str = f"{self._fy_end_month:02d}"
        annual = df[df["end_date"].str[4:6] == fy_month_str].copy()
        return annual.sort_values("end_date", ascending=False)

    def _get_annual_series(self, store_key: str, col: str) -> list[tuple[str, float | None]]:
        """Extract (year_label, value) pairs for annual periods, sorted desc."""
        df = self._get_annual_df(store_key)
        if df.empty or col not in df.columns:
            return []
        result = []
        for _, r in df.iterrows():
            year = str(r["end_date"])[:4]
            result.append((year, self._safe_float(r.get(col))))
        return result


    def _get_payout_by_year(self) -> dict[str, float]:
        """Get payout ratio (%) by year from stored dividend data.

        Computed **per share**: 每股分红合计 ÷ 基本每股收益, not Tushare's
        ``现金分红 × 基数股本 ÷ 归母净利润``. The data source publishes no
        ``base_share``, so the distributed *amount* is not observable, while both
        per-share figures are — and their quotient is the same ratio with the share
        count cancelled out (see :func:`fuyao.derive.payout_ratio`).

        Every ex-dividend event attributed to a year is summed first, because the
        source emits one row per event: a company paying an interim and a final
        dividend would otherwise read as half its real payout.
        """
        div_df = self._store.get("dividends")
        income_df = self._get_annual_df("income")
        if div_df is None or div_df.empty or income_df.empty:
            return {}

        dps_by_year: dict[str, float] = {}
        for _, r in div_df.iterrows():
            year = str(r.get("end_date", ""))[:4]
            dps = self._safe_float(r.get("cash_div_tax"))
            if not year or dps is None:
                continue
            dps_by_year[year] = dps_by_year.get(year, 0.0) + dps

        eps_by_year: dict[str, float | None] = {}
        for _, r in income_df.iterrows():
            eps_by_year[str(r["end_date"])[:4]] = self._safe_float(r.get("basic_eps"))

        result: dict[str, float] = {}
        for year, dps in dps_by_year.items():
            ratio = derive.payout_ratio(dps, eps_by_year.get(year))
            if ratio is not None:
                result[year] = ratio
        return result
