#!/usr/bin/env python3
"""Turtle Screener (龟龟选股器) — Core screening logic.

Two-tier architecture:
  Tier 1: Bulk market data screening (~5s, 2 API calls)
  Tier 2: Per-stock deep analysis (~5s/stock)

Usage:
    python3 scripts/screener_core.py --tier1-only
    python3 scripts/screener_core.py --tier2-limit 50
    python3 scripts/screener_core.py --min-roe 15 --max-pe 30 --csv output/results.csv
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from config import get_api_key, get_risk_free_rate
from fuyao import derive
from screener_config import ScreenerConfig

# Lazy import to avoid circular dependency at module level
_TushareClient = None


def _get_tushare_client_class():
    global _TushareClient
    if _TushareClient is None:
        from tushare_collector import TushareClient
        _TushareClient = TushareClient
    return _TushareClient


# ============================================================
# Tier 2 field supersets (union of all consumers per API)
# ============================================================

_TIER2_FIELDS = {
    "income": "ts_code,end_date,n_income_attr_p,operate_profit,fin_exp,non_oper_income,oth_income,asset_disp_income,revenue,basic_eps",
    "balancesheet": ("ts_code,end_date,money_cap,trad_asset,st_borr,lt_borr,"
                     "bond_payable,non_cur_liab_due_1y,goodwill,total_assets,"
                     "total_hldr_eqy_exc_min_int"),
    "cashflow": ("ts_code,end_date,n_cashflow_act,c_pay_acq_const_fiolta,"
                 "depr_fa_coga_dpba,amort_intang_assets,lt_amort_deferred_exp"),
    "dividend": "ts_code,end_date,cash_div_tax",
    "fina_indicator": ("ts_code,end_date,roe_waa,grossprofit_margin,"
                       "debt_to_assets,profit_dedt,"
                       "ebitda,fcff,netdebt,interestdebt"),
    "weekly": "ts_code,trade_date,close",
    # Per-candidate re-request: the whole-market snapshot cannot carry total_mv
    # (see adapt_daily_basic), so Tier 2 asks per stock, which derives it.
    "daily_basic": "ts_code,trade_date,close,pe_ttm,pb,total_mv,total_share,circ_mv",
}

# TTL category for each Tier 2 API
_TIER2_TTL_CATEGORY = {
    "income": "financial",
    "balancesheet": "financial",
    "cashflow": "financial",
    "dividend": "financial",
    "fina_indicator": "financial",
    "weekly": "market",
    "daily_basic": "market",
}

# ============================================================
# Cache
# ============================================================

# ScreenerCache now lives in cache_utils; re-exported here so existing
# imports (`from screener_core import ScreenerCache`) keep working.
from cache_utils import ScreenerCache


# ============================================================
# TushareScreener
# ============================================================


class TushareScreener:
    """Main screener class: Tier 1 bulk screening + Tier 2 deep analysis.

    Named for the API it was written against; the data source is now the
    同花顺/fuyao REST API via ``FuyaoProvider``. The ``_safe_call`` seam and every
    column name below are unchanged, which is why the ~1300 lines of scoring logic
    needed no edits.
    """

    def __init__(self, api_key: str | None = None,
                 config: ScreenerConfig | None = None, provider=None):
        self.config = config or ScreenerConfig()
        # Resolution is deferred to FuyaoProvider so the key is read in exactly one
        # place. ``provider`` is injectable for tests and for sharing one provider
        # (hence one cached industry map) with TushareClient.
        self._api_key = api_key
        self._provider = provider
        self.cache = ScreenerCache(self.config.cache_dir)
        self._rf_cache: float | None = None  # global risk-free rate
        self._stock_data_cache: dict[str, pd.DataFrame] = {}  # per-stock in-memory cache

    def _get_pro(self):
        """Lazily build the provider. Named ``_get_pro`` for call-site compatibility."""
        if self._provider is None:
            from fuyao import FuyaoProvider
            self._provider = FuyaoProvider(api_key=self._api_key or get_api_key())
        return self._provider

    def _safe_call(self, api_name: str, **kwargs) -> pd.DataFrame:
        """Fetch one endpoint as a Tushare-shaped frame.

        Retry, throttle and error classification live in ``FuyaoClient``; a data
        failure returns an empty frame so one unscoreable stock does not abort a
        4000-stock pass.
        """
        return self._get_pro().safe_call(api_name, **kwargs)

    def _cached_call(self, api_name: str, ts_code: str | None = None,
                     **kwargs) -> pd.DataFrame:
        """Wrapper around _safe_call with in-memory + disk caching.

        Lookup order: memory dict → disk Parquet → API call.
        Uses _TIER2_FIELDS superset for the API's fields parameter.
        """
        # Build cache key
        if ts_code is not None:
            cache_key = f"tier2_{ts_code}_{api_name}"
        else:
            cache_key = f"global_{api_name}"

        # 1. Check in-memory cache
        if cache_key in self._stock_data_cache:
            return self._stock_data_cache[cache_key]

        # 2. Determine TTL
        category = _TIER2_TTL_CATEGORY.get(api_name, "financial")
        cfg = self.config
        if category == "financial":
            ttl_seconds = cfg.cache_tier2_financial_ttl_hours * 3600
        elif category == "market":
            ttl_seconds = cfg.cache_tier2_market_ttl_hours * 3600
        else:  # global
            ttl_seconds = cfg.cache_tier2_global_ttl_hours * 3600

        # 3. Check disk cache
        disk_df = self.cache.get(cache_key, ttl_seconds)
        if disk_df is not None:
            self._stock_data_cache[cache_key] = disk_df
            return disk_df

        # 4. Call API with superset fields
        call_kwargs = dict(kwargs)
        if api_name in _TIER2_FIELDS:
            call_kwargs["fields"] = _TIER2_FIELDS[api_name]
        if ts_code is not None:
            call_kwargs["ts_code"] = ts_code

        df = self._safe_call(api_name, **call_kwargs)

        # Rename Tushare API fields to project internal names
        if api_name == "income" and not df.empty:
            df.rename(columns={"fin_exp": "finance_exp"}, inplace=True)

        # 5. Cache non-empty results
        if not df.empty:
            self._stock_data_cache[cache_key] = df
            self.cache.put(cache_key, df)

        return df

    def _clear_stock_cache(self, ts_code: str) -> None:
        """Clear in-memory cache entries for a single stock. Disk cache is preserved."""
        prefix = f"tier2_{ts_code}_"
        keys_to_remove = [k for k in self._stock_data_cache if k.startswith(prefix)]
        for k in keys_to_remove:
            del self._stock_data_cache[k]

    # ---- Tier 1: Bulk data ----

    def _get_latest_trade_date(self) -> str:
        """Get the latest trading date with fully-populated daily_basic data.

        Before 19:00, today's data may not be settled, so we use yesterday as the
        end_date to get the previous trade date. Note that the fuyao snapshot is
        *latest*, not as-of: this date labels the row, it does not select it.
        """
        now = datetime.now()
        if now.hour < 19:
            end = (now - timedelta(days=1)).strftime("%Y%m%d")
        else:
            end = now.strftime("%Y%m%d")
        start = (now - timedelta(days=10)).strftime("%Y%m%d")
        df = self._safe_call("trade_cal", exchange="SSE",
                             start_date=start, end_date=end,
                             fields="cal_date,is_open")
        if df.empty:
            return end
        open_days = df[df["is_open"] == 1].sort_values("cal_date", ascending=False)
        if open_days.empty:
            return end
        return open_days.iloc[0]["cal_date"]

    def _tier1_bulk_data(self, force_refresh: bool = False) -> pd.DataFrame:
        """Fetch full A-share universe: stock_basic + daily_basic merged.

        Returns merged DataFrame with columns from both APIs.
        Uses cache with configurable TTL.
        """
        cfg = self.config
        trade_date = self._get_latest_trade_date()

        # --- stock_basic ---
        sb_key = "stock_basic_all"
        sb_ttl = cfg.cache_stock_basic_ttl_days * 86400
        stock_df = None if force_refresh else self.cache.get(sb_key, sb_ttl)
        if stock_df is None:
            stock_df = self._safe_call(
                "stock_basic",
                fields="ts_code,name,industry,area,market,list_date"
            )
            if not stock_df.empty:
                self.cache.put(sb_key, stock_df)

        # --- daily_basic ---
        db_key = f"daily_basic_{trade_date}"
        # same-day cache: TTL = rest of day (use 18 hours as proxy)
        db_ttl = 18 * 3600 if cfg.cache_daily_basic_ttl_days == 0 else cfg.cache_daily_basic_ttl_days * 86400
        daily_df = None if force_refresh else self.cache.get(db_key, db_ttl)
        if daily_df is None:
            daily_df = self._safe_call(
                "daily_basic",
                trade_date=trade_date,
                # total_mv/dv_ttm/turnover_rate have no whole-market source and
                # come back NA; requested anyway so the column set is stable and
                # a future data source can fill them without a code change.
                fields="ts_code,trade_date,close,pe_ttm,pb,total_mv,circ_mv,dv_ttm,turnover_rate"
            )
            if not daily_df.empty:
                self.cache.put(db_key, daily_df)

        if stock_df.empty or daily_df.empty:
            return pd.DataFrame()

        # Merge on ts_code
        merged = stock_df.merge(daily_df, on="ts_code", how="inner")
        return merged

    # ---- Tier 1: Filter ----

    def _tier1_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        """Apply Tier 1 hard filters. Returns filtered DataFrame with 'channel' column.

        Two gates from the Tushare era are gone, because the whole-market snapshot
        has no source for them: 换手率 (needs free-float share count) and 股息率
        (needs a TTM dividend series aligned to today's price). The dividend gate
        is not dropped, it *moves* — :meth:`_check_dividend` re-applies it per
        candidate in Tier 2, where a ``dividend`` call per stock is affordable.
        Scoring the missing inputs as zero instead would have quietly reordered
        the whole ranking around two constants.
        """
        if df.empty:
            df = df.copy()
            df["channel"] = pd.Series(dtype="object")
            return df

        cfg = self.config
        today = datetime.now()

        # 1. Remove ST/PT/退市整理
        mask = ~df["name"].str.contains(r"\*ST|ST|PT|退市", na=False, regex=True)
        df = df[mask].copy()

        # 1b. Exclude configured industries (default: 银行/保险/证券).
        #    ``industry`` is the 同花顺 industry name from stock_basic, so the
        #    filter is an exact-name match, not a substring match — "证券" must
        #    not also swallow anything else. NaN industries are kept, because an
        #    unknown industry is not evidence of being a financial.
        excluded = set(cfg.exclude_industries)
        if cfg.include_bank:
            excluded.discard("银行")
        if excluded:
            df = df[~df["industry"].isin(excluded)].copy()

        # 2. Listing age >= min_listing_years
        #    ``list_date`` has no fuyao source, so the whole column arrives as
        #    ``pd.NA``. A bare ``df["list_date"] <= cutoff`` then evaluates False
        #    for *every* row — NA comparisons are False, not NA, so the mask is a
        #    plain all-False bool — and the entire universe disappears with no
        #    error. Skipping the filter and recording it is the honest
        #    degradation: a screen that silently returns nothing looks like "no
        #    stock qualified" rather than "this criterion could not be applied".
        cutoff = (today - timedelta(days=cfg.min_listing_years * 365)).strftime("%Y%m%d")
        listed = df["list_date"].notna()
        if listed.any():
            df = df[listed & (df["list_date"] <= cutoff)].copy()
        else:
            derive.warn_once(
                "list_date_unavailable",
                f"上市日期无数据源，已跳过「上市满 {cfg.min_listing_years} 年」过滤"
                f"（阈值 {cutoff}）——次新股仍可能出现在结果里",
            )

        # 3. Float market cap >= min_market_cap_yi (circ_mv is in 万元 → 亿: / 10000)
        #    流通市值, not 总市值: the whole-market snapshot has no share count, so
        #    total_mv cannot be derived here (adapt_daily_basic explains why).
        df = df[df["circ_mv"].notna()].copy()
        df = df[df["circ_mv"] / 10000 >= cfg.min_market_cap_yi].copy()

        # 4. PB > 0 and <= max_pb
        df = df[df["pb"].notna()].copy()
        df = df[(df["pb"] > 0) & (df["pb"] <= cfg.max_pb)].copy()

        # 5. Dual-channel PE split
        #    pe_ttm is NaN for loss-making stocks (not negative)
        pe_valid = df["pe_ttm"].notna()
        main_mask = pe_valid & (df["pe_ttm"] > 0) & (df["pe_ttm"] <= cfg.max_pe)
        obs_mask = ~pe_valid  # NaN PE = loss-making → observation channel

        main_df = df[main_mask].copy()
        obs_df = df[obs_mask].copy()
        main_df["channel"] = "main"

        # 6. Observation channel: top N by float market cap
        obs_df = obs_df.sort_values("circ_mv", ascending=False).head(cfg.obs_channel_limit)
        obs_df["channel"] = "observation"

        result = pd.concat([main_df, obs_df], ignore_index=True)
        return result

    # ---- Tier 1: Rank & Cut ----

    def _tier1_rank_and_cut(self, df: pd.DataFrame) -> pd.DataFrame:
        """Rank main channel by composite score, merge with observation channel.

        The score is PE- and PB-based only. ``dv_weight`` has no input in the
        whole-market snapshot (no ``dv_ttm``), so it is **redistributed** over the
        two surviving terms in proportion to their configured weights rather than
        multiplied by zero — a zero term would silently shrink every score toward
        the bottom of the range and change which names make the cut, whereas
        renormalising keeps the ranking a pure PE/PB trade-off at the configured
        3:3 ratio.
        """
        if df.empty:
            return df

        cfg = self.config
        main = df[df["channel"] == "main"].copy()
        obs = df[df["channel"] == "observation"].copy()

        if not main.empty:
            # Normalize for scoring: higher is better.
            # 1/PE and 1/PB: higher means cheaper.
            pe_inv = 1.0 / main["pe_ttm"]
            pe_inv_max = pe_inv.max()
            if pe_inv_max > 0:
                main["_pe_norm"] = pe_inv / pe_inv_max
            else:
                main["_pe_norm"] = 0

            pb_inv = 1.0 / main["pb"]
            pb_inv_max = pb_inv.max()
            if pb_inv_max > 0:
                main["_pb_norm"] = pb_inv / pb_inv_max
            else:
                main["_pb_norm"] = 0

            total_w = cfg.pe_weight + cfg.pb_weight
            if total_w <= 0:
                pe_w = pb_w = 0.5
            else:
                pe_w = cfg.pe_weight / total_w
                pb_w = cfg.pb_weight / total_w

            main["tier1_score"] = (
                pe_w * main["_pe_norm"] +
                pb_w * main["_pb_norm"]
            )
            main = main.sort_values("tier1_score", ascending=False)
            main = main.head(cfg.tier2_main_limit)
            main = main.drop(columns=["_pe_norm", "_pb_norm"])
        else:
            main["tier1_score"] = []

        # Observation channel: already limited in _tier1_filter
        obs["tier1_score"] = 0.0

        result = pd.concat([main, obs], ignore_index=True)
        return result

    # ---- Tier 2: Hard vetoes ----

    def _check_hard_vetoes(self, ts_code: str) -> tuple[bool, str]:
        """Formerly pledge-ratio and audit-opinion vetoes. Now a no-op.

        The fuyao API has no 股权质押 or 审计意见 endpoint, so neither veto can be
        evaluated. It is kept as a named seam (rather than deleted from the
        pipeline) so the gap has one obvious place to be re-filled, and so the
        run report can state that these two vetoes were **not applied** — silently
        passing every stock would read as "no stock had a pledge problem".

        Returns (True, "") always; :attr:`skipped_vetoes` names what was skipped.
        """
        return True, ""

    #: Vetoes the pipeline can no longer evaluate, surfaced in the run report.
    skipped_vetoes = ("股权质押比例", "审计意见")

    # ---- Tier 2: Dividend gate (moved down from Tier 1) ----

    def _check_dividend(self, ts_code: str, close: float
                        ) -> tuple[bool, dict[str, Any]]:
        """Require a positive trailing dividend; compute dv_ttm from raw payouts.

        Tier 1 used ``daily_basic.dv_ttm``, which the whole-market snapshot does
        not carry. Here the yield is rebuilt as ``最近12个月每股现金分红 ÷ 现价``
        from the ``dividend`` endpoint.

        ``cash_div_tax`` is per-share and pre-tax, matching Tushare's dv_ttm
        definition. Payouts are attributed by ``end_date`` (the report period),
        which is the same attribution §6 uses.

        Returns (passed, {"dv_ttm": float | None}). Passes when a positive
        dividend is found in the trailing window; a stock with no dividend rows
        fails, which is the Tier 1 behaviour this replaces.
        """
        metrics: dict[str, Any] = {"dv_ttm": None}
        if close <= 0:
            return False, metrics

        try:
            div_df = self._cached_call("dividend", ts_code=ts_code)
        except Exception:
            return False, metrics
        if div_df.empty or "cash_div_tax" not in div_df.columns:
            return False, metrics

        cutoff = (datetime.now() - timedelta(days=365)).strftime("%Y%m%d")
        recent = div_df[div_df["end_date"].astype(str) >= cutoff]
        if recent.empty:
            # Fall back to the newest report period available: a company that
            # paid on last year's annual report has not stopped paying, it just
            # has not reported yet.
            newest = div_df["end_date"].astype(str).max()
            recent = div_df[div_df["end_date"].astype(str) == newest]

        dps = pd.to_numeric(recent["cash_div_tax"], errors="coerce").sum()
        if not dps or dps <= 0:
            return False, metrics

        metrics["dv_ttm"] = float(dps) / close * 100
        return True, metrics

    # ---- Tier 2: Financial quality ----

    def _check_financial_quality(self, ts_code: str, channel: str = "main"
                                 ) -> tuple[bool, dict[str, Any]]:
        """Check ROE, gross margin, debt ratio. For observation channel, also check profit_dedt.

        Returns (passed, metrics_dict).
        """
        cfg = self.config
        metrics: dict[str, Any] = {}

        try:
            fi_df = self._cached_call("fina_indicator", ts_code=ts_code)
        except Exception:
            return False, metrics

        if fi_df.empty:
            return False, metrics

        # Use latest annual report
        fi_df = fi_df.sort_values("end_date", ascending=False)
        annual = fi_df[fi_df["end_date"].str.endswith("1231")]
        if annual.empty:
            row = fi_df.iloc[0]
        else:
            row = annual.iloc[0]

        roe = row.get("roe_waa")
        gm = row.get("grossprofit_margin")
        debt = row.get("debt_to_assets")
        profit_dedt = row.get("profit_dedt")

        # ``pd.notna`` rather than ``v is not None and v == v``: an indicator the
        # THS ability arrays do not carry arrives as ``pd.NA``, and ``pd.NA ==
        # pd.NA`` is ``pd.NA``, whose truthiness raises TypeError. The old idiom
        # only ever handled float NaN.
        metrics["roe_waa"] = float(roe) if pd.notna(roe) else None
        metrics["gross_margin"] = float(gm) if pd.notna(gm) else None
        metrics["debt_to_assets"] = float(debt) if pd.notna(debt) else None
        metrics["profit_dedt"] = float(profit_dedt) if pd.notna(profit_dedt) else None

        # Observation channel: FCF-based quality gates
        if channel == "observation":
            return self._check_obs_quality(ts_code, metrics, cfg)

        # Financial quality checks (main channel)
        if metrics["roe_waa"] is not None and metrics["roe_waa"] < cfg.min_roe:
            return False, metrics
        if metrics["gross_margin"] is not None and metrics["gross_margin"] < cfg.min_gross_margin:
            return False, metrics
        if metrics["debt_to_assets"] is not None and metrics["debt_to_assets"] > cfg.max_debt_ratio:
            return False, metrics

        return True, metrics

    def _check_obs_quality(self, ts_code: str, metrics: dict[str, Any],
                           cfg: "ScreenerConfig") -> tuple[bool, dict[str, Any]]:
        """Observation-channel quality check: FCF-based signals.

        Gates:
        1. ROE >= min_roe_obs (default 0%, relaxed from 8%)
        2. Gross margin >= min_gross_margin (same as main, 15%)
        3. Debt ratio <= max_debt_ratio (same as main, 70%)
        4. OCF > 0 (if obs_require_ocf_positive)
        5. FCF margin (FCF/Revenue) >= min_fcf_margin_obs (default 0%)
        6. FCF positive years >= min_fcf_positive_years_obs (default 2 of 5)
        """
        # Gate 1: Relaxed ROE
        if metrics["roe_waa"] is not None and metrics["roe_waa"] < cfg.min_roe_obs:
            return False, metrics

        # Gate 2: Gross margin (same as main)
        if metrics["gross_margin"] is not None and metrics["gross_margin"] < cfg.min_gross_margin:
            return False, metrics

        # Gate 3: Debt ratio (same as main)
        if metrics["debt_to_assets"] is not None and metrics["debt_to_assets"] > cfg.max_debt_ratio:
            return False, metrics

        # Fetch cashflow and income for FCF-based gates
        # (cached: will be reused by Factor 2/4 later, zero extra API calls)
        try:
            cf_df = self._cached_call("cashflow", ts_code=ts_code)
            income_df = self._cached_call("income", ts_code=ts_code,
                                          report_type="1")
        except Exception:
            return False, metrics

        if cf_df.empty:
            return False, metrics

        def _sf(val):
            if val is None:
                return None
            try:
                f = float(val)
                return None if f != f else f
            except (TypeError, ValueError):
                return None

        cf_sorted = cf_df.sort_values("end_date", ascending=False)
        annual_cf = cf_sorted[cf_sorted["end_date"].str.endswith("1231")]

        if annual_cf.empty:
            return False, metrics

        latest_cf = annual_cf.iloc[0]
        ocf = _sf(latest_cf.get("n_cashflow_act"))
        capex = _sf(latest_cf.get("c_pay_acq_const_fiolta"))

        # Gate 4: OCF positive
        if cfg.obs_require_ocf_positive:
            if ocf is None or ocf <= 0:
                return False, metrics

        # Compute FCF (raw yuan)
        ocf_val = ocf if ocf is not None else 0
        capex_val = abs(capex) if capex is not None else 0
        fcf = ocf_val - capex_val

        # Gate 5: FCF margin = FCF / Revenue * 100 (both in raw yuan)
        revenue = None
        if not income_df.empty:
            inc_sorted = income_df.sort_values("end_date", ascending=False)
            annual_inc = inc_sorted[inc_sorted["end_date"].str.endswith("1231")]
            if not annual_inc.empty:
                revenue = _sf(annual_inc.iloc[0].get("revenue"))

        if revenue is not None and revenue > 0:
            fcf_margin = fcf / revenue * 100
            metrics["fcf_margin"] = fcf_margin
            if fcf_margin < cfg.min_fcf_margin_obs:
                return False, metrics
        else:
            return False, metrics

        # Gate 6: FCF consistency (positive years out of 5)
        fcf_list = []
        for _, r in annual_cf.head(5).iterrows():
            o = _sf(r.get("n_cashflow_act"))
            c = _sf(r.get("c_pay_acq_const_fiolta"))
            if o is not None and c is not None:
                fcf_list.append(o - abs(c))

        if fcf_list:
            positive_years = sum(1 for f in fcf_list if f > 0)
            metrics["fcf_positive_years"] = positive_years
            if positive_years < cfg.min_fcf_positive_years_obs:
                return False, metrics

        return True, metrics

    # ---- Tier 2: Factor 2 penetration return ----

    def _extract_factor2_metrics(self, ts_code: str, total_mv_wan: float
                                 ) -> dict[str, Any]:
        """Extract Factor 2 metrics: payout ratio M, penetration return R, threshold II.

        R = AA × M / 市值, where AA = 真实可支配现金结余 ≈ OCF + V1 - V_deduct - |Capex|.

        Args:
            ts_code: Stock code.
            total_mv_wan: Total market value in 万元.

        Returns:
            Dict with keys: AA, M, R, II, Rf, R_vs_II (pass/marginal/fail/below_rf).
        """
        result: dict[str, Any] = {}
        mkt_cap = total_mv_wan * 10000 / 1e6  # 百万元

        # Risk-free rate: a configured constant, since the API has no bond curve.
        if self._rf_cache is None:
            self._rf_cache = get_risk_free_rate()[0]

        rf = self._rf_cache
        result["Rf"] = rf

        if rf is not None:
            ii = max(3.5, rf + 2.0)
            result["II"] = ii
        else:
            result["II"] = None

        # Get income, dividend, and cashflow data
        try:
            income_df = self._cached_call("income", ts_code=ts_code,
                                          report_type="1")
            div_df = self._cached_call("dividend", ts_code=ts_code)
        except Exception:
            return result

        try:
            cf_df = self._cached_call("cashflow", ts_code=ts_code)
        except Exception:
            cf_df = pd.DataFrame()

        if income_df.empty:
            return result

        income_df = income_df.sort_values("end_date", ascending=False)
        annual_inc = income_df[income_df["end_date"].str.endswith("1231")]

        # Compute 3yr avg payout ratio M — per-share route (每股分红 ÷ 基本每股收益).
        # The data source has no ``base_share``, so the distributed amount is not
        # observable; dividing two per-share figures from the same period gives the
        # same ratio with the share count cancelled out. See fuyao.derive.payout_ratio.
        payout_ratios = []
        if not div_df.empty and not annual_inc.empty:
            div_df = div_df.sort_values("end_date", ascending=False)
            # One row per ex-dividend event: sum, do not overwrite, or an
            # interim-plus-final payer reads as half its real payout.
            dps_lookup: dict[str, float] = {}
            for _, r in div_df.iterrows():
                y = str(r.get("end_date", ""))[:4]
                cash_div = r.get("cash_div_tax")
                if not y or cash_div is None or not pd.notna(cash_div):
                    continue
                try:
                    dps_lookup[y] = dps_lookup.get(y, 0.0) + float(cash_div)
                except (ValueError, TypeError):
                    pass

            years = [str(r["end_date"])[:4] for _, r in annual_inc.head(3).iterrows()]
            for y in years:
                dps = dps_lookup.get(y)
                for _, r in annual_inc.iterrows():
                    if str(r["end_date"])[:4] == y:
                        ratio = derive.payout_ratio(dps, r.get("basic_eps"))
                        if ratio is not None:
                            payout_ratios.append(ratio)
                        break

        if payout_ratios:
            M = sum(payout_ratios) / len(payout_ratios)
            result["M"] = M
        else:
            result["M"] = None

        # AA = 真实可支配现金结余 (latest 1 year)
        # AA ≈ OCF + V1(资产处置) - V_deduct(补贴等) - |Capex|
        AA = None
        if not cf_df.empty and not annual_inc.empty:
            cf_sorted = cf_df.sort_values("end_date", ascending=False)
            annual_cf = cf_sorted[cf_sorted["end_date"].str.endswith("1231")]
            if not annual_cf.empty:
                latest_year = str(annual_cf.iloc[0]["end_date"])[:4]
                cf_row = annual_cf.iloc[0]

                # Find matching income row for same year
                inc_row = None
                for _, r in annual_inc.iterrows():
                    if str(r["end_date"])[:4] == latest_year:
                        inc_row = r
                        break

                if inc_row is not None:
                    ocf_raw = cf_row.get("n_cashflow_act")
                    ocf = float(ocf_raw) if ocf_raw is not None and pd.notna(ocf_raw) else None
                    capex_raw = cf_row.get("c_pay_acq_const_fiolta")
                    capex = abs(float(capex_raw)) if capex_raw is not None and pd.notna(capex_raw) else 0

                    v1_raw = inc_row.get("asset_disp_income")
                    v1 = float(v1_raw) if v1_raw is not None and pd.notna(v1_raw) else 0
                    noi_raw = inc_row.get("non_oper_income")
                    noi = float(noi_raw) if noi_raw is not None and pd.notna(noi_raw) else 0
                    oi_raw = inc_row.get("oth_income")
                    oi = float(oi_raw) if oi_raw is not None and pd.notna(oi_raw) else 0
                    v_deduct = noi + oi

                    if ocf is not None:
                        AA = (ocf + v1 - v_deduct - capex) / 1e6  # 百万元

        result["AA"] = AA

        # R = AA × M / mkt_cap  (O=0, 无法区分回购用途)
        if AA is not None and result.get("M") is not None and mkt_cap > 0:
            R = AA * (result["M"] / 100) / mkt_cap * 100  # percentage
            result["R"] = R
        else:
            result["R"] = None

        # Classify R vs II
        if result.get("R") is not None and result.get("II") is not None and result.get("Rf") is not None:
            R = result["R"]
            II = result["II"]
            Rf = result["Rf"]
            if R < Rf:
                result["R_vs_II"] = "below_rf"
            elif R < II * 0.5:
                result["R_vs_II"] = "fail"
            elif R < II:
                result["R_vs_II"] = "marginal"
            else:
                result["R_vs_II"] = "pass"
        else:
            result["R_vs_II"] = None

        return result

    # ---- Tier 2: Factor 4 valuation metrics ----

    def _extract_factor4_metrics(self, ts_code: str, close: float,
                                 total_mv_wan: float) -> dict[str, Any]:
        """Extract Factor 4 metrics: EV/EBITDA, cash-adj PE, FCF yield, etc.

        Args:
            ts_code: Stock code.
            close: Current stock price.
            total_mv_wan: Total market value in 万元.
        """
        result: dict[str, Any] = {}
        mkt_cap = total_mv_wan * 10000 / 1e6  # 百万元

        try:
            income_df = self._cached_call("income", ts_code=ts_code,
                                          report_type="1")
            bs_df = self._cached_call("balancesheet", ts_code=ts_code,
                                      report_type="1")
            cf_df = self._cached_call("cashflow", ts_code=ts_code)
        except Exception:
            return result

        def _sf(val):
            if val is None:
                return None
            try:
                f = float(val)
                return None if f != f else f
            except (TypeError, ValueError):
                return None

        # Try pre-computed values from fina_indicator (already cached)
        fi_ebitda = fi_netdebt = fi_fcff = None
        try:
            fi_df = self._cached_call("fina_indicator", ts_code=ts_code)
            if not fi_df.empty:
                fi_sorted = fi_df.sort_values("end_date", ascending=False)
                annual_fi = fi_sorted[fi_sorted["end_date"].str.endswith("1231")]
                if not annual_fi.empty:
                    fi_row = annual_fi.iloc[0]
                    fi_ebitda = _sf(fi_row.get("ebitda"))
                    fi_netdebt = _sf(fi_row.get("netdebt"))
                    fi_fcff = _sf(fi_row.get("fcff"))
        except Exception:
            pass

        # Process income
        if not income_df.empty:
            income_df = income_df.sort_values("end_date", ascending=False)
            annual_inc = income_df[income_df["end_date"].str.endswith("1231")]
            if not annual_inc.empty:
                latest = annual_inc.iloc[0]
                oper_profit = _sf(latest.get("operate_profit"))
                fin_exp = _sf(latest.get("finance_exp"))
                np_parent = _sf(latest.get("n_income_attr_p"))

                rev_raw = _sf(latest.get("revenue"))

                if oper_profit is not None:
                    result["oper_profit"] = oper_profit / 1e6
                if np_parent is not None:
                    result["np_parent"] = np_parent / 1e6
                if rev_raw is not None and rev_raw > 0:
                    result["revenue"] = rev_raw / 1e6  # 百万元

        # Process balance sheet
        if not bs_df.empty:
            bs_df = bs_df.sort_values("end_date", ascending=False)
            annual_bs = bs_df[bs_df["end_date"].str.endswith("1231")]
            if not annual_bs.empty:
                latest = annual_bs.iloc[0]
                cash = (_sf(latest.get("money_cap")) or 0) / 1e6
                trad = (_sf(latest.get("trad_asset")) or 0) / 1e6
                goodwill = (_sf(latest.get("goodwill")) or 0) / 1e6
                ta = (_sf(latest.get("total_assets")) or 0) / 1e6
                equity = (_sf(latest.get("total_hldr_eqy_exc_min_int")) or 0) / 1e6

                ibd = 0.0
                for c in ["st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y"]:
                    v = _sf(latest.get(c))
                    if v:
                        ibd += v / 1e6

                result["cash"] = cash
                result["ibd"] = ibd
                result["goodwill"] = goodwill
                result["total_assets"] = ta

                # Goodwill / total assets
                if ta > 0:
                    result["goodwill_ratio"] = goodwill / ta * 100

                # Net debt / EBITDA (computed after EBITDA)

        # Process cashflow
        fcf_list = []
        if not cf_df.empty:
            cf_df = cf_df.sort_values("end_date", ascending=False)
            annual_cf = cf_df[cf_df["end_date"].str.endswith("1231")]

            if not annual_cf.empty:
                latest = annual_cf.iloc[0]
                ocf = (_sf(latest.get("n_cashflow_act")) or 0) / 1e6
                capex = (_sf(latest.get("c_pay_acq_const_fiolta")) or 0) / 1e6
                da = 0.0
                for c in ["depr_fa_coga_dpba", "amort_intang_assets", "lt_amort_deferred_exp"]:
                    v = _sf(latest.get(c))
                    if v:
                        da += v / 1e6

                result["da"] = da
                result["fcf"] = ocf - capex

                # FCF yield
                if mkt_cap > 0:
                    result["fcf_yield"] = (ocf - capex) / mkt_cap * 100

            # FCF consistency (positive years / total years, up to 5)
            for _, row in annual_cf.head(5).iterrows():
                o = _sf(row.get("n_cashflow_act"))
                c = _sf(row.get("c_pay_acq_const_fiolta"))
                if o is not None and c is not None:
                    fcf_list.append(o - c)

        if fcf_list:
            result["fcf_positive_years"] = sum(1 for f in fcf_list if f > 0)
            result["fcf_total_years"] = len(fcf_list)
            result["fcf_consistency"] = result["fcf_positive_years"] / result["fcf_total_years"]

        # FCF margin = FCF / Revenue * 100 (both in 百万元)
        rev = result.get("revenue")
        fcf_val = result.get("fcf")
        if rev is not None and rev > 0 and fcf_val is not None:
            result["fcf_margin"] = fcf_val / rev * 100

        # Compute composite metrics
        oper_profit = result.get("oper_profit")
        # ``finance_exp`` has no fuyao source, so the column is all ``pd.NA``.
        # Guarding on ``is not None`` let NA through and then divided ``None`` by
        # 1e6; coerce first, guard on the coerced value.
        _fin_exp = _sf(income_df.iloc[0].get("finance_exp")) if not income_df.empty else None
        fin_exp = _fin_exp / 1e6 if _fin_exp is not None else 0
        da = result.get("da", 0)
        cash = result.get("cash", 0)
        ibd = result.get("ibd", 0)
        np_parent = result.get("np_parent")

        # EBITDA: prefer fina_indicator, fallback to manual
        ebitda = None
        if fi_ebitda is not None:
            ebitda = fi_ebitda / 1e6
        elif oper_profit is not None:
            ebitda = oper_profit + (fin_exp or 0) + da

        # Net debt: prefer fina_indicator, fallback to manual
        if fi_netdebt is not None:
            net_debt_m = fi_netdebt / 1e6
        else:
            net_debt_m = ibd - cash

        if ebitda is not None:
            result["ebitda"] = ebitda
            ev = mkt_cap + net_debt_m
            result["ev"] = ev

            if ebitda > 0:
                result["ev_ebitda"] = ev / ebitda
                result["net_debt_ebitda"] = net_debt_m / ebitda

        # FCF: prefer fina_indicator, fallback to manual (already set above)
        if fi_fcff is not None:
            result["fcf"] = fi_fcff / 1e6
            if mkt_cap > 0:
                result["fcf_yield"] = (fi_fcff / 1e6) / mkt_cap * 100

        net_cash = -net_debt_m
        if np_parent is not None and np_parent > 0:
            result["cash_adj_pe"] = (mkt_cap - net_cash) / np_parent

        return result

    # ---- Tier 2: Floor price ----

    def _extract_floor_price(self, ts_code: str, close: float,
                             total_mv_wan: float) -> dict[str, Any]:
        """Extract 5-method floor price and composite baseline.

        Returns dict with baseline methods and premium analysis.
        """
        result: dict[str, Any] = {}
        total_shares = total_mv_wan * 10000 / close if close > 0 else 0  # 股

        try:
            bs_df = self._cached_call("balancesheet", ts_code=ts_code,
                                      report_type="1")
            cf_df = self._cached_call("cashflow", ts_code=ts_code)
            weekly_df = self._cached_call("weekly", ts_code=ts_code)
            div_df = self._cached_call("dividend", ts_code=ts_code)
        except Exception:
            return result

        def _sf(val):
            if val is None:
                return None
            try:
                f = float(val)
                return None if f != f else f
            except (TypeError, ValueError):
                return None

        baselines = []

        # ① Net liquid assets / share
        if not bs_df.empty:
            bs_df = bs_df.sort_values("end_date", ascending=False)
            annual_bs = bs_df[bs_df["end_date"].str.endswith("1231")]
            if not annual_bs.empty and total_shares > 0:
                latest = annual_bs.iloc[0]
                cash = _sf(latest.get("money_cap")) or 0
                trad = _sf(latest.get("trad_asset")) or 0
                ibd = 0.0
                for c in ["st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y"]:
                    v = _sf(latest.get(c))
                    if v:
                        ibd += v
                nla = (cash + trad - ibd) / total_shares
                baselines.append(("net_liquid_assets", nla))

                # ② BVPS
                equity = _sf(latest.get("total_hldr_eqy_exc_min_int")) or 0
                bvps = equity / total_shares
                baselines.append(("bvps", bvps))

        # ③ 10-year low
        if not weekly_df.empty:
            min_close = weekly_df["close"].dropna().min()
            # Empty-after-dropna yields NaN for float dtype but ``pd.NA`` for a
            # nullable one, and ``pd.NA == pd.NA`` is NA — the old self-equality
            # NaN check raised on it. See the note in derived_metrics.
            if pd.notna(min_close):
                baselines.append(("10yr_low", float(min_close)))

        # ④ Dividend implied price
        rf = self._rf_cache
        if not div_df.empty and rf is not None:
            div_df = div_df.sort_values("end_date", ascending=False)
            recent_dps = []
            for _, row in div_df.head(3).iterrows():
                v = _sf(row.get("cash_div_tax"))
                if v is not None:
                    recent_dps.append(v)
            if recent_dps:
                avg_dps = sum(recent_dps) / len(recent_dps)
                discount = max(rf / 100, 0.03)
                implied = avg_dps / discount
                baselines.append(("dividend_implied", implied))

        # ⑤ Pessimistic FCF capitalization
        if not cf_df.empty and rf is not None and rf > 0 and total_shares > 0:
            cf_df = cf_df.sort_values("end_date", ascending=False)
            annual_cf = cf_df[cf_df["end_date"].str.endswith("1231")]
            fcf_list = []
            for _, row in annual_cf.head(5).iterrows():
                o = _sf(row.get("n_cashflow_act"))
                c = _sf(row.get("c_pay_acq_const_fiolta"))
                if o is not None and c is not None:
                    fcf_list.append(o - c)
            if fcf_list and min(fcf_list) > 0:
                min_fcf = min(fcf_list)
                cap_price = min_fcf / (rf / 100) / total_shares
                baselines.append(("pessimistic_fcf", cap_price))

        result["baselines"] = baselines

        # Composite = arithmetic mean of valid methods
        valid_prices = [v for _, v in baselines]
        if valid_prices:
            composite = sum(valid_prices) / len(valid_prices)
            result["composite_baseline"] = composite
            result["premium"] = (close / composite - 1) * 100 if composite > 0 else None
        else:
            result["composite_baseline"] = None
            result["premium"] = None

        return result

    # ---- Tier 2: Analyze single stock ----

    def _resolve_total_mv(self, ts_code: str, circ_mv_wan: float) -> tuple[float, bool]:
        """Return (total_mv_wan, derived) for one Tier 2 candidate.

        Factor 2's R = AA×M/市值, Factor 4's EV and the floor-price per-share
        figures all need **total** market cap and total share count. The
        whole-market snapshot carries only 流通市值, and substituting it would
        overstate R and understate per-share floors for any company with a large
        non-float stake — exactly the state-owned names this screener is aimed at.

        So Tier 2 re-requests ``daily_basic`` for this one code, which triggers the
        adapter's derivation path (three statement calls, cached). If derivation
        fails, 流通市值 is used and ``derived=False`` is returned so the caller can
        mark the row.
        """
        try:
            df = self._cached_call("daily_basic", ts_code=ts_code)
        except Exception:
            return circ_mv_wan, False
        if df.empty or "total_mv" not in df.columns:
            return circ_mv_wan, False
        value = pd.to_numeric(df.iloc[0].get("total_mv"), errors="coerce")
        if value is None or value != value or value <= 0:  # NaN / non-positive
            return circ_mv_wan, False
        return float(value), True

    def _analyze_single_stock(self, row: pd.Series) -> dict[str, Any] | None:
        """Run full Tier 2 analysis on a single stock.

        Returns dict of all metrics, or None if vetoed.
        """
        ts_code = row["ts_code"]
        channel = row.get("channel", "main")
        # ``or 0`` does not neutralise a missing number: ``pd.to_numeric`` maps
        # ``pd.NA`` to float NaN, and NaN is *truthy*, so ``nan or 0`` is nan and
        # the nan propagates into every downstream ratio. Guard on ``pd.notna``.
        _close = pd.to_numeric(row.get("close"), errors="coerce")
        close = float(_close) if pd.notna(_close) else 0.0
        _circ = pd.to_numeric(row.get("circ_mv"), errors="coerce")
        circ_mv_wan = float(_circ) if pd.notna(_circ) else 0.0
        total_mv_wan, mv_derived = self._resolve_total_mv(ts_code, circ_mv_wan)

        result = {
            "ts_code": ts_code,
            "name": row.get("name", ""),
            "industry": row.get("industry", ""),
            "channel": channel,
            "close": close,
            "total_mv": total_mv_wan,
            "circ_mv": circ_mv_wan,
            "total_mv_derived": mv_derived,
            "pe_ttm": row.get("pe_ttm"),
            "pb": row.get("pb"),
            "dv_ttm": None,
        }

        # Step 1: Hard vetoes (no longer evaluable — see _check_hard_vetoes)
        passed, reason = self._check_hard_vetoes(ts_code)
        if not passed:
            result["veto"] = reason
            self._clear_stock_cache(ts_code)
            return None

        # Step 1b: Dividend gate, moved down from Tier 1. Main channel only —
        # the observation channel never carried a dividend requirement.
        if channel == "main":
            dv_passed, dv_metrics = self._check_dividend(ts_code, close)
            result.update(dv_metrics)
            if not dv_passed:
                result["veto"] = "no_dividend"
                self._clear_stock_cache(ts_code)
                return None

        # Step 2: Financial quality
        fq_passed, fq_metrics = self._check_financial_quality(ts_code, channel)
        result.update(fq_metrics)
        if not fq_passed:
            result["veto"] = "financial_quality"
            self._clear_stock_cache(ts_code)
            return None

        # Step 3: Factor 2 (penetration return)
        f2 = self._extract_factor2_metrics(ts_code, total_mv_wan)
        result["M"] = f2.get("M")
        result["R"] = f2.get("R")
        result["II"] = f2.get("II")
        result["Rf"] = f2.get("Rf")
        result["R_vs_II"] = f2.get("R_vs_II")

        # Step 4: Factor 4 (valuation)
        f4 = self._extract_factor4_metrics(ts_code, close, total_mv_wan)
        result["ev_ebitda"] = f4.get("ev_ebitda")
        result["cash_adj_pe"] = f4.get("cash_adj_pe")
        result["fcf_yield"] = f4.get("fcf_yield")
        result["net_debt_ebitda"] = f4.get("net_debt_ebitda")
        result["goodwill_ratio"] = f4.get("goodwill_ratio")
        result["fcf_consistency"] = f4.get("fcf_consistency")
        result["fcf_margin"] = f4.get("fcf_margin")

        # Step 5: Floor price
        fp = self._extract_floor_price(ts_code, close, total_mv_wan)
        result["floor_baseline"] = fp.get("composite_baseline")
        result["floor_premium"] = fp.get("premium")

        self._clear_stock_cache(ts_code)
        return result

    # ---- Scoring ----

    def _compute_rankings(self, df: pd.DataFrame) -> pd.DataFrame:
        """Compute composite score based on percentile rankings across 5 dimensions."""
        if df.empty:
            return df

        cfg = self.config
        df = df.copy()

        # Percentile rank for each dimension
        # Higher is better: ROE, FCF yield, penetration R
        for col in ["roe_waa", "fcf_yield", "R"]:
            if col in df.columns:
                df[f"{col}_pctile"] = df[col].rank(pct=True, na_option="bottom")
            else:
                df[f"{col}_pctile"] = 0.0

        # Lower is better: EV/EBITDA, floor premium
        for col in ["ev_ebitda", "floor_premium"]:
            if col in df.columns:
                df[f"{col}_pctile"] = 1.0 - df[col].rank(pct=True, na_option="top")
            else:
                df[f"{col}_pctile"] = 0.0

        # Composite score
        df["composite_score"] = (
            cfg.weight_roe * df["roe_waa_pctile"] +
            cfg.weight_fcf_yield * df["fcf_yield_pctile"] +
            cfg.weight_penetration_r * df["R_pctile"] +
            cfg.weight_ev_ebitda * df["ev_ebitda_pctile"] +
            cfg.weight_floor_premium * df["floor_premium_pctile"]
        )

        df = df.sort_values("composite_score", ascending=False)
        return df

    # ---- Pipeline ----

    def run(self, tier1_only: bool = False, tier2_limit: int | None = None,
            progress_callback=None) -> pd.DataFrame:
        """Run full screening pipeline.

        Args:
            tier1_only: If True, stop after Tier 1 (no deep analysis).
            tier2_limit: Override tier2_max_stocks for testing.
            progress_callback: Optional callable(current, total, ts_code) for progress.

        Returns:
            DataFrame with screening results.
        """
        # Tier 1
        print("=== Tier 1: Bulk screening ===")
        bulk_df = self._tier1_bulk_data()
        print(f"  Universe: {len(bulk_df)} stocks")
        excluded = set(self.config.exclude_industries)
        if self.config.include_bank:
            excluded.discard("银行")
        if excluded:
            print(f"  Excluded industries: {'、'.join(sorted(excluded))}")

        filtered = self._tier1_filter(bulk_df)
        print(f"  After filters: {len(filtered)} stocks "
              f"(main: {len(filtered[filtered['channel']=='main'])}, "
              f"observation: {len(filtered[filtered['channel']=='observation'])})")

        ranked = self._tier1_rank_and_cut(filtered)
        print(f"  After rank & cut: {len(ranked)} stocks")

        if tier1_only:
            return ranked

        # Tier 2
        if tier2_limit is not None:
            ranked = ranked.head(tier2_limit)

        total = len(ranked)
        print(f"\n=== Tier 2: Deep analysis ({total} stocks) ===")

        results = []
        vetoed = {"pledge": 0, "audit": 0, "financial_quality": 0}

        for i, (_, row) in enumerate(ranked.iterrows()):
            ts_code = row["ts_code"]
            if progress_callback:
                progress_callback(i + 1, total, ts_code)
            else:
                print(f"  [{i+1}/{total}] {ts_code} {row.get('name', '')}...", end="")

            stock_result = self._analyze_single_stock(row)

            if stock_result is None:
                print(" VETOED")
            else:
                results.append(stock_result)
                print(" OK")

        if not results:
            return pd.DataFrame()

        result_df = pd.DataFrame(results)

        # Compute rankings
        result_df = self._compute_rankings(result_df)

        print(f"\n=== Results: {len(result_df)} stocks passed ===")
        return result_df

    # ---- Export ----

    def export_csv(self, df: pd.DataFrame, path: str) -> None:
        """Export results to CSV."""
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        df.to_csv(path, index=False, encoding="utf-8-sig")
        print(f"Exported to {path}")

    def export_html(self, df: pd.DataFrame, path: str) -> None:
        """Export styled HTML report."""
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

        # Select display columns. ``circ_mv`` is shown because it, not total_mv,
        # is what the Tier 1 size gate now filters on; ``dv_ttm`` is populated in
        # Tier 2 by _check_dividend and stays empty for observation-channel rows.
        display_cols = [c for c in [
            "ts_code", "name", "industry", "close", "circ_mv", "pe_ttm", "pb",
            "dv_ttm", "roe_waa", "gross_margin", "fcf_yield", "fcf_margin", "R",
            "ev_ebitda", "floor_premium", "composite_score"
        ] if c in df.columns]

        display_df = df[display_cols].copy()

        html = display_df.to_html(index=False, float_format="%.2f",
                                  classes="screener-table")

        full_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>龟龟选股器 Results</title>
<style>
body {{ font-family: -apple-system, sans-serif; margin: 20px; }}
.screener-table {{ border-collapse: collapse; width: 100%; }}
.screener-table th {{ background: #2c3e50; color: white; padding: 8px 12px; text-align: left; }}
.screener-table td {{ border-bottom: 1px solid #ddd; padding: 6px 12px; }}
.screener-table tr:hover {{ background: #f5f5f5; }}
</style>
</head>
<body>
<h1>龟龟选股器 — 筛选结果</h1>
<p>生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 共 {len(df)} 只股票</p>
{html}
</body>
</html>"""

        with open(path, "w", encoding="utf-8") as f:
            f.write(full_html)
        print(f"Exported to {path}")


# ============================================================
# CLI
# ============================================================


def main():
    parser = argparse.ArgumentParser(description="龟龟选股器 (Turtle Screener)")
    parser.add_argument("--tier1-only", action="store_true",
                        help="Only run Tier 1 (bulk screening, ~5s)")
    parser.add_argument("--tier2-limit", type=int, default=None,
                        help="Limit number of stocks for Tier 2 (default: 200)")
    parser.add_argument("--min-roe", type=float, default=None,
                        help="Override minimum ROE threshold (%%)")
    parser.add_argument("--max-pe", type=float, default=None,
                        help="Override maximum PE threshold")
    parser.add_argument("--min-gross-margin", type=float, default=None,
                        help="Override minimum gross margin (%%)")
    parser.add_argument("--exclude-industries", type=str, default=None,
                        help="Comma-separated industries to exclude "
                             "(default: 银行,保险,证券). Pass \"\" to disable.")
    parser.add_argument("--include-bank", action="store_true",
                        help="Keep 银行 stocks (overrides the default exclusion)")
    parser.add_argument("--csv", type=str, default=None,
                        help="Export results to CSV file")
    parser.add_argument("--html", type=str, default=None,
                        help="Export results to HTML file")
    parser.add_argument("--output", type=str, default=None,
                        help="Output directory (default: output/)")
    parser.add_argument("--cache-refresh", action="store_true",
                        help="Force refresh all cached data")
    parser.add_argument("--cache-tier2-refresh", action="store_true",
                        help="Clear Tier 2 per-stock disk cache (keep Tier 1)")

    args = parser.parse_args()

    # Build config with overrides
    overrides = {}
    if args.min_roe is not None:
        overrides["min_roe"] = args.min_roe
    if args.max_pe is not None:
        overrides["max_pe"] = args.max_pe
    if args.min_gross_margin is not None:
        overrides["min_gross_margin"] = args.min_gross_margin
    if args.exclude_industries is not None:
        overrides["exclude_industries"] = tuple(
            s.strip() for s in args.exclude_industries.split(",") if s.strip()
        )
    if args.include_bank:
        overrides["include_bank"] = True

    config = ScreenerConfig.from_dict(overrides) if overrides else ScreenerConfig()

    screener = TushareScreener(config=config)

    if args.cache_refresh:
        screener.cache.clear()
    elif args.cache_tier2_refresh:
        screener.cache.invalidate_prefix("tier2_")
        screener.cache.invalidate_prefix("global_")

    # Run.
    #
    # The ``try`` covers the *import only*. It used to wrap the whole
    # ``screener.run(...)`` call with an ``except ImportError`` fallback that ran
    # it a second time, so an ImportError raised anywhere deep inside a screening
    # run (a missing optional dependency in the cache layer, say) silently
    # restarted the entire whole-market sweep instead of surfacing.
    try:
        from tqdm import tqdm
    except ImportError:
        tqdm = None

    pbar = None

    def _progress(current, total, ts_code):
        """Open the Tier-2 bar on first use, then track it.

        Created lazily rather than before ``run()``: the bar used to be opened
        up-front and closed afterwards, so its elapsed clock covered the whole
        Tier-1 sweep as well. With ``--tier1-only`` the callback never fires at
        all, and the bar printed ``Tier 2: 0it [00:52, ?it/s]`` — 52 seconds of
        Tier-1 whole-market work, mislabelled as a Tier 2 that had stalled at zero.
        It reads as a hang and it is not one.
        """
        nonlocal pbar
        if pbar is None:
            pbar = tqdm(total=total, desc="Tier 2")
        pbar.total = total
        pbar.n = current
        pbar.set_postfix(stock=ts_code)
        pbar.refresh()

    result = screener.run(
        tier1_only=args.tier1_only,
        tier2_limit=args.tier2_limit,
        progress_callback=None if (args.tier1_only or tqdm is None) else _progress,
    )
    if pbar is not None:
        pbar.close()

    if result.empty:
        print("No results.")
        return

    # Display top results
    display_cols = [c for c in [
        "ts_code", "name", "industry", "composite_score", "roe_waa",
        "fcf_yield", "fcf_margin", "R", "ev_ebitda", "floor_premium"
    ] if c in result.columns]
    print("\n" + result[display_cols].head(20).to_string(index=False))

    # Export
    output_dir = args.output or "output"
    if args.csv:
        screener.export_csv(result, args.csv)
    if args.html:
        screener.export_html(result, args.html)

    # Default export
    if not args.csv and not args.html and not args.tier1_only:
        csv_path = os.path.join(output_dir, "screener_results.csv")
        screener.export_csv(result, csv_path)


if __name__ == "__main__":
    main()
