"""Unit tests for the fuyao provider — the Tushare replacement seam.

These tests run entirely against a fake transport. That is deliberate: the things
most likely to break the migration are *shape* errors, not network errors —
a date converted through UTC instead of China time, volume left in 股 instead of
手, a frame sorted oldest-first, a negative PE surviving into a "cheap stocks"
filter. All of those are observable without touching the network, and all of them
would otherwise produce a plausible-looking report containing wrong numbers.

Live-API behaviour is covered separately by ``scripts/fuyao_selfcheck.py``, which
needs a real key and is not part of the pytest run.
"""

import math
import types

import pandas as pd
import pytest

from fuyao import mapping
from fuyao import client as client_mod
from fuyao.convert import (
    ms_to_yyyymmdd,
    nan_if_non_positive,
    to_float,
    yyyymmdd_to_ms,
)
from fuyao.errors import FuyaoAuthError
from fuyao.provider import FuyaoProvider

# Millisecond timestamps for Asia/Shanghai midnight, hardcoded rather than
# generated with the converter under test — otherwise the timezone assertion
# would be tautological.
MS = {
    "20221231": 1672416000000,
    "20231231": 1703952000000,
    "20241231": 1735574400000,
    "20250630": 1751212800000,
    "20240701": 1719763200000,  # Monday, ISO week 27
    "20240702": 1719849600000,  # Tuesday, week 27
    "20240703": 1719936000000,  # Wednesday, week 27
    "20240708": 1720368000000,  # Monday, week 28
    "20240709": 1720454400000,  # Tuesday, week 28
    "20250515": 1747238400000,
    "20241015": 1728921600000,
}

class FakeTransport:
    """Stands in for ``FuyaoClient``: canned payloads plus a call log.

    The call log is what lets the tests assert *request* correctness — that
    ``limit`` and ``start``/``end`` are never sent together (upstream 1004), that
    the calendar is fetched once, that batching respects the 100-code ceiling.
    """

    def __init__(self, payloads=None):
        self.payloads = payloads or {}
        self.calls = []
        self.request_count = 0

    def get(self, path, params=None, missing_ok=True):
        self.calls.append((path, dict(params or {})))
        self.request_count += 1
        value = self.payloads.get(path, {})
        return value(params or {}) if callable(value) else value


def provider(payloads=None):
    return FuyaoProvider(client=FakeTransport(payloads or {}),
                         cache_dir="/tmp/fuyao-test-cache")


def income_payload(periods=("20241231", "20231231", "20221231")):
    return {
        "timestamp": MS["20241231"],
        "item": [
            {
                "thscode": "600887.SH",
                "ticker": "600887",
                "period": "annual",
                "period_end_ms": MS[p],
                "report_date_ms": MS[p],
                "fiscal_year": int(p[:4]),
                "currency": "CNY",
                "basic_eps": 1.5,
                "operating_income": 120_000_000_000.0,
                "operating_costs": 80_000_000_000.0,
                "operating_profit": 12_000_000_000.0,
                "profit_total": 12_500_000_000.0,
                "net_profit": 10_500_000_000.0,
                "parent_holder_net_profit": 10_000_000_000.0,
                "income_tax_expense": 2_000_000_000.0,
                "interest_expenses": 900_000_000.0,
                "manage_fee": 4_000_000_000.0,
                "sales_fee": 20_000_000_000.0,
                "research_and_development_expenses": 800_000_000.0,
            }
            for p in periods
        ],
    }

class TestConversions:
    def test_ms_converts_in_china_time_not_utc(self):
        """The single highest-consequence conversion in the migration.

        ``2024-12-31 00:00 +08:00`` is ``2024-12-30 16:00 UTC``. Converting via UTC
        yields ``20241230``, which fails ``end_date.str.endswith("1231")`` and makes
        every annual report look like a non-annual period.
        """
        assert ms_to_yyyymmdd(MS["20241231"]) == "20241231"
        assert ms_to_yyyymmdd(MS["20250630"]) == "20250630"

    def test_dates_are_eight_char_strings(self):
        """Downstream slices dates positionally (``str[4:6]``, ``str[:4]``)."""
        value = ms_to_yyyymmdd(MS["20240701"])
        assert isinstance(value, str)
        assert len(value) == 8
        assert value[4:6] == "07"

    def test_missing_timestamp_stays_missing(self):
        assert ms_to_yyyymmdd(None) is None
        assert ms_to_yyyymmdd("") is None

    def test_end_of_day_bound_includes_the_day(self):
        """An inclusive ``end`` must not drop that day's bar."""
        start = yyyymmdd_to_ms("20241231")
        end = yyyymmdd_to_ms("20241231", end_of_day=True)
        assert start == MS["20241231"]
        assert end - start == 86_399_999

    def test_dashed_dates_accepted(self):
        assert yyyymmdd_to_ms("2024-12-31") == MS["20241231"]

    def test_missing_values_never_become_zero(self):
        """Zero-filling a financial series changes every ratio built on it."""
        for absent in (None, "", "null", "--", "-", "nan", "abc"):
            assert to_float(absent) is None
        assert to_float("1,234.5") == 1234.5
        assert to_float("0") == 0.0  # a real zero is preserved

    def test_non_positive_pe_becomes_nan(self):
        """Loss-makers must not pass a "PE below threshold" filter."""
        assert math.isnan(nan_if_non_positive(-12.0))
        assert math.isnan(nan_if_non_positive(0))
        assert math.isnan(nan_if_non_positive(None))
        assert nan_if_non_positive("18.5") == 18.5

class TestUnsupportedApis:
    @pytest.mark.parametrize("api_name", sorted([
        "fina_audit", "pledge_stat", "repurchase",
        "top10_holders", "fina_mainbz", "yc_cb",
    ]))
    def test_returns_empty_frame_with_expected_columns(self, api_name):
        """``.empty`` is True so consumers take the placeholder branch, but
        ``df["col"]`` still works so nothing raises ``KeyError`` on the way there."""
        prov = provider()
        df = prov.safe_call(api_name, ts_code="600887.SH")
        assert df.empty
        for column in mapping.EXPECTED_COLUMNS[api_name]:
            assert column in df.columns

    def test_no_request_is_issued(self):
        prov = provider()
        prov.safe_call("pledge_stat", ts_code="600887.SH")
        assert prov.client.calls == []

    def test_unknown_api_degrades_instead_of_raising(self):
        prov = provider()
        df = prov.safe_call("moneyflow", ts_code="600887.SH",
                            fields="ts_code,buy_lg_amount")
        assert df.empty
        assert list(df.columns) == ["ts_code", "buy_lg_amount"]

    def test_requested_column_is_materialised(self):
        """``--extra-fields`` accepts any Tushare column name; an absent one must
        surface as NA, not as a ``KeyError`` two files away."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("income", ts_code="600887.SH",
                            fields="ts_code,end_date,ebit,undist_profit")
        assert "ebit" in df.columns
        assert "undist_profit" in df.columns
        assert df["ebit"].isna().all()

    def test_vip_api_names_route_to_the_same_adapter(self):
        """The old client auto-upgraded to ``income_vip``; call sites still may."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("income_vip", ts_code="600887.SH")
        assert not df.empty
        assert list(df["end_date"]) == ["20241231", "20231231", "20221231"]

class TestStatements:
    def test_rows_are_newest_first(self):
        """A dozen sites take ``.iloc[0]`` as "the latest period", and ``_cagr``
        documents its input as ``[latest, ..., oldest]`` — a reversed frame inverts
        every growth rate silently instead of raising."""
        prov = provider({mapping.PATH_INCOME: income_payload(
            ("20221231", "20241231", "20231231"))})
        df = prov.safe_call("income", ts_code="600887.SH")
        assert list(df["end_date"]) == ["20241231", "20231231", "20221231"]

    def test_interest_expense_is_not_passed_off_as_finance_expense(self):
        """财务费用 nets interest income and FX against interest expense. Mapping
        利息支出 onto ``fin_exp`` would feed a wrong cost of debt into the WACC."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("income", ts_code="600887.SH")
        assert df["interest_exp"].iloc[0] == 900_000_000.0
        assert df["fin_exp"].isna().all()

    def test_report_type_marked_consolidated(self):
        prov = provider({mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("income", ts_code="600887.SH")
        assert set(df["report_type"]) == {"1"}

    def test_parent_company_statements_are_unavailable(self):
        """§3P/§4P 母公司单体报表 have no endpoint; asking must not silently return
        the consolidated numbers under a parent-company label."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("income", ts_code="600887.SH", report_type="6")
        assert df.empty
        assert prov.client.calls == []

    def test_limit_and_window_are_never_sent_together(self):
        """Upstream returns 1004 when ``limit`` is mixed with ``start``/``end``."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        prov.safe_call("income", ts_code="600887.SH",
                       start_date="20200101", end_date="20241231", limit=20)
        for _, params in prov.client.calls:
            assert not ("limit" in params and "start" in params)
            assert "start" in params and "end" in params

    def test_both_frequencies_are_requested_and_merged(self):
        """The contract does not say whether ``quarterly`` includes the annual
        period, so both are asked for and de-duplicated by period."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("income", ts_code="600887.SH")
        freqs = [p.get("period") for _, p in prov.client.calls]
        assert freqs == ["annual", "quarterly"]
        assert len(df) == 3  # 3 periods, not 6

    def test_single_period_request_asks_for_one_frequency(self):
        prov = provider({mapping.PATH_INCOME: income_payload(("20241231",))})
        prov.safe_call("income", ts_code="600887.SH", period="20241231")
        assert [p.get("period") for _, p in prov.client.calls] == ["annual"]

def balance_payload():
    return {
        "timestamp": MS["20241231"],
        "item": [{
            "thscode": "600887.SH",
            "period_end_ms": MS["20241231"],
            "report_date_ms": MS["20241231"],
            "total_current_assets": 60_000_000_000.0,
            "non_current_nets_total": 40_000_000_000.0,
            "assets_total": 100_000_000_000.0,
            "total_debt": 55_000_000_000.0,
            "holder_equity_total": 45_000_000_000.0,
            "cash": 12_000_000_000.0,
            "accounts_receivable": 3_000_000_000.0,
        }],
    }


class TestBalanceSheet:
    def test_absent_line_items_are_present_but_na(self):
        """27 of 34 requested fields have no fuyao counterpart. They must exist as
        NA columns so ``df["goodwill"]`` renders 「-」 instead of aborting a section."""
        prov = provider({mapping.PATH_BALANCE: balance_payload()})
        df = prov.safe_call("balancesheet", ts_code="600887.SH")
        for absent in ("goodwill", "st_borr", "lt_borr", "bond_payable",
                       "non_cur_liab_due_1y", "inventories", "total_cur_liab",
                       "minority_int"):
            assert absent in df.columns
            assert df[absent].isna().all()

    def test_equity_maps_to_inclusive_and_approximates_parent(self):
        """fuyao's 股东权益合计 includes minority interest; Tushare's
        ``total_hldr_eqy_exc_min_int`` excludes it and ``minority_int`` is not
        disclosed, so the two cannot be separated."""
        prov = provider({mapping.PATH_BALANCE: balance_payload()})
        df = prov.safe_call("balancesheet", ts_code="600887.SH")
        assert df["total_hldr_eqy_inc_min_int"].iloc[0] == 45_000_000_000.0
        assert df["total_hldr_eqy_exc_min_int"].iloc[0] == 45_000_000_000.0

    def test_statement_values_stay_in_yuan(self):
        """Both sides report 元 — a stray unit factor here would rescale the whole
        balance sheet."""
        prov = provider({mapping.PATH_BALANCE: balance_payload()})
        df = prov.safe_call("balancesheet", ts_code="600887.SH")
        assert df["total_assets"].iloc[0] == 100_000_000_000.0

_BARS = [
    # date,        open, high,  low,  close, volume(股),  turnover(元)
    ("20240701", 10.0, 11.0, 9.5, 10.5, 1_000_000, 10_000_000),
    ("20240702", 10.5, 12.0, 10.4, 11.8, 2_000_000, 23_000_000),
    ("20240703", 11.8, 12.5, 11.0, 12.0, 1_500_000, 18_000_000),
    ("20240708", 12.0, 13.0, 11.9, 12.9, 3_000_000, 37_000_000),
    ("20240709", 12.9, 13.5, 12.5, 13.2, 2_500_000, 32_000_000),
]


def historical_payload(page=3):
    """Paged like the real endpoint: no documented page size, only ``offset``."""
    def _respond(params):
        offset = int(params.get("offset") or 0)
        window = _BARS[offset:offset + page]
        return {"timestamp": MS["20240709"], "item": [{
            "date_ms": MS[d], "open_price": o, "high_price": h,
            "low_price": l, "close_price": c, "volume": v, "turnover": t,
        } for d, o, h, l, c, v, t in window]}
    return _respond


class TestDailyBars:
    def test_volume_and_amount_are_converted_to_tushare_units(self):
        """fuyao: 股 and 元. Tushare: 手 and 千元. Six sites average ``vol`` to size a
        position against typical turnover, so a 100× slip mis-scales every check."""
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        df = prov.safe_call("daily", ts_code="600887.SH",
                            start_date="20240701", end_date="20240709")
        row = df[df["trade_date"] == "20240701"].iloc[0]
        assert row["vol"] == 10_000.0
        assert row["amount"] == 10_000.0

    def test_paging_collects_every_bar_without_duplicates(self):
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        df = prov.safe_call("daily", ts_code="600887.SH",
                            start_date="20240701", end_date="20240709")
        assert len(df) == 5
        assert df["trade_date"].is_unique

    def test_newest_bar_first(self):
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        df = prov.safe_call("daily", ts_code="600887.SH")
        assert df["trade_date"].iloc[0] == "20240709"

    def test_previous_close_is_computed_not_invented(self):
        """The endpoint returns no previous close, so the oldest bar has none —
        which must stay missing rather than become zero."""
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        df = prov.safe_call("daily", ts_code="600887.SH").set_index("trade_date")
        assert pd.isna(df.loc["20240701", "pre_close"])
        assert df.loc["20240702", "pre_close"] == 10.5
        assert round(df.loc["20240702", "pct_chg"], 4) == round(
            (11.8 - 10.5) / 10.5 * 100, 4)

    def test_window_wider_than_ten_years_is_clamped(self):
        """Upstream rejects a >10-year window with 1003 rather than truncating."""
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        prov.safe_call("daily", ts_code="600887.SH",
                       start_date="19990101", end_date="20240709")
        _, params = prov.client.calls[0]
        assert params["end"] - params["start"] <= int((365 * 10 + 2) * 86_400_000)

    def test_non_ashare_codes_are_refused(self):
        """HK/US are out of scope for this build; a ``.HK`` code must not silently
        be sent upstream as if it were an A-share."""
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        assert prov.safe_call("daily", ts_code="00700.HK").empty
        assert prov.client.calls == []

class TestWeeklyResample:
    """``interval`` upstream only accepts ``1d``, so §11 十年周线行情 is built locally."""

    def _weekly(self):
        prov = provider({mapping.PATH_PRICE_HISTORICAL: historical_payload()})
        return prov.safe_call("weekly", ts_code="600887.SH",
                              start_date="20240701", end_date="20240709")

    def test_groups_by_iso_week(self):
        df = self._weekly()
        assert len(df) == 2

    def test_trade_date_is_the_last_actual_trading_day(self):
        """Tushare's convention, and the one that survives holidays — a week whose
        Friday is a holiday still ends on its real last session."""
        assert list(self._weekly()["trade_date"]) == ["20240709", "20240703"]

    def test_ohlc_aggregation(self):
        week = self._weekly().set_index("trade_date").loc["20240703"]
        assert week["open"] == 10.0    # first session's open
        assert week["high"] == 12.5    # max across the week
        assert week["low"] == 9.5      # min across the week
        assert week["close"] == 12.0   # last session's close

    def test_volume_sums_in_converted_units(self):
        week = self._weekly().set_index("trade_date").loc["20240703"]
        assert week["vol"] == 45_000.0          # (1.0+2.0+1.5)M 股 ÷ 100
        assert week["amount"] == 51_000.0       # (10+23+18)M 元 ÷ 1000

    def test_week_over_week_change(self):
        week = self._weekly().set_index("trade_date").loc["20240709"]
        assert week["pre_close"] == 12.0
        assert round(week["pct_chg"], 6) == 10.0

def cashflow_payload():
    return {"item": [{
        "thscode": "600887.SH",
        "period_end_ms": MS["20241231"],
        "report_date_ms": MS["20241231"],
        "act_cash_flow_net": 13_333_400_000.0,
        "invest_cash_flow_net": -5_000_000_000.0,
        "financing_cash_flow_net": -2_000_000_000.0,
        "cash_equivalents_net_addition": 6_333_400_000.0,
        "pay_fixed_assets_etc_cash": 4_000_000_000.0,
        "pay_dividends_profits_interest_cash": 3_000_000_000.0,
    }]}


def calendar_payload():
    return {"item": [
        {"date_ms": MS["20240701"], "date": "20240701"},
        {"date_ms": MS["20240702"], "date": "20240702"},
        {"date_ms": MS["20240703"], "date": "20240703"},
        {"date_ms": MS["20240708"], "date": "20240708"},
        {"date_ms": MS["20240709"], "date": "20240709"},
    ]}


def basic_payloads(pe_ttm=18.5, pb_mrq=4.44):
    return {
        mapping.PATH_PRICE_SNAPSHOT: {"total": 1, "item": [{
            "thscode": "600887.SH", "ticker": "600887", "last_price": 30.0,
            "prev_price": 29.5, "volume": 5_000_000, "turnover": 150_000_000,
        }]},
        mapping.PATH_VALUATIONS: {"item": [{
            "thscode": "600887.SH", "ticker": "600887", "name": "伊利股份",
            "pe_ttm": pe_ttm, "pe_mrq": 19.0, "pb_mrq": pb_mrq,
            "ps_ttm": 1.8, "pcf_ttm": 12.0,
        }]},
        mapping.PATH_AUCTION_SNAPSHOT: {"item": [{
            "thscode": "600887.SH", "float_market_cap": 150_000_000_000.0,
        }]},
        mapping.PATH_CALENDAR: calendar_payload(),
        mapping.PATH_INCOME: income_payload(),
        mapping.PATH_BALANCE: balance_payload(),
        mapping.PATH_CASHFLOW: cashflow_payload(),
    }


class TestDailyBasicSingle:
    """Share count and market cap appear nowhere in the fuyao API, so they are
    reconstructed from EPS. ``total_mv`` is read at 29 sites."""

    def _row(self, **over):
        prov = provider(basic_payloads(**over))
        df = prov.safe_call("daily_basic", ts_code="600887.SH",
                            trade_date="20240709")
        assert len(df) == 1
        return df.iloc[0]

    def test_total_share_derived_from_eps(self):
        # 归母净利润 100亿 ÷ 基本每股收益 1.5 = 66.67亿股, reported in 万股
        assert round(self._row()["total_share"], 0) == 666_667

    def test_total_mv_in_wan_yuan(self):
        # 30元 × 66.67亿股 = 2000亿元 → 20,000,000 万元
        assert round(self._row()["total_mv"], -2) == 20_000_000

    def test_bps_derived(self):
        # 450亿权益 ÷ 66.67亿股 = 6.75 元/股
        assert round(self._row()["bps"], 2) == 6.75

    def test_circ_mv_comes_from_the_auction_snapshot(self):
        """The only market-cap figure the API exposes is 流通市值 in the auction feed."""
        assert round(self._row()["circ_mv"], -2) == 15_000_000

    def test_unavailable_ratios_are_missing_not_zero(self):
        row = self._row()
        assert pd.isna(row["dv_ttm"])
        assert pd.isna(row["turnover_rate"])

def bulk_payloads():
    payloads = basic_payloads()
    payloads[mapping.PATH_PRICE_SNAPSHOT] = {"total": 2, "item": [
        {"thscode": "600887.SH", "ticker": "600887", "last_price": 30.0,
         "volume": 5_000_000, "turnover": 150_000_000},
        {"thscode": "300750.SZ", "ticker": "300750", "last_price": 200.0,
         "volume": 1_000_000, "turnover": 200_000_000},
    ]}
    payloads[mapping.PATH_VALUATIONS] = {"item": [
        {"thscode": "600887.SH", "pe_ttm": 18.5, "pb_mrq": 4.44, "ps_ttm": 1.8},
        # a loss-maker: the docs state multiples "may be negative, reflecting losses"
        {"thscode": "300750.SZ", "pe_ttm": -12.0, "pb_mrq": 2.1, "ps_ttm": 3.0},
    ]}
    payloads[mapping.PATH_AUCTION_SNAPSHOT] = {"item": [
        {"thscode": "600887.SH", "float_market_cap": 150_000_000_000.0},
        {"thscode": "300750.SZ", "float_market_cap": 800_000_000_000.0},
    ]}
    return payloads


class TestDailyBasicBulk:
    def _frame(self):
        prov = provider(bulk_payloads())
        return prov.safe_call("daily_basic", trade_date="20240709",
                              fields="ts_code,trade_date,close,pe_ttm,pb,"
                                     "total_mv,circ_mv,dv_ttm,turnover_rate")

    def test_one_row_per_stock(self):
        """``_tier1_bulk_data`` inner-joins the directory against this frame on
        ``ts_code``, so a duplicate or missing row silently drops candidates."""
        df = self._frame()
        assert len(df) == 2
        assert df["ts_code"].is_unique

    def test_loss_maker_pe_is_nan_not_negative(self):
        """Left negative, a loss-making stock passes a "PE below threshold" filter
        *and* sorts to the very top, because negative is smaller than any positive
        PE. That is a wrong answer produced silently."""
        df = self._frame().set_index("ts_code")
        assert math.isnan(df.loc["300750.SZ", "pe_ttm"])
        assert df.loc["600887.SH", "pe_ttm"] == 18.5

    def test_total_mv_is_absent_rather_than_substituted(self):
        """Deriving share counts market-wide would need ~5000 statement calls, so
        ``total_mv`` is left missing. Filling it with 流通市值 would silently change
        the definition of every market-cap filter."""
        df = self._frame()
        assert df["total_mv"].isna().all()
        assert df["circ_mv"].notna().all()

    def test_no_statement_calls_are_made(self):
        prov = provider(bulk_payloads())
        prov.safe_call("daily_basic", trade_date="20240709")
        paths = [path for path, _ in prov.client.calls]
        assert mapping.PATH_INCOME not in paths
        assert mapping.PATH_BALANCE not in paths

def indicators_payload():
    """``abilities`` is a fixed-order ARRAY of 5 buckets, and every ``value`` is a
    string or null — both shapes that break naive parsing."""
    return {
        "thscode": "600887.SH",
        "report": "2024-4",
        "abilities": [
            {"ability": "growth", "indicators": [
                {"index_id": "calculate_operating_income_yoy_growth_ratio",
                 "value": "8.42"},
                {"index_id": "calculate_parent_holder_net_profit_yoy_growth_ratio",
                 "value": "10.70"},
                {"index_id": "total_assets_growth_ratio", "value": None},
            ]},
            {"ability": "profitability", "indicators": [
                {"index_id": "index_weighted_avg_roe", "value": "18.50"},
                {"index_id": "index_deduct_weighted_avg_roe", "value": "17.80"},
                {"index_id": "sale_gross_margin", "value": "33.20"},
                {"index_id": "brand_new_indicator_we_never_saw", "value": "1.0"},
            ]},
            {"ability": "solvency", "indicators": [
                {"index_id": "assets_debt_ratio", "value": "55.00"},
                {"index_id": "current_ratio", "value": "1.35"},
            ]},
            {"ability": "operation", "indicators": [
                {"index_id": "total_assets_turnover_ratio", "value": "1.20"},
            ]},
            {"ability": "cash-flow", "indicators": [
                {"index_id": "operating_cash_flow_net_divide_income", "value": "11.10"},
            ]},
        ],
    }


class TestFinaIndicator:
    def _row(self):
        prov = provider({mapping.PATH_INDICATORS: indicators_payload(),
                         mapping.PATH_INCOME: income_payload()})
        df = prov.safe_call("fina_indicator", ts_code="600887.SH",
                            period="20241231")
        assert len(df) == 1
        return df.iloc[0]

    def test_ability_array_is_flattened_to_columns(self):
        row = self._row()
        assert row["or_yoy"] == 8.42
        assert row["roe_waa"] == 18.5
        assert row["grossprofit_margin"] == 33.2
        assert row["debt_to_assets"] == 55.0
        assert row["assets_turn"] == 1.2

    def test_string_values_become_floats(self):
        assert isinstance(self._row()["roe_waa"], float)

    def test_null_indicator_stays_missing(self):
        assert pd.isna(self._row()["assets_yoy"])

    def test_unknown_index_id_is_ignored_not_fatal(self):
        """The id catalog was recovered from an example page, not a published
        dictionary, so it is incomplete by construction. A new upstream indicator
        must not turn into "the report cannot be generated"."""
        row = self._row()
        assert row["roe_waa"] == 18.5  # parsing continued past the unknown id

    def test_profit_dedt_reconstructed_from_the_roe_ratio(self):
        # 100亿 × 17.8 / 18.5 = 96.22亿
        assert round(self._row()["profit_dedt"] / 1e8, 2) == 96.22

    def test_unavailable_indicators_are_missing(self):
        """EBITDA and FCFF need the D&A add-backs, which the cash-flow endpoint
        does not return; net debt needs interest-bearing debt, which the balance
        sheet does not return."""
        row = self._row()
        for absent in ("ebitda", "fcff", "netdebt", "interestdebt"):
            assert pd.isna(row[absent])

    def test_one_request_per_report_period(self):
        """The endpoint serves a single ``report=YYYY-N`` per call, so a 10-year
        history is 10 round trips — worth asserting so the cost stays visible."""
        prov = provider({mapping.PATH_INDICATORS: indicators_payload(),
                         mapping.PATH_INCOME: income_payload()})
        prov.safe_call("fina_indicator", ts_code="600887.SH",
                       start_date="20200101", end_date="20241231")
        reports = [p["report"] for path, p in prov.client.calls
                   if path == mapping.PATH_INDICATORS]
        assert reports == ["2024-4", "2023-4", "2022-4", "2021-4", "2020-4"]

class TestDividend:
    """fuyao has no dividend endpoint — only an ex-dividend event feed with no
    report period, while Tushare's ``dividend`` is keyed by ``end_date``."""

    def _frame(self):
        prov = provider({mapping.PATH_ADJUSTMENT_FACTORS: {"item": [
            {"ticker": "600887", "ex_date_ms": MS["20250515"],
             "dividend_per_share": 0.52, "per_share_bonus": 0.0},
            {"ticker": "600887", "ex_date_ms": MS["20241015"],
             "dividend_per_share": 0.20, "per_share_bonus": 0.0},
        ]}})
        return prov.safe_call("dividend", ts_code="600887.SH")

    def test_report_period_inferred_from_ex_date(self):
        """May ex-date → prior-year annual; October ex-date → current-year interim."""
        df = self._frame().set_index("ex_date")
        assert df.loc["20250515", "end_date"] == "20241231"
        assert df.loc["20241015", "end_date"] == "20240630"

    def test_derived_periods_are_flagged(self):
        """§6 footnotes these rows; an unflagged heuristic is indistinguishable
        from disclosed data."""
        assert self._frame()["_derived_end_date"].all()

    def test_one_row_per_event_not_per_period(self):
        """Matches Tushare's shape: summing by ``end_date`` still gives the annual
        total, while taking the newest row still gives the latest event."""
        assert len(self._frame()) == 2

    def test_post_tax_amount_is_not_invented(self):
        """Only the disclosed per-share amount exists; guessing a tax rate to fill
        ``cash_div`` would be fabricating data."""
        df = self._frame()
        assert df["cash_div_tax"].notna().all()
        assert df["cash_div"].isna().all()

    def test_dates_are_dashed_on_the_wire(self):
        """This endpoint takes ``from``/``to`` as ``YYYY-MM-DD`` while every other
        windowed endpoint takes millisecond timestamps — they are not interchangeable."""
        prov = provider({mapping.PATH_ADJUSTMENT_FACTORS: {"item": []}})
        prov.safe_call("dividend", ts_code="600887.SH",
                       start_date="20200101", end_date="20241231")
        _, params = prov.client.calls[0]
        assert params["from"] == "2020-01-01"
        assert params["to"] == "2024-12-31"


class TestTradeCal:
    def _frame(self):
        return provider({mapping.PATH_CALENDAR: calendar_payload()}).safe_call(
            "trade_cal", exchange="SSE", start_date="20240701",
            end_date="20240709", fields="cal_date,is_open")

    def test_only_trading_days_are_returned(self):
        """Non-trading days are absent upstream rather than flagged ``is_open=0``,
        so every emitted row is a session."""
        df = self._frame()
        assert len(df) == 5
        assert set(df["is_open"]) == {1}

    def test_newest_session_first(self):
        """``_get_latest_trade_date`` sorts descending and takes the first row."""
        assert self._frame()["cal_date"].iloc[0] == "20240709"

    def test_previous_session_chained(self):
        df = self._frame().set_index("cal_date")
        assert df.loc["20240708", "pretrade_date"] == "20240703"

    def test_calendar_is_fetched_once_per_process(self):
        """It takes no parameters and both ``trade_cal`` and ``daily_basic`` want it."""
        prov = provider({mapping.PATH_CALENDAR: calendar_payload()})
        prov.safe_call("trade_cal")
        prov.safe_call("trade_cal")
        assert len(prov.client.calls) == 1

def directory_payloads():
    # ``asset_type`` is ``a-share``, the token the real endpoint both accepts and
    # echoes. It read ``stock`` here for the whole of the migration, and because
    # the double never validates its params, that Tushare-flavoured word could sit
    # in the *request* on both directory paths through a fully green suite while
    # the live API answered ``code=1003 Parameter value out of range`` and the
    # screener reported ``Universe: 0 stocks``. A fixture that accepts a value the
    # server rejects is worse than no fixture. See TestStockBasic.
    return {
        mapping.PATH_TICKER_LIST: {"item": [
            {"thscode": "600887.SH", "ticker": "600887", "name": "伊利股份",
             "exchange": "SH", "asset_type": "a-share", "currency": "CNY"},
            {"thscode": "300750.SZ", "ticker": "300750", "name": "宁德时代",
             "exchange": "SZ", "asset_type": "a-share", "currency": "CNY"},
            {"thscode": "688111.SH", "ticker": "688111", "name": "金山办公",
             "exchange": "SH", "asset_type": "a-share", "currency": "CNY"},
        ]},
        mapping.PATH_INDEX_CATALOG: {"item": [
            {"thscode": "886042.TI", "name": "食品饮料"},
            {"thscode": "886043.TI", "name": "电源设备"},
        ]},
        mapping.PATH_INDEX_CONSTITUENTS: lambda params: {
            "886042.TI": {"item": [{"thscode": "600887.SH", "ticker": "600887",
                                    "name": "伊利股份"}]},
            "886043.TI": {"item": [{"thscode": "300750.SZ", "ticker": "300750",
                                    "name": "宁德时代"}]},
        }.get(params.get("thscode"), {"item": []}),
    }


class TestStockBasic:
    def _frame(self):
        return provider(directory_payloads()).safe_call(
            "stock_basic", fields="ts_code,name,industry,area,market,list_date")

    def test_board_recovered_from_the_code_prefix(self):
        """Board membership is encoded in the number range by regulation, so this
        is an exact rule rather than an estimate — worth restoring because the
        screener excludes boards by name."""
        df = self._frame().set_index("ts_code")
        assert df.loc["600887.SH", "market"] == "主板"
        assert df.loc["300750.SZ", "market"] == "创业板"
        assert df.loc["688111.SH", "market"] == "科创板"

    def test_industry_recovered_by_inverting_index_membership(self):
        """The only industry signal in the API is 同花顺行业指数 membership, exposed
        index→constituents; it has to be walked and inverted."""
        df = self._frame().set_index("ts_code")
        assert df.loc["600887.SH", "industry"] == "食品饮料"
        assert df.loc["300750.SZ", "industry"] == "电源设备"

    def test_stocks_outside_any_industry_index_stay_blank(self):
        assert pd.isna(self._frame().set_index("ts_code").loc[
            "688111.SH", "industry"])

    def test_fields_without_industry_skip_the_expensive_map(self):
        """Building the map costs ~90 requests; a caller that did not ask for
        ``industry`` should not pay for it."""
        prov = provider(directory_payloads())
        prov.safe_call("stock_basic", fields="ts_code,name")
        paths = [path for path, _ in prov.client.calls]
        assert mapping.PATH_INDEX_CATALOG not in paths

    def test_columns_without_a_source_are_missing(self):
        df = self._frame()
        assert df["area"].isna().all()
        assert df["list_date"].isna().all()

    def test_whole_market_list_asks_for_a_share(self):
        """``asset_type`` is a closed enum — ``a-share`` / ``a-share-index`` /
        ``forex`` / ``fund-otc`` / ``fund-etf`` / ``fund-lof`` / ``fund-reits`` —
        and anything else is ``code=1003``.

        This is pinned on the request rather than the response because a wrong
        token is invisible in the response: the double answers regardless, and the
        live failure surfaces two layers away as ``Universe: 0 stocks`` with no
        error, since ``safe_call`` degrades a data-class failure to an empty frame.
        """
        prov = provider(directory_payloads())
        prov.safe_call("stock_basic", fields="ts_code,name")
        sent = [params for path, params in prov.client.calls
                if path == mapping.PATH_TICKER_LIST]
        assert sent, "whole-market path was never taken"
        assert all(p.get("asset_type") == "a-share" for p in sent), sent

    def test_single_code_search_asks_for_a_share(self):
        """The two directory paths are separate ``ctx.get`` calls, so each needs its
        own assertion — the original bug set the wrong token on both, and fixing
        only the one a test happened to cover would have left the other live."""
        prov = provider(directory_payloads())
        prov.safe_call("stock_basic", ts_code="600887.SH", fields="ts_code,name")
        sent = [params for path, params in prov.client.calls
                if path == mapping.PATH_TICKER_SEARCH]
        assert sent, "single-code path was never taken"
        assert all(p.get("asset_type") == "a-share" for p in sent), sent


class TestFailureHandling:
    def test_auth_error_is_not_swallowed(self):
        """Every other failure degrades to an empty section. A bad key must not —
        otherwise the user hunts through 13 empty sections for the cause."""
        class Failing(FakeTransport):
            def get(self, path, params=None, missing_ok=True):
                raise FuyaoAuthError(2001, "unauthenticated")

        prov = FuyaoProvider(client=Failing(), cache_dir="/tmp/fuyao-test-cache")
        with pytest.raises(FuyaoAuthError):
            prov.safe_call("income", ts_code="600887.SH")

    def test_other_errors_degrade_to_an_empty_section(self):
        class Broken(FakeTransport):
            def get(self, path, params=None, missing_ok=True):
                raise RuntimeError("unexpected payload shape")

        prov = FuyaoProvider(client=Broken(), cache_dir="/tmp/fuyao-test-cache")
        df = prov.safe_call("income", ts_code="600887.SH")
        assert df.empty
        assert "n_income_attr_p" in df.columns

    def test_empty_upstream_response_keeps_the_column_contract(self):
        prov = provider({mapping.PATH_INCOME: {}})
        df = prov.safe_call("income", ts_code="600887.SH")
        assert df.empty
        assert list(df.columns) == list(mapping.EXPECTED_COLUMNS["income"])

    def test_seam_signature_matches_the_old_client(self):
        """``_safe_call`` is the name the existing call sites use."""
        prov = provider({mapping.PATH_INCOME: income_payload()})
        assert prov._safe_call("income", ts_code="600887.SH").equals(
            prov.safe_call("income", ts_code="600887.SH"))


class TestKeyDiagnostic:
    """``code=2003`` means the key reached the server and was refused, so the
    only useful local question is whether the key we *sent* is the key the user
    *set*. These tests pin the two shape defects that are invisible in a
    traceback, and the rule that the value itself is never echoed."""

    ENV_NAMES = ("HITHINK_FINANCE_API_KEY", "FUYAO_API_KEY", "API_KEY")

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for name in self.ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        # ``describe_key_source`` calls ``config._load_env_file``, which would
        # otherwise import a developer's real .env into these assertions.
        monkeypatch.setattr(client_mod, "_ENV_FILE", "/nonexistent/.env")
        import config
        monkeypatch.setattr(config, "_load_env_file", lambda: None)

    def test_quoted_env_value_is_flagged(self, monkeypatch):
        """``set KEY="abc"`` in cmd keeps the quotes: env reads are only
        ``.strip()``-ed while ``.env`` values are also ``.strip("'\\"")``-ed, so
        the same key works in one place and 2003s in the other."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", '"abc123"')
        report = client_mod.describe_key_source()
        assert "引号" in report
        assert "abc123" not in report

    def test_clean_key_reports_the_finding_without_blaming_the_server(self, monkeypatch):
        """Regression, 2026-09-05: this report is also the *header* of ``--auth-probe``,
        printed before any request. It used to end 「是服务端在拒。跑 … --auth-probe 定性」,
        which the user saw two lines above three ``code=0`` results — an assertion the
        evidence did not support, pointing at the command already running. A clean shape
        only licenses one claim: what got sent is what was set."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "abcdef0123456789")
        report = client_mod.describe_key_source()
        assert "无异常" in report
        assert "长度 16 字符" in report
        assert "服务端在拒" not in report
        assert "--auth-probe" not in report

    def test_full_width_lookalikes_are_flagged(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "abc＂123")
        report = client_mod.describe_key_source()
        assert "U+FF02" in report

    def test_inner_whitespace_is_flagged(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "abc 123")
        report = client_mod.describe_key_source()
        assert "空白" in report

    def test_placeholder_brackets_are_flagged(self, monkeypatch):
        """Regression, 2026-09-05: a real key left wrapped in the placeholder's angle
        brackets — ``set KEY=<sk-...>`` after copying ``<your-key>`` from the setup
        snippet — was reported as 「无异常」. It passes every other check here (no
        quotes, no inner whitespace, all ASCII, survives ``.strip()``) and the server
        answers it exactly as it answers a key it has never seen, so the full
        three-way control experiment ran and still could not see it. Only comparing
        fingerprints against the key that worked elsewhere found it."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "<sk-fuyao-abcdef0123456789>")
        report = client_mod.describe_key_source()
        assert "无异常" not in report
        assert "包裹" in report
        assert "sk-fuyao-abcdef0123456789" not in report

    def test_other_wrapper_pairs_are_flagged_too(self):
        """Markdown backticks and bracketed placeholders get copied the same way."""
        for wrapped in ("`abcdef0123456789`", "[abcdef0123456789]",
                        "(abcdef0123456789)", "{abcdef0123456789}",
                        "（abcdef0123456789）"):
            assert client_mod.key_shape_problems(wrapped), wrapped

    def test_one_sided_bracket_reads_as_a_paste_accident(self):
        """Half a wrapper means the selection started or ended one character off."""
        problems = client_mod.key_shape_problems("abcdef0123456789>")
        assert problems and "括号" in problems[0]

    def test_brackets_inside_the_value_are_left_alone(self):
        """Only the ends are suspicious; flagging inner punctuation would cry wolf on
        keys that legitimately contain it."""
        assert client_mod.key_shape_problems("abc<def>0123456789") == []

    def test_shadowing_names_are_reported(self, monkeypatch):
        """A stale key in the primary name silently wins over a good alias."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "staleaaaaaaaaaaa")
        monkeypatch.setenv("FUYAO_API_KEY", "freshbbbbbbbbbbb")
        report = client_mod.describe_key_source()
        assert "2 个变量同时存在" in report
        assert "只有 HITHINK_FINANCE_API_KEY 生效" in report
        assert "stale" not in report and "fresh" not in report

    def test_fingerprint_distinguishes_two_keys_without_showing_them(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "key-one-0123456789")
        first = client_mod.describe_key_source()
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "key-two-0123456789")
        second = client_mod.describe_key_source()
        assert "sha256:" in first and first != second
        assert "key-one" not in first and "key-two" not in second

    def test_missing_key_says_so_without_crashing(self):
        report = client_mod.describe_key_source()
        assert "已设置: 无" in report
        assert "没有 Key 可检查" in report

    def test_hint_never_contains_the_key(self, monkeypatch):
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "s3cr3t-0123456789")
        hint = client_mod.auth_failure_hint()
        assert "s3cr3t" not in hint
        assert "fuyao.aicubes.cn/admin" in hint
        # Never route around a rejected key with fabricated data.
        assert "模拟数据" in hint

    def test_hint_leads_with_the_local_fix_when_the_shape_is_broken(self, monkeypatch):
        """A malformed key is our bug, not the account's — do not send the user
        to the console to re-issue a key that would fail the same way."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", '"abc123"')
        hint = client_mod.auth_failure_hint()
        assert hint.index("形态问题") < hint.index("fuyao.aicubes.cn/admin")

    def test_hint_leads_with_the_probe_when_the_shape_is_clean(self, monkeypatch):
        """A clean shape plus a rejection means the next move is the control experiment,
        not the console: if 元信息 passes while A股 is refused the key is fine and the
        subscription scope is wrong (re-issuing the same scope changes nothing), and if
        the header never arrived the console is irrelevant. The console step stays, one
        rung down."""
        monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "abcdef0123456789")
        hint = client_mod.auth_failure_hint()
        assert "1. 形态干净" in hint
        assert hint.index("--auth-probe") < hint.index("fuyao.aicubes.cn/admin")
        assert "形态问题" not in hint

    def test_hint_tells_you_to_set_one_when_none_exists(self):
        """With no key at all, "check the console for a revoked key" is the wrong
        instruction — there is no key to check."""
        hint = client_mod.auth_failure_hint()
        assert "一个 Key 都没找到" in hint
        assert "未过期未吊销" not in hint

    def test_multiline_auth_message_stays_readable(self):
        """``!r`` on the "key is not set" message turns the instructions into a
        wall of literal \\n — the one message a first-run user must act on."""
        from fuyao.errors import FuyaoAuthError as AuthErr
        rendered = str(AuthErr(2001, "line one\nline two"))
        assert "\\n" not in rendered
        assert "line two" in rendered
        # Single-line server messages keep the quoted form.
        assert "message='Invalid or revoked API key'" in str(
            AuthErr(2003, "Invalid or revoked API key"))


class _ProbeClient:
    """Transport double for ``auth_probe``: one scripted outcome per path."""

    #: ``_calibrate`` reads this to build the "your key" control request.
    REAL_KEY = "real-key-value-not-to-be-printed"

    def __init__(self, script):
        self.base_url = "https://fuyao.example.invalid"
        self._api_key = self.REAL_KEY
        self._script = dict(script)
        self.calls = []

    def get(self, path, params=None, missing_ok=True):
        self.calls.append((path, params, missing_ok))
        outcome = self._script[path]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestAuthProbe:
    """``2003 | 无权限或 Key 无效`` (docs/api/README.md) is two different problems
    with two different fixes — re-issue the key, or widen the subscription. The
    probe separates them by asking one question in each domain, so these tests
    pin the verdict each combination must produce."""

    META = "/api/meta/tickers/search"
    CALENDAR = "/api/a-share/calendar/trading-days"
    VALUATIONS = "/api/a-share/valuations/snapshot"

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        """``auth_probe`` prints the key diagnostic, which reads the real .env."""
        monkeypatch.setattr(client_mod, "_ENV_FILE", "/nonexistent/.env")
        import config
        monkeypatch.setattr(config, "_load_env_file", lambda: None)

    @pytest.fixture
    def run(self, monkeypatch):
        """``run({path: outcome}) -> (exit_code, stdout, client)``."""
        import fuyao_selfcheck as selfcheck
        from fuyao.errors import FuyaoAuthError as AuthErr  # noqa: F401

        def _run(script, capsys):
            client = _ProbeClient(script)
            monkeypatch.setattr(selfcheck, "FuyaoProvider",
                                lambda **kw: types.SimpleNamespace(client=client))
            rc = selfcheck.auth_probe()
            return rc, capsys.readouterr().out, client

        return _run

    @pytest.fixture
    def calibration(self, monkeypatch):
        """Script the 3-credential control experiment without any network.

        Each outcome is ``(http_status, code, message, request_id)``.
        """
        import fuyao_selfcheck as selfcheck

        def _script(subject, unknown, none):
            def _fake(url, params, headers, timeout=20.0):
                key = headers.get("X-api-key")
                if key is None:
                    return none
                if key == selfcheck._CONTROL_KEY:
                    return unknown
                assert key == _ProbeClient.REAL_KEY
                return subject
            monkeypatch.setattr(selfcheck, "_raw_probe", _fake)

        return _script

    def test_all_green_clears_the_key(self, run, capsys):
        rc, out, client = run({self.META: {"item": [{"thscode": "600519.SH"}]},
                               self.CALENDAR: {"item": ["20260904"]},
                               self.VALUATIONS: {"item": [{"pe_ttm": 21.5}]}}, capsys)
        assert rc == 0
        assert "都正常" in out

    def test_green_run_does_not_absolve_the_previous_failure(self, run, capsys):
        """Regression, 2026-09-05: the green verdict used to assert 「之前那次 2003 不是
        配置问题…多半是服务端瞬时状态」. This command is normally run right after changing
        something local, and that sentence points the user away from the change that
        just fixed it — in the real case the earlier failure *was* the local value (the
        key wrapped in the placeholder's angle brackets). The fingerprint is what
        settles it, so the green path must send the user to compare fingerprints."""
        _rc, out, _client = run({self.META: {"item": [{"thscode": "600519.SH"}]},
                                 self.CALENDAR: {"item": ["20260904"]},
                                 self.VALUATIONS: {"item": [{"pe_ttm": 21.5}]}}, capsys)
        assert "不是配置问题" not in out
        assert "指纹" in out
        # The transient-server reading survives, but only for the case that supports
        # it: same fingerprint, nothing changed locally.
        assert out.index("没变") < out.index("瞬时状态")

    def test_probe_header_makes_no_claim_before_the_first_request(self, run,
                                                                  monkeypatch, capsys):
        """Regression, 2026-09-05: the probe opens with the shared key diagnostic, which
        ended 「是服务端在拒。跑 … --auth-probe 定性」. That is printed before a single
        request goes out, so on the user's green run it asserted a rejection that had not
        happened and named the command they had just launched. A pre-request header may
        report what the key looks like and nothing about the outcome."""
        monkeypatch.setenv(client_mod.API_KEY_ENV, "abcdef0123456789")
        _rc, out, _client = run({self.META: {"item": [{"thscode": "600519.SH"}]},
                                 self.CALENDAR: {"item": ["20260904"]},
                                 self.VALUATIONS: {"item": [{"pe_ttm": 21.5}]}}, capsys)
        assert "形态检查: 无异常" in out       # the header still ran
        assert "服务端在拒" not in out
        assert "--auth-probe" not in out

    def test_probes_the_documented_minimal_request_first(self, run, capsys):
        """The 元信息 probe must be the one the docs use as the smoke test, and
        every probe must pass ``missing_ok=False`` — a probe that silently turns
        3xxx into ``{}`` cannot tell "no data" from "not allowed"."""
        _, _, client = run({self.META: {}, self.CALENDAR: {}, self.VALUATIONS: {}}, capsys)
        paths = [c[0] for c in client.calls]
        assert paths == [self.META, self.CALENDAR, self.VALUATIONS]
        assert client.calls[0][1] == {"q": "600519", "limit": 1}
        assert all(c[2] is False for c in client.calls)

    def test_meta_rejected_stops_blaming_a_share_entitlement(self, run, calibration,
                                                             capsys):
        """A 2003 on the documented minimal request rules the entitlement story
        out, but ``docs/mcp.md:70`` lists three remaining causes, so the verdict
        must come from the control experiment rather than from the code alone."""
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid-1", self.META)
        calibration(subject=(200, 2003, "Invalid or revoked API key", "r1"),
                    unknown=(200, 2003, "Invalid or revoked API key", "r2"),
                    none=(200, 2001, "unauthenticated", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "服务端不认" in out
        assert "指纹" in out          # the "is it even the new key?" check
        assert "rid-1" in out         # the request_id the vendor needs

    def test_message_alone_can_separate_missing_header_from_bad_key(
            self, run, calibration, capsys):
        """Regression: the live server returns ``2003 Missing X-api-key`` for a
        missing header — the same HTTP status *and* the same envelope code it
        returns for a rejected key. Comparing only ``(status, code)`` therefore
        collapsed the two and the probe reported 「分不出」 on a case that is in
        fact fully determined: our answer differs from the no-header answer, so the
        header did arrive. Real output from a user's machine, 2026-09-04."""
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        calibration(subject=(200, 2003, "Invalid or revoked API key", "r1"),
                    unknown=(200, 2003, "Invalid or revoked API key", "r2"),
                    none=(200, 2003, "Missing X-api-key", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "确实送到了" in out          # header transmission is proven
        assert "服务端不认" in out          # …and the value is what is refused
        assert "分不出" not in out          # the old, wrong verdict
        assert "没收到" not in out          # must not send the user proxy-hunting
        assert "--compare-key" in out       # the next experiment that can settle it

    def test_message_differences_are_normalised_not_ignored(self, run, calibration,
                                                            capsys):
        """Case and surrounding whitespace are cosmetic; treating them as different
        answers would fabricate a distinction the server never made."""
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        calibration(subject=(200, 2003, "  invalid or revoked API KEY ", "r1"),
                    unknown=(200, 2003, "Invalid or revoked  api key", "r2"),
                    none=(200, 2003, "Invalid or revoked API key", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "分不出" in out

    def test_header_arrived_but_key_is_recognised(self, run, calibration, capsys):
        """Our answer differs from *both* controls: the header got through and the
        server knows this key, so re-issuing the same value is not the fix."""
        err = FuyaoAuthError(2003, "subscription expired", "rid", self.META)
        calibration(subject=(200, 2003, "subscription expired", "r1"),
                    unknown=(200, 2003, "Invalid or revoked API key", "r2"),
                    none=(200, 2003, "Missing X-api-key", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "确实送到了" in out
        assert "认识" in out and "授权范围" in out

    def test_header_stripped_looks_like_no_header_at_all(self, run, calibration,
                                                         capsys):
        """If our key gets the same answer as sending nothing, while a made-up key
        gets a different one, the header is not arriving — a proxy problem, not a
        key problem. Blaming the key here would send the user to re-issue it
        forever."""
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        calibration(subject=(200, 2001, "unauthenticated", "r1"),
                    unknown=(200, 2003, "Invalid or revoked API key", "r2"),
                    none=(200, 2001, "unauthenticated", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "没收到" in out
        assert "PROXY" in out
        assert "已吊销" not in out

    def test_recognised_but_refused_is_not_a_wrong_value(self, run, calibration,
                                                         capsys):
        err = FuyaoAuthError(2003, "no permission", "rid", self.META)
        calibration(subject=(403, 2003, "no permission", "r1"),
                    unknown=(200, 2003, "Invalid or revoked API key", "r2"),
                    none=(200, 2001, "unauthenticated", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "认识" in out
        assert "授权范围" in out

    def test_indistinguishable_answers_widen_the_verdict(self, run, calibration,
                                                         capsys):
        """When the server answers all three the same, the honest conclusion is
        that the code cannot separate them — say so instead of guessing."""
        same = (200, 2003, "Invalid or revoked API key", "r")
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        calibration(subject=same, unknown=same, none=same)
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 2
        assert "分不出" in out
        assert "指纹" in out and "代理" in out

    def test_calibration_offline_withholds_a_verdict(self, run, calibration, capsys):
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        dead = (None, None, "ConnectionError: no route to host", None)
        calibration(subject=dead, unknown=dead, none=dead)
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 1
        assert "无法定性" in out

    def test_rate_limited_control_is_not_comparable(self, run, calibration, capsys):
        """Three answers only mean something if all three got through."""
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        calibration(subject=(200, 2003, "Invalid or revoked API key", "r1"),
                    unknown=(429, 4001, "rate limited", "r2"),
                    none=(200, 2001, "unauthenticated", "r3"))
        rc, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                         capsys)
        assert rc == 1
        assert "不可比" in out

    def test_calibration_never_prints_the_key(self, run, calibration, capsys):
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid", self.META)
        calibration(subject=(200, 2003, "Invalid or revoked API key", "r1"),
                    unknown=(200, 2003, "Invalid or revoked API key", "r2"),
                    none=(200, 2001, "unauthenticated", "r3"))
        _, out, _ = run({self.META: err, self.CALENDAR: err, self.VALUATIONS: err},
                        capsys)
        assert "对照实验" in out          # the section really ran
        assert _ProbeClient.REAL_KEY not in out

    def test_meta_ok_but_ashare_rejected_means_missing_entitlement(self, run, capsys):
        err = FuyaoAuthError(2003, "Invalid or revoked API key", "rid-2", self.CALENDAR)
        rc, out, _ = run({self.META: {"item": []}, self.CALENDAR: err,
                          self.VALUATIONS: err}, capsys)
        assert rc == 2
        assert "没开通 A 股接口能力" in out
        # The control experiment is for the *other* branch: meta answered 0, so
        # spending 3 more requests on credential calibration would prove nothing.
        assert "对照实验" not in out

    def test_network_failure_withholds_a_key_verdict(self, run, capsys):
        boom = RuntimeError("connection reset by peer")
        rc, out, _ = run({self.META: boom, self.CALENDAR: boom,
                          self.VALUATIONS: boom}, capsys)
        assert rc == 1
        assert "网络层" in out
        assert "无效" not in out

    def test_non_auth_code_is_not_blamed_on_the_key(self, run, capsys):
        """3002 数据尚未准备 is a data state, not an auth state."""
        from fuyao.errors import FuyaoApiError
        rc, out, _ = run({self.META: {"item": []}, self.CALENDAR: {"item": []},
                          self.VALUATIONS: FuyaoApiError(3002, "data not ready")}, capsys)
        assert rc == 1
        assert "不是 Key 问题" in out

    def test_missing_key_is_reported_without_a_traceback(self, monkeypatch, capsys):
        import fuyao_selfcheck as selfcheck

        def _raise(**kw):
            raise FuyaoAuthError(2001, "no key configured")

        monkeypatch.setattr(selfcheck, "FuyaoProvider", _raise)
        assert selfcheck.auth_probe() == 2
        err = capsys.readouterr().err
        # With nothing configured there is no key to look up in the console, so
        # the hint must lead with how to set one — not with "check your授权".
        assert "本地一个 Key 都没找到" in err
        assert "HITHINK_FINANCE_API_KEY" in err
        assert "Traceback" not in err

    def test_flag_short_circuits_the_full_run(self, monkeypatch):
        """``--auth-probe`` must not fall through into the 16-section collection —
        the point is 3 requests, not ~30."""
        import fuyao_selfcheck as selfcheck
        seen = {}
        monkeypatch.setattr(selfcheck, "auth_probe",
                            lambda key, verbose=False: seen.setdefault("rc", 7))
        assert selfcheck.main(["--auth-probe"]) == 7
        assert seen == {"rc": 7}

    def test_probe_prints_no_payload(self, run, capsys):
        rc, out, _ = run({self.META: {"item": [{"name": "贵州茅台", "secret": "xyzzy"}]},
                          self.CALENDAR: {"item": ["20260904"]},
                          self.VALUATIONS: {"item": [{"pe_ttm": 21.5}]}}, capsys)
        assert rc == 0
        # Guard the negative assertions below from passing vacuously: the probe
        # must have printed its per-endpoint lines.
        assert out.count("code=0") == 3
        for leaked in ("xyzzy", "贵州茅台", "21.5", "20260904"):
            assert leaked not in out


class TestCompareKey:
    """``--compare-key`` exists for one claim the probe cannot check: 「同一个 Key 在
    别处能用」. The server's reply is byte-identical for a mistyped, truncated or
    revoked key, so only a fingerprint comparison separates 「本机发的是别的值」 from
    「同一个值在这里被拒」. These tests pin that it compares the value actually sent,
    reaches its two opposite verdicts, and never displays key material."""

    MINE = "the-key-this-machine-sends"
    OTHER = "the-key-that-works-elsewhere"

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.setattr(client_mod, "_ENV_FILE", "/nonexistent/.env")
        import config
        monkeypatch.setattr(config, "_load_env_file", lambda: None)
        for name in (client_mod.API_KEY_ENV, *client_mod.API_KEY_ENV_ALIASES):
            monkeypatch.delenv(name, raising=False)

    @pytest.fixture
    def paste(self, monkeypatch):
        """Feed a value to the ``getpass`` prompt without a tty."""
        import getpass as getpass_mod

        def _paste(value):
            def _fake(prompt=""):
                # BaseException, not Exception: KeyboardInterrupt is not an
                # Exception subclass, and cancelling the prompt is the case that
                # must not be mistaken for a pasted value.
                if isinstance(value, BaseException):
                    raise value
                return value
            monkeypatch.setattr(getpass_mod, "getpass", _fake)

        return _paste

    def test_same_value_moves_the_blame_off_the_stored_key(self, monkeypatch, paste,
                                                           capsys):
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(self.MINE)
        rc = selfcheck.compare_key()
        out = capsys.readouterr().out
        assert rc == 0
        assert "同一个字符串" in out
        assert "request_id" in out       # what to hand the vendor next

    def test_different_value_is_the_bug_and_says_how_to_fix_it(self, monkeypatch,
                                                              paste, capsys):
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(self.OTHER)
        rc = selfcheck.compare_key()
        out = capsys.readouterr().out
        assert rc == 1
        assert "不是同一个字符串" in out
        # A stale value in a higher-priority variable would keep winning, and .env
        # can never override a real environment variable — so "clear it" must be
        # part of the fix, not "set it again".
        assert "删掉旧变量" in out
        assert client_mod.API_KEY_ENV_ALIASES[0] in out
        assert selfcheck.key_fingerprint(self.OTHER) in out

    def test_wrapper_difference_is_named_not_just_reported(self, monkeypatch, paste,
                                                            capsys):
        """Regression, 2026-09-05: the two values differed because the machine's copy
        was still wrapped in the ``<your-key>`` placeholder's angle brackets. 「不是同一
        个字符串」 alone would send the user hunting for a second key that does not
        exist, so the known manglings are tried and the real one is named."""
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, f"<{self.OTHER}>")
        paste(self.OTHER)
        rc = selfcheck.compare_key()
        out = capsys.readouterr().out
        assert rc == 1
        assert "尖括号" in out
        assert "Key 本身没问题" in out
        assert self.OTHER not in out

    def test_quote_wrapping_is_named_too(self, monkeypatch, paste, capsys):
        """``set KEY="abc"`` in cmd: same class of accident, different character."""
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, f'"{self.OTHER}"')
        paste(self.OTHER)
        assert selfcheck.compare_key() == 1
        assert "双引号" in capsys.readouterr().out

    def test_unrelated_keys_get_no_invented_explanation(self, monkeypatch, paste,
                                                         capsys):
        """When the two are simply different keys, guessing a cause would be worse
        than saying they differ."""
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(self.OTHER)
        selfcheck.compare_key()
        out = capsys.readouterr().out
        assert "不是同一个字符串" in out
        assert "差异是已知的一种" not in out

    def test_whitespace_only_difference_is_not_a_difference(self, monkeypatch, paste,
                                                            capsys):
        """``resolve_api_key`` strips before sending, so a trailing newline picked up
        by the paste must not be reported as a different key."""
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(f"  {self.MINE}\n")
        assert selfcheck.compare_key() == 0

    def test_never_prints_either_key(self, monkeypatch, paste, capsys):
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(self.OTHER)
        selfcheck.compare_key()
        captured = capsys.readouterr()
        both = captured.out + captured.err
        assert "指纹" in both               # guard: it really produced a report
        assert self.MINE not in both
        assert self.OTHER not in both

    def test_paste_defects_are_surfaced(self, monkeypatch, paste, capsys):
        """A quote or a full-width character dragged in by the paste would make the
        fingerprints differ for a reason unrelated to the stored key."""
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(f'"{self.MINE}"')
        rc = selfcheck.compare_key()
        out = capsys.readouterr().out
        assert rc == 1
        assert "首尾有引号" in out

    def test_no_local_key_has_nothing_to_compare(self, monkeypatch, paste, capsys):
        import fuyao_selfcheck as selfcheck
        paste(self.OTHER)
        assert selfcheck.compare_key() == 2
        assert "没有可比对的对象" in capsys.readouterr().err

    def test_empty_input_is_not_treated_as_a_key(self, monkeypatch, paste, capsys):
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste("   \n")
        assert selfcheck.compare_key() == 2
        assert "没有读到任何输入" in capsys.readouterr().err

    def test_cancelling_the_prompt_is_not_a_verdict(self, monkeypatch, paste, capsys):
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(KeyboardInterrupt())
        assert selfcheck.compare_key() == 2

    def test_makes_no_network_request(self, monkeypatch, paste):
        """Offline by construction: a comparison that needed the API would be
        useless in exactly the situation it is meant for."""
        import fuyao_selfcheck as selfcheck
        monkeypatch.setenv(client_mod.API_KEY_ENV, self.MINE)
        paste(self.OTHER)

        def _boom(*a, **kw):
            raise AssertionError("compare_key must not touch the network")

        monkeypatch.setattr(selfcheck, "_raw_probe", _boom)
        monkeypatch.setattr(selfcheck, "FuyaoProvider", _boom)
        assert selfcheck.compare_key() == 1

    def test_flag_short_circuits_the_full_run(self, monkeypatch):
        import fuyao_selfcheck as selfcheck
        seen = {}
        monkeypatch.setattr(selfcheck, "compare_key",
                            lambda key: seen.setdefault("rc", 5))
        monkeypatch.setattr(selfcheck, "auth_probe",
                            lambda *a, **kw: pytest.fail("wrong branch"))
        assert selfcheck.main(["--compare-key"]) == 5
        assert seen == {"rc": 5}
