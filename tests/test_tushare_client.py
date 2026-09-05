"""Tests for TushareClient — construction, the provider seam, and each §N section.

A-share only. The HK/US/yfinance classes this file used to carry were deleted with
the markets they described; the fiscal-year-detection classes went with them (an
A-share fiscal year always ends 12-31, so ``_fy_end_month`` is a constant now).

Every test drives the collector through an injected provider double rather than
by patching ``client._safe_call``. That distinction is the point: patching
``_safe_call`` asserts something about a *method* and passes even if
``_cached_call`` is rewired to bypass it, while injecting a provider asserts the
collector's real contract — Tushare-shaped columns, Tushare units, ``YYYYMMDD``
strings, newest row first — which is what the fuyao adapters promise to deliver.
"""

import json
import os
import tempfile
import time

import pandas as pd
import pytest

from tushare_collector import TushareClient, WarningsCollector
from tests.support import FakeProvider, NoCallProvider, make_client

MOCK_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "mock_tushare_responses")


def _load_mock(filename: str) -> pd.DataFrame:
    """Load a mock fixture as DataFrame."""
    with open(os.path.join(MOCK_DIR, filename), encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return pd.DataFrame(data)
    return pd.DataFrame([data])


def _make_client(responses=None):
    """A client on a provider double, isolated from the production cache.

    ``responses=None`` means "serve every endpoint an empty frame" — the same
    thing the real provider does for a capability the data source lacks. Pass a
    dict to map endpoints. ``_cache_dir`` is re-rooted per client because the
    financial endpoints go through the TTL disk cache, which would otherwise
    write into ``output/`` and serve one test's frames to the next.
    """
    client = make_client(responses if responses is not None else {})
    client._cache_dir = tempfile.mkdtemp(prefix="tushare_test_cache_")
    return client


class TestTushareClientInit:
    """The client is constructed around an injected provider, not a token."""

    def test_provider_is_injectable(self):
        client = TushareClient(provider=NoCallProvider())
        assert isinstance(client.provider, NoCallProvider)

    def test_defaults_are_a_share(self):
        """No currency dispatch and no fiscal-year detection remain."""
        client = TushareClient(provider=NoCallProvider())
        assert client._fy_end_month == 12
        assert client._store == {}
        assert client._cache_enabled is True
        assert not hasattr(client, "_currency")

    def test_no_api_key_needed_when_provider_given(self):
        """Constructing with a double must not touch the credential chain.

        Guards the seam ``screener_core`` and the tests rely on: if ``__init__``
        ever resolved a key eagerly, every test here would need one, and a
        developer without ``HITHINK_FINANCE_API_KEY`` would see import-time
        failures instead of a working mock suite.
        """
        client = TushareClient(provider=FakeProvider({}))
        assert client.provider.calls == []


class TestSafeCallDelegation:
    """``_safe_call`` is a one-line hand-off to the provider.

    Retries, throttling, error classification and the empty-frame degradation all
    moved into ``FuyaoClient``/``FuyaoProvider`` and are tested in
    ``test_fuyao_provider.py``. What matters *here* is that the collector adds
    nothing of its own: no swallowed exception, no rewritten kwargs, no
    re-shaping of the frame on the way back.
    """

    def test_kwargs_pass_through_verbatim(self):
        client = _make_client({"income": pd.DataFrame({"ts_code": ["600887.SH"]})})
        client._safe_call("income", ts_code="600887.SH", period="20241231")
        assert client.provider.calls == [
            ("income", {"ts_code": "600887.SH", "period": "20241231"})
        ]

    def test_frame_returned_unchanged(self):
        expected = pd.DataFrame({"col": [1, 2, 3]})
        client = _make_client({"stock_basic": expected})
        assert client._safe_call("stock_basic", ts_code="600887.SH").equals(expected)

    def test_unmapped_endpoint_yields_empty_frame(self):
        """The degradation path: a missing capability is data-shaped, not an error."""
        client = _make_client({})
        result = client._safe_call("pledge_stat", ts_code="600887.SH")
        assert isinstance(result, pd.DataFrame)
        assert result.empty

    def test_provider_exception_is_not_swallowed(self):
        """An auth failure has to reach the operator, not become an empty section."""
        from fuyao import FuyaoAuthError

        class AuthFailProvider:
            def safe_call(self, api_name, **kwargs):
                raise FuyaoAuthError(2001, "invalid or missing API key")

        client = TushareClient(provider=AuthFailProvider())
        with pytest.raises(FuyaoAuthError):
            client._safe_call("income", ts_code="600887.SH")


class TestCachedBasicCall:
    """``stock_basic`` gets a 7-day file cache of its own (not the TTL cache)."""

    BASIC = pd.DataFrame({"ts_code": ["600887.SH"], "name": ["伊利股份"]})

    def test_cached_basic_call_uses_cache(self, tmp_path):
        """Second call reads the file, issuing no second request."""
        client = _make_client({"stock_basic": self.BASIC})
        client._cache_dir = str(tmp_path)

        result1 = client._cached_basic_call("stock_basic", ts_code="600887.SH")
        result2 = client._cached_basic_call("stock_basic", ts_code="600887.SH")

        assert len(client.provider.calls_to("stock_basic")) == 1
        assert list(result1["name"]) == ["伊利股份"]
        assert list(result2["name"]) == ["伊利股份"]

    def test_cached_basic_call_expired(self, tmp_path):
        """Stale cache (>7 days) triggers a fresh request."""
        client = _make_client({"stock_basic": self.BASIC})
        client._cache_dir = str(tmp_path)

        client._cached_basic_call("stock_basic", ts_code="600887.SH")

        # Age the cache file beyond TTL
        cache_file = os.path.join(str(tmp_path), "stock_basic_600887.SH.json")
        old_time = time.time() - 8 * 86400
        os.utime(cache_file, (old_time, old_time))

        result2 = client._cached_basic_call("stock_basic", ts_code="600887.SH")

        assert len(client.provider.calls_to("stock_basic")) == 2
        assert list(result2["name"]) == ["伊利股份"]

    def test_cached_basic_call_empty_not_cached(self, tmp_path):
        """Empty results are never written — a delisted code must stay re-checkable."""
        client = _make_client({})
        client._cache_dir = str(tmp_path)

        client._cached_basic_call("stock_basic", ts_code="999999.SH")

        cache_file = os.path.join(str(tmp_path), "stock_basic_999999.SH.json")
        assert not os.path.exists(cache_file)


# --- Feature #14: get_basic_info ---

class TestGetBasicInfo:
    def test_basic_info_output(self):
        client = _make_client({
            "stock_basic": _load_mock("stock_basic.json"),
            "daily_basic": _load_mock("daily_basic.json"),
        })
        result = client.get_basic_info("600887.SH")

        assert "## 1. 基本信息" in result
        assert "伊利股份" in result
        assert "600887.SH" in result
        assert "乳品" in result

    def test_empty_data(self):
        client = _make_client({})
        result = client.get_basic_info("600887.SH")
        assert "数据缺失" in result


# --- Feature #15: get_market_data ---

class TestGetMarketData:
    def test_52_week_range(self):
        mock_df = pd.DataFrame([
            {"ts_code": "600887.SH", "trade_date": "20241230", "open": 27, "high": 35.0,
             "low": 26.0, "close": 27.5, "vol": 100000, "amount": 275000},
            {"ts_code": "600887.SH", "trade_date": "20240701", "open": 30, "high": 32.0,
             "low": 22.0, "close": 30.0, "vol": 120000, "amount": 360000},
            {"ts_code": "600887.SH", "trade_date": "20240301", "open": 28, "high": 29.0,
             "low": 25.0, "close": 28.0, "vol": 110000, "amount": 308000},
        ])
        client = _make_client({"daily": mock_df})
        result = client.get_market_data("600887.SH")

        assert "## 2. 市场行情" in result
        assert "35.00" in result  # 52-week high
        assert "22.00" in result  # 52-week low
        assert "27.50" in result  # latest close


# --- Feature #16: get_income ---

class TestGetIncome:
    def test_five_year_income(self):
        client = _make_client({"income": _load_mock("income.json")})
        result = client.get_income("600887.SH")

        assert "## 3. 合并利润表" in result
        assert "2024" in result
        assert "2020" in result
        # Check amount conversion: 96886000000 -> 96,886.00
        assert "96,886.00" in result
        assert "百万元" in result

    def test_empty_income(self):
        client = _make_client({})
        result = client.get_income("600887.SH")
        assert "数据缺失" in result


# --- Feature #17: get_income_parent ---

class TestGetIncomeParent:
    def test_parent_income_uses_report_type_6(self):
        mock_df = _load_mock("income.json")
        mock_df["report_type"] = "6"
        client = _make_client({"income": mock_df})
        result = client.get_income_parent("600887.SH")

        assert "3P. 母公司利润表" in result
        # The parent statement is the same endpoint under a different report_type,
        # so the kwarg is the only thing that distinguishes it from §3.
        calls = client.provider.calls_to("income")
        assert len(calls) == 1
        assert calls[0]["report_type"] == "6"


# --- Feature #18: get_balance_sheet ---

class TestGetBalanceSheet:
    def test_five_year_balance_sheet(self):
        client = _make_client({"balancesheet": _load_mock("balancesheet.json")})
        result = client.get_balance_sheet("600887.SH")

        assert "## 4. 合并资产负债表" in result
        assert "合同负债" in result
        assert "短期借款" in result
        assert "长期借款" in result
        assert "百万元" in result

    def test_interest_bearing_debt_fields(self):
        client = _make_client({"balancesheet": _load_mock("balancesheet.json")})
        result = client.get_balance_sheet("600887.SH")

        # st_borr and lt_borr feed the interest-bearing debt line in §17
        assert "短期借款" in result
        assert "长期借款" in result


# --- Feature #19: get_balance_sheet_parent ---

class TestGetBalanceSheetParent:
    def test_parent_balance_sheet(self):
        mock_df = _load_mock("balancesheet.json")
        mock_df["report_type"] = "6"
        client = _make_client({"balancesheet": mock_df})
        result = client.get_balance_sheet_parent("600887.SH")

        assert "4P. 母公司资产负债表" in result
        assert "货币资金" in result
        assert "长期股权投资" in result


# --- Feature #20: get_cashflow ---

class TestGetCashflow:
    def test_fcf_calculation(self):
        client = _make_client({"cashflow": _load_mock("cashflow.json")})
        result = client.get_cashflow("600887.SH")

        assert "## 5. 现金流量表" in result
        assert "自由现金流" in result
        assert "FCF" in result
        # 2024: OCF=16850M, Capex(c_pay_acq_const_fiolta)=7850M, FCF=9000M
        assert "9,000.00" in result

    def test_empty_cashflow(self):
        client = _make_client({})
        result = client.get_cashflow("600887.SH")
        assert "数据缺失" in result


# --- Feature #21: get_dividends ---

class TestGetDividends:
    """§6 is rebuilt from an ex-dividend *event* feed, not a dividend endpoint.

    Two consequences are pinned down here: 总分红 is an estimate that needs §3's
    income statement (no ``base_share`` exists to make it observable), and events
    are aggregated per period rather than de-duplicated.
    """

    INCOME = pd.DataFrame([
        {"end_date": "20241231", "n_income_attr_p": 10.12e9, "basic_eps": 1.59},
    ])

    def test_dividend_extraction(self):
        client = _make_client({"dividend": _load_mock("dividend.json")})
        result = client.get_dividends("600887.SH")

        assert "## 6. 分红历史" in result
        assert "2024" in result
        assert "0.9700" in result  # cash_div_tax for 2024

    def test_total_dividend_needs_the_income_statement(self):
        """Called on its own, 总分红 is 「—」 rather than a fabricated number.

        The share count comes from 归母净利润 ÷ 基本每股收益, so §6 without §3 has no
        base to multiply by. A dash is the honest outcome; the old ``base_share``
        column that used to fill this in is not something the source returns.
        """
        client = _make_client({"dividend": _load_mock("dividend.json")})
        result = client.get_dividends("600887.SH")
        assert "估算" in result
        assert "6,17" not in result

    def test_total_dividend_estimated_from_the_eps_share_count(self):
        client = _make_client({"dividend": _load_mock("dividend.json")})
        client._store["income"] = self.INCOME
        result = client.get_dividends("600887.SH")
        # shares = 10.12e9 / 1.59 = 6.3648e9; × 0.97 = 6,173.84 百万元
        assert "6,173.84" in result

    def test_two_events_in_one_year_are_summed_and_labelled(self):
        """An interim plus a final dividend is one row reading 「2024 (2次)」.

        ``drop_duplicates(subset=["end_date"])`` used to sit here to collapse
        Tushare's 预案/实施 stage rows. Against an event feed it discards the second
        payment instead — this company would report 0.97 rather than 1.27.
        """
        events = pd.DataFrame([
            {"ts_code": "600887.SH", "end_date": "20241231", "div_proc": "实施",
             "cash_div_tax": 0.97, "stk_div": 0.0, "ex_date": "20250611"},
            {"ts_code": "600887.SH", "end_date": "20241231", "div_proc": "实施",
             "cash_div_tax": 0.30, "stk_div": 0.0, "ex_date": "20241220"},
        ])
        client = _make_client({"dividend": events})
        client._store["income"] = self.INCOME
        result = client.get_dividends("600887.SH")
        assert "2024 (2次)" in result
        assert "1.2700" in result
        # 1.27 × 6.3648e9 = 8,083.27 百万元
        assert "8,083.27" in result

    def test_absent_record_date_renders_as_a_dash(self):
        """登记日 has no source in the event feed, and ``pd.NA`` is not falsy.

        ``str(value or "—")`` would raise ``TypeError: boolean value of NA is
        ambiguous`` and take the whole section with it, so this is a crash guard
        as much as a formatting assertion.
        """
        events = pd.DataFrame([{
            "ts_code": "600887.SH", "end_date": "20241231", "div_proc": "实施",
            "cash_div_tax": 0.97, "stk_div": 0.0, "ex_date": "20250611",
            "record_date": pd.NA,
        }])
        client = _make_client({"dividend": events})
        result = client.get_dividends("600887.SH")
        assert "## 6. 分红历史" in result
        assert "nan" not in result
        assert "20250611" in result

    def test_derived_period_is_footnoted(self):
        """Rows whose report period was inferred from the ex-date say so."""
        events = pd.DataFrame([{
            "ts_code": "600887.SH", "end_date": "20241231", "div_proc": "实施",
            "cash_div_tax": 0.97, "stk_div": 0.0, "ex_date": "20250611",
            "_derived_end_date": True,
        }])
        client = _make_client({"dividend": events})
        assert "报告期由除权除息日推断" in client.get_dividends("600887.SH")

    def test_empty_dividends(self):
        client = _make_client({})
        result = client.get_dividends("600887.SH")
        assert "暂无分红" in result


# --- Feature #22: get_weekly_prices ---

class TestGetWeeklyPrices:
    def test_10_year_range(self):
        client = _make_client({"weekly": _load_mock("weekly.json")})
        result = client.get_weekly_prices("600887.SH")

        assert "## 11. 十年周线行情" in result
        assert "10年最高" in result
        assert "10年最低" in result
        assert "41.80" in result  # 10yr high (2021)
        assert "15.20" in result  # 10yr low (2015)

    def test_annual_aggregation(self):
        client = _make_client({"weekly": _load_mock("weekly.json")})
        result = client.get_weekly_prices("600887.SH")

        assert "年度行情汇总" in result
        assert "2024" in result
        assert "2015" in result


# --- Feature #23: get_fina_indicators ---

class TestGetFinaIndicators:
    def test_financial_indicators(self):
        client = _make_client({"fina_indicator": _load_mock("fina_indicator.json")})
        result = client.get_fina_indicators("600887.SH")

        assert "## 12. 关键财务指标" in result
        assert "ROE" in result
        assert "毛利率" in result
        assert "17.15" in result  # ROE 2024
        assert "29.22" in result  # gross margin 2024

    def test_empty_indicators(self):
        client = _make_client({})
        result = client.get_fina_indicators("600887.SH")
        assert "数据缺失" in result


class TestUnsupportedSections:
    """§7 十大股东, §9 主营构成, 审计意见, §15 回购, §16 质押.

    Five sections whose endpoints (``top10_holders``, ``fina_mainbz``,
    ``fina_audit``, ``repurchase``, ``pledge_stat``) have no counterpart in the
    data source — not "not adapted yet": the words 回购, 质押, 十大股东, 审计意见 and
    主营业务构成 appear nowhere in the API documentation. ``FuyaoProvider`` lists them
    in ``UNSUPPORTED_APIS`` and answers each with an empty frame.

    So these tests assert the *degradation*, which is the only behaviour a report
    can now exhibit: the heading is still emitted (a silently dropped heading would
    break the Phase 2 prompt that fills these sections from the annual report PDF),
    no exception escapes, and the request is still attempted rather than skipped — a
    skipped request would hide the gap the moment a future source adds the endpoint.

    Four of the five degrade to a bare 「数据缺失」 because Phase 2 replaces them
    wholesale from the PDF (AUD/HLD/SEG/BUY). §16 質押 is the exception: no PDF
    section covers it either, so it degrades to a *shaped* WebSearch slot instead —
    see ``test_pledge_stat_degrades``.

    The parsing and dedup logic behind each section is left in place and is
    deliberately untested: feeding it a payload the provider cannot produce is how
    a fixture starts describing an imaginary API, which is a bug this suite has
    already had once.
    """

    def test_segments_degrade(self):
        client = _make_client({})
        result = client.get_segments("600887.SH")
        assert "## 9. 主营业务构成" in result
        assert "数据缺失" in result
        assert client.provider.called == ["fina_mainbz"]

    def test_holders_degrade(self):
        client = _make_client({})
        result = client.get_holders("600887.SH")
        assert "## 7. 股东与治理" in result
        assert "股东数据缺失" in result
        assert client.provider.called == ["top10_holders"]

    def test_audit_degrades(self):
        client = _make_client({})
        result = client.get_audit("600887.SH")
        assert "审计意见" in result
        assert "审计数据缺失" in result
        assert client.provider.called == ["fina_audit"]

    def test_audit_leaves_store_untouched(self):
        """No ``_store["fina_audit"]`` means §13's AUDIT_RISK check stays silent.

        The check itself still works (see ``TestWarningsCollector.test_audit_risk``);
        what is gone is any way to *reach* it, and ``skipped`` is the honest state —
        an empty frame written to the store would read as "audit is clean".
        """
        client = _make_client({})
        client.get_audit("600887.SH")
        assert "fina_audit" not in client._store

    def test_repurchase_degrades(self):
        client = _make_client({})
        result = client.get_repurchase("600887.SH")
        assert "## 15. 股票回购" in result
        assert "无回购记录" in result
        assert client.provider.called == ["repurchase"]

    def test_pledge_stat_degrades(self):
        """§16 degrades to a fillable slot, not to 「数据缺失」.

        Every other gap in this class has a PDF section behind it, so 「数据缺失」 is
        an honest placeholder — Phase 2 overwrites the whole section. Pledge data is
        in neither the API nor a standard annual-report note, so the only remaining
        route is Agent WebSearch, and a bare 「数据缺失」 gives the Agent nothing to
        fill in. The table shape below is the contract: 来源URL + 检索日期 per row,
        because a searched value with no provenance cannot be re-checked.
        """
        client = _make_client({})
        result = client.get_pledge_stat("600887.SH")
        assert "## 16. 股权质押" in result
        assert "待Agent WebSearch补充线索" in result
        assert "来源URL" in result
        assert "检索日期" in result
        assert "⚠️" in result
        assert client.provider.called == ["pledge_stat"]

    def test_pledge_stat_slot_does_not_claim_a_number(self):
        """The slot must not read as data, and must not feed the derived chain.

        §16 is the one section whose content is a *clue* — 「质押比例」 in a filing is
        ambiguous (share of total equity vs. share of that holder's stake), so the
        placeholder tells the Agent to copy the wording verbatim rather than convert
        it, keeps it out of §17, and keeps the screener's veto gate disabled. If this
        text ever softens, a search result starts looking like a measurement.
        """
        client = _make_client({})
        result = client.get_pledge_stat("600887.SH")
        assert "需人工核实" in result
        assert "不写入 §17 衍生指标" in result
        assert "缺失 ≠ 零" in result
        # An empty frame must never be reported as a clean 0% pledge ratio.
        assert "质押比例 (%)" not in result


# --- Feature #28: assemble_data_pack ---

class TestAssembleDataPack:
    def test_all_section_headers_present(self):
        """Every §N heading survives a total data blackout.

        Run with no data at all, which is the worst realistic case (a suspended or
        just-listed stock). The report must still be structurally complete, because
        Phase 2 and Phase 3 locate their inputs by heading.
        """
        client = _make_client({})
        result = client.assemble_data_pack("600887.SH")

        assert "# 数据包 — 600887.SH" in result
        assert "同花顺金融数据 (fuyao)" in result
        assert "百万元" in result

        for sec in ["1. 基本信息", "2. 市场行情", "3. 合并利润表",
                    "4. 合并资产负债表", "5. 现金流量表", "6. 分红历史",
                    "11. 十年周线行情", "12. 关键财务指标"]:
            assert sec in result

        # Agent-supplied sections
        assert "8. 行业与竞争" in result
        assert "10. 管理层讨论与分析" in result
        assert "13. 风险警示" in result
        assert "Agent WebSearch" in result

    def test_unsupported_sections_are_named_in_13(self):
        """§13 tells the reader which sections the data source cannot fill.

        Without this note the permanently-empty sections read as a transient fetch
        failure and invite a pointless re-run. The note also has to say *where each
        one is filled from*, because the three routes are not interchangeable: four
        sections come from the annual-report PDF verbatim, §14 arrives via an env var
        the coordinator writes after searching, and §16 is a clue slot that never
        becomes a number. Labels are asserted with their real section numbers —
        審計意見 lives under §7, not §8, and a wrong pointer sends the reader to
        §8 行业与竞争.
        """
        client = _make_client({})
        result = client.assemble_data_pack("600887.SH")
        for label in ["§7 十大股东（PDF HLD）", "§7 审计意见（PDF AUD）",
                      "§9 主营构成（PDF SEG）", "§15 回购（PDF BUY）",
                      "§14 无风险利率", "§16 股权质押"]:
            assert label in result, f"§13 note is missing: {label}"
        assert "§8审计意见" not in result, "審計意見 is §7, not §8"


# --- Feature #30: WarningsCollector ---

class TestWarningsCollector:
    def test_missing_data_warning(self):
        wc = WarningsCollector()
        wc.check_missing_data("利润表", pd.DataFrame())
        assert len(wc.warnings) == 1
        assert wc.warnings[0]["type"] == "DATA_MISSING"

    def test_yoy_anomaly(self):
        wc = WarningsCollector()
        # 400% change: 500 vs 100
        wc.check_yoy_change("利润表", "revenue", [500, 100], dates=["2024", "2023"])
        assert len(wc.warnings) == 1
        assert wc.warnings[0]["type"] == "YOY_ANOMALY"
        assert wc.warnings[0]["severity"] == "高"
        assert "2023→2024" in wc.warnings[0]["message"]

    def test_yoy_normal(self):
        wc = WarningsCollector()
        wc.check_yoy_change("利润表", "revenue", [110, 100], dates=["2024", "2023"])
        assert len(wc.warnings) == 0

    def test_yoy_without_dates(self):
        """Backward compat: works without dates param."""
        wc = WarningsCollector()
        wc.check_yoy_change("利润表", "revenue", [500, 100])
        assert len(wc.warnings) == 1
        assert wc.warnings[0]["type"] == "YOY_ANOMALY"

    def test_audit_risk(self):
        wc = WarningsCollector()
        wc.check_audit_risk("保留意见")
        assert len(wc.warnings) == 1
        assert wc.warnings[0]["type"] == "AUDIT_RISK"

    def test_audit_clean(self):
        wc = WarningsCollector()
        wc.check_audit_risk("标准无保留意见")
        assert len(wc.warnings) == 0

    @pytest.mark.parametrize("absent", [pd.NA, None, float("nan"), "", "—", "<NA>", "nan"])
    def test_an_unknown_audit_opinion_is_not_a_finding(self, absent):
        """`audit_result` has no fuyao endpoint — it arrives from the annual-report
        PDF in Phase 2 — so absent is the *normal* state, not a red flag.

        Each parameter is a spelling of "absent" that reached this method during
        the migration. ``"<NA>"`` is the one that actually shipped: the call site
        passed ``str(pd.NA)``, which is truthy and was not in the exclusion list,
        so every stock without a merged PDF got a 高风险 「审计意见非标准: <NA>」.
        Reporting missing data as a finding is worse than reporting nothing,
        because it puts a fabricated risk in front of a human reviewer.
        """
        wc = WarningsCollector()
        wc.check_audit_risk(absent)
        assert wc.warnings == []

    def test_goodwill_risk(self):
        wc = WarningsCollector()
        wc.check_goodwill_ratio(25e9, 100e9)  # 25%
        assert len(wc.warnings) == 1
        assert wc.warnings[0]["type"] == "GOODWILL_RISK"

    def test_goodwill_ok(self):
        wc = WarningsCollector()
        wc.check_goodwill_ratio(5e9, 100e9)
        assert len(wc.warnings) == 0

    def test_debt_ratio_risk(self):
        wc = WarningsCollector()
        wc.check_debt_ratio(75e9, 100e9)
        assert len(wc.warnings) == 1
        assert wc.warnings[0]["type"] == "LEVERAGE_RISK"

    def test_format_warnings_empty(self):
        wc = WarningsCollector()
        assert "未检测到异常" in wc.format_warnings()

    def test_format_warnings_grouped(self):
        wc = WarningsCollector()
        wc.check_audit_risk("保留意见")
        wc.check_missing_data("利润表", pd.DataFrame())
        result = wc.format_warnings()
        assert "高风险" in result
        assert "中风险" in result
        assert "共 2 条" in result


# --- _prepare_display_periods ---

class TestPrepareDisplayPeriods:
    """Column selection: up to 5 annual periods plus any newer interim reports."""

    def test_annual_only_returns_five_years(self):
        df = pd.DataFrame([
            {"end_date": "20241231", "revenue": 100},
            {"end_date": "20231231", "revenue": 90},
            {"end_date": "20221231", "revenue": 80},
            {"end_date": "20211231", "revenue": 70},
            {"end_date": "20201231", "revenue": 60},
        ])
        result_df, labels = _make_client()._prepare_display_periods(df)
        assert labels == ["2024", "2023", "2022", "2021", "2020"]
        assert len(result_df) == 5

    def test_annual_plus_newer_interim(self):
        """Interim reports newer than the latest annual appear before annual cols."""
        df = pd.DataFrame([
            {"end_date": "20250930", "revenue": 95},
            {"end_date": "20250630", "revenue": 62},
            {"end_date": "20250331", "revenue": 31},
            {"end_date": "20241231", "revenue": 120},
            {"end_date": "20231231", "revenue": 112},
            {"end_date": "20221231", "revenue": 123},
            {"end_date": "20211231", "revenue": 110},
            {"end_date": "20201231", "revenue": 96},
        ])
        result_df, labels = _make_client()._prepare_display_periods(df)
        assert labels == ["2025Q3", "2025H1", "2025Q1",
                         "2024", "2023", "2022", "2021", "2020"]
        assert len(result_df) == 8

    def test_older_interim_not_included(self):
        """Interim periods already covered by an annual report are dropped."""
        df = pd.DataFrame([
            {"end_date": "20240930", "revenue": 90},
            {"end_date": "20241231", "revenue": 120},
            {"end_date": "20231231", "revenue": 112},
        ])
        result_df, labels = _make_client()._prepare_display_periods(df)
        assert labels == ["2024", "2023"]
        assert len(result_df) == 2

    def test_h1_label(self):
        df = pd.DataFrame([
            {"end_date": "20250630", "revenue": 62},
            {"end_date": "20241231", "revenue": 120},
        ])
        _, labels = _make_client()._prepare_display_periods(df)
        assert labels[0] == "2025H1"

    def test_q1_label(self):
        df = pd.DataFrame([
            {"end_date": "20250331", "revenue": 31},
            {"end_date": "20241231", "revenue": 120},
        ])
        _, labels = _make_client()._prepare_display_periods(df)
        assert labels[0] == "2025Q1"

    def test_q3_label(self):
        df = pd.DataFrame([
            {"end_date": "20250930", "revenue": 95},
            {"end_date": "20241231", "revenue": 120},
        ])
        _, labels = _make_client()._prepare_display_periods(df)
        assert labels[0] == "2025Q3"

    def test_empty_dataframe(self):
        df = pd.DataFrame(columns=["end_date", "revenue"])
        result_df, labels = _make_client()._prepare_display_periods(df)
        assert labels == []
        assert result_df.empty

    def test_only_interim_no_annual(self):
        """A recent IPO has no annual report yet; show what exists."""
        df = pd.DataFrame([
            {"end_date": "20250930", "revenue": 95},
            {"end_date": "20250630", "revenue": 62},
        ])
        result_df, labels = _make_client()._prepare_display_periods(df)
        assert labels == ["2025Q3", "2025H1"]
        assert len(result_df) == 2

    def test_deduplication(self):
        """Duplicate end_dates are removed.

        Restatements arrive as a second row for the same period; two columns
        labelled 2024 would break every ``_get_annual_series`` consumer.
        """
        df = pd.DataFrame([
            {"end_date": "20241231", "revenue": 120},
            {"end_date": "20241231", "revenue": 120},
            {"end_date": "20231231", "revenue": 112},
        ])
        result_df, labels = _make_client()._prepare_display_periods(df)
        assert labels == ["2024", "2023"]
        assert len(result_df) == 2


# --- Parent income field exclusion ---

class TestParentIncomeFieldExclusion:
    """report_type=6 drops minority_gain / basic_eps / diluted_eps.

    A parent-only statement has no minority interest and no per-share figures, so
    printing those rows would show a 0 that looks like a real measurement.
    """

    def test_report_type_6_excludes_fields(self):
        mock_df = _load_mock("income.json")
        mock_df["report_type"] = "6"
        client = _make_client({"income": mock_df})
        result = client.get_income("600887.SH", report_type="6")

        assert "少数股东损益" not in result
        assert "基本EPS" not in result
        assert "稀释EPS" not in result
        # Core lines still present
        assert "营业收入" in result
        assert "净利润" in result
        assert "归母净利润" in result

    def test_report_type_1_includes_all_fields(self):
        client = _make_client({"income": _load_mock("income.json")})
        result = client.get_income("600887.SH", report_type="1")

        assert "少数股东损益" in result
        assert "基本EPS" in result
        assert "稀释EPS" in result


# --- Feature #79: Income statement expanded fields ---

class TestIncomeExpanded:
    def test_new_fields_present(self):
        client = _make_client({"income": _load_mock("income.json")})
        result = client.get_income("600887.SH")

        for label in ["财务费用", "所得税费用", "利润总额", "投资收益",
                      "营业外收入", "营业外支出", "资产减值损失",
                      "信用减值损失", "公允价值变动收益", "资产处置收益",
                      "税金及附加"]:
            assert label in result, f"Missing: {label}"

    def test_field_order(self):
        """Rows follow the statutory income-statement order.

        The report is read top-to-bottom by a human and by Phase 3; an order that
        drifts from 会计准则 makes 营业利润 look like it was computed from the wrong
        subtotal.
        """
        client = _make_client({"income": _load_mock("income.json")})
        result = client.get_income("600887.SH")

        ordered_labels = [
            "营业收入", "营业成本", "税金及附加",
            "销售费用", "管理费用", "研发费用", "财务费用",
            "营业利润", "营业外收入", "营业外支出",
            "利润总额", "所得税费用", "净利润", "归母净利润",
        ]
        positions = [result.index(label) for label in ordered_labels]
        for i in range(1, len(positions)):
            assert positions[i] > positions[i - 1], \
                f"{ordered_labels[i]} should appear after {ordered_labels[i - 1]}"

    def test_report_type_6_excludes_credit_impair(self):
        mock_df = _load_mock("income.json")
        mock_df["report_type"] = "6"
        client = _make_client({"income": mock_df})
        result = client.get_income("600887.SH", report_type="6")

        assert "信用减值损失" not in result
        assert "财务费用" in result
        assert "所得税费用" in result


# --- Feature #80: Balance sheet expanded fields ---

class TestBalanceSheetExpanded:
    def test_13_new_fields_present(self):
        client = _make_client({"balancesheet": _load_mock("balancesheet.json")})
        result = client.get_balance_sheet("600887.SH")

        for label in ["交易性金融资产", "其他流动资产", "无形资产",
                      "在建工程", "应付账款", "应付票据",
                      "递延所得税资产", "递延所得税负债", "应付债券",
                      "一年内到期非流动负债", "其他流动负债",
                      "流动资产合计", "流动负债合计"]:
            assert label in result, f"Missing: {label}"

    def test_balance_sheet_order(self):
        """Assets, then liabilities, then equity."""
        client = _make_client({"balancesheet": _load_mock("balancesheet.json")})
        result = client.get_balance_sheet("600887.SH")

        assert result.index("货币资金") < result.index("总资产")
        assert result.index("总资产") < result.index("短期借款")
        assert result.index("总负债") < result.index("归母所有者权益")


# --- Feature #81: Parent balance sheet expanded ---

class TestParentBalanceSheetExpanded:
    def test_parent_new_fields(self):
        mock_df = _load_mock("balancesheet.json")
        mock_df["report_type"] = "6"
        client = _make_client({"balancesheet": mock_df})
        result = client.get_balance_sheet_parent("600887.SH")

        assert "4P. 母公司资产负债表" in result
        assert "应付债券" in result
        assert "一年内到期非流动负债" in result
        assert "归母权益" in result


# --- Feature #82: Cashflow expanded fields ---

class TestCashflowExpanded:
    def test_new_cashflow_fields(self):
        client = _make_client({"cashflow": _load_mock("cashflow.json")})
        result = client.get_cashflow("600887.SH")

        for label in ["支付给职工现金", "支付的各项税费",
                      "处置固定资产收回现金", "收到税费返还",
                      "取得投资收益收到现金", "分配股利偿付利息"]:
            assert label in result, f"Missing: {label}"

    def test_cashflow_values(self):
        client = _make_client({"cashflow": _load_mock("cashflow.json")})
        result = client.get_cashflow("600887.SH")

        assert "8,520.00" in result  # c_pay_to_staff 2024
        assert "5,800.00" in result  # c_pay_dist_dpcp_int_exp 2024


# --- Feature #83: Financial indicators expanded ---

class TestFinaIndicatorsExpanded:
    def test_new_indicator_fields(self):
        client = _make_client({"fina_indicator": _load_mock("fina_indicator.json")})
        result = client.get_fina_indicators("600887.SH")

        for label in ["营收同比增长率", "净利润同比增长率",
                      "每股经营现金流", "每股净资产", "扣非净利润"]:
            assert label in result, f"Missing: {label}"

    def test_indicator_values(self):
        """Percent columns stay in percent, money columns in 百万元.

        ``fina_indicator`` is the endpoint where a units mistake is least visible:
        7.12 and 0.0712 both look plausible for a growth rate, and 每股 figures are
        small enough that a ×100 error passes a glance.
        """
        client = _make_client({"fina_indicator": _load_mock("fina_indicator.json")})
        result = client.get_fina_indicators("600887.SH")

        assert "7.12" in result    # revenue_yoy 2024, percent
        assert "2.65" in result    # ocfps 2024, 元/share
        assert "9,850.00" in result  # profit_dedt 2024, 9.85e9 → 百万元


# --- Feature #84: Risk-free rate ---

class TestRiskFreeRate:
    """§14 is a configured assumption, not fetched data.

    The old implementation read the 中债 10-year yield from ``yc_cb``; the new data
    source publishes no government-bond curve at all. Rather than drop Rf — it
    feeds the §II threshold, the DDM/WACC inputs and the screener's Factor-2 gate,
    so a missing value silently disables several metrics — the section prints a
    configured constant and labels where it came from.
    """

    def test_rf_output_is_labelled_as_a_default(self):
        client = TushareClient(provider=NoCallProvider())
        result = client.get_risk_free_rate()

        assert "## 14. 无风险利率" in result
        assert "10年期国债收益率" in result
        assert "2.0000" in result       # config.DEFAULT_RISK_FREE_RATE
        assert "项目默认值" in result
        assert "人工设定的假设值" in result

    def test_rf_makes_no_request(self):
        """A NoCallProvider would raise on any request — §14 must issue none.

        Worth pinning: the section still *looks* like a data section, and the
        obvious "fix" for someone re-adding a bond source is to call an endpoint
        here, which at 150 candidates would be 150 identical requests.
        """
        client = TushareClient(provider=NoCallProvider())
        client.get_risk_free_rate("600887.SH")  # would raise if it called out

    def test_env_override_is_used_and_labelled(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        client = TushareClient(provider=NoCallProvider())
        result = client.get_risk_free_rate("600887.SH")

        assert "1.8500" in result
        assert "环境变量 FUYAO_RISK_FREE_RATE" in result
        assert "项目默认值" not in result

    def test_rf_stored_in_yc_cb_shape(self):
        """``_store["risk_free_rate"]`` keeps the old frame's shape.

        §17 and ``valuation_engine`` read ``trade_date``/``yield`` and expect the
        yield in percent. Keeping the shape is what let the bond curve disappear
        without touching either consumer.
        """
        client = TushareClient(provider=NoCallProvider())
        client.get_risk_free_rate("600887.SH")

        rf_df = client._store.get("risk_free_rate")
        assert rf_df is not None and not rf_df.empty
        assert list(rf_df.columns) == ["trade_date", "yield"]
        assert abs(float(rf_df.iloc[0]["yield"]) - 2.0) < 1e-9
        assert len(str(rf_df.iloc[0]["trade_date"])) == 8  # YYYYMMDD

    # --- provenance (FUYAO_RISK_FREE_SOURCE / _ASOF) ---
    #
    # These two vars only ever *add* to §14: with both unset the section is
    # byte-for-byte what it was before they existed. What they buy is a Rf that
    # can be re-checked — the number feeds threshold II, WACC and the DDM, so
    # "where from, as of when" is the difference between a citation and a guess.

    def test_provenance_renders_source_and_date(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中国货币网 10年期国债到期收益率")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", "2026-09-04")
        client = TushareClient(provider=NoCallProvider())
        result = client.get_risk_free_rate("600887.SH")

        assert "数据日期" in result
        assert "2026-09-04" in result
        assert "中国货币网 10年期国债到期收益率" in result
        assert "环境变量 FUYAO_RISK_FREE_RATE" not in result
        assert "可按此复核" in result

    def test_no_date_column_when_asof_unset(self, monkeypatch):
        """The 数据日期 column appears only when there is a date to put in it —
        an empty column would read as "unknown date" for a value that has one.

        The note must not then call the value 「人工设定的假设值」: the table right
        above it names a source, so the two would contradict each other.
        """
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中国货币网")
        client = TushareClient(provider=NoCallProvider())
        result = client.get_risk_free_rate("600887.SH")

        assert "中国货币网" in result
        assert "数据日期" not in result
        assert "人工设定的假设值" not in result

    def test_default_rf_cannot_borrow_a_source(self, monkeypatch):
        """The false-citation guard, at the rendering layer.

        SOURCE without RATE would print 2.0% attributed to a real institution — an
        assumption wearing a citation, which passes review in a way that
        「项目默认值」 does not.

        The sentinel is 中国货币网 rather than 中债估值中心 because the default note
        itself says 「请查询中债估值中心」, so that string is in the output either way.
        """
        monkeypatch.delenv("FUYAO_RISK_FREE_RATE", raising=False)
        monkeypatch.setenv("FUYAO_RISK_FREE_SOURCE", "中国货币网")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", "2026-09-04")
        client = TushareClient(provider=NoCallProvider())
        result = client.get_risk_free_rate("600887.SH")

        assert "2.0000" in result
        assert "项目默认值" in result
        assert "中国货币网" not in result
        assert "2026-09-04" not in result
        assert "数据日期" not in result

    def test_out_of_band_rate_is_refused_by_the_section(self, monkeypatch):
        """0.0185 is the ratio-for-percent slip. It must not reach §14, because
        nothing downstream would raise — the discount results would just all be
        wrong together."""
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "0.0185")
        client = TushareClient(provider=NoCallProvider())
        result = client.get_risk_free_rate("600887.SH")

        assert "2.0000" in result
        assert "项目默认值" in result
        assert "0.0185" not in result

    def test_asof_is_the_stored_quote_date(self, monkeypatch):
        """``trade_date`` carries the *quote* date, not the run date.

        §17 and ``valuation_engine`` compare it against price dates; the moment
        the script happened to run is not a comparable quantity.
        """
        from tushare_modules import other_data

        monkeypatch.setattr(other_data, "_now", lambda: pd.Timestamp("2026-09-30"))
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.setenv("FUYAO_RISK_FREE_ASOF", "20260904")
        client = TushareClient(provider=NoCallProvider())
        client.get_risk_free_rate("600887.SH")

        rf_df = client._store["risk_free_rate"]
        assert rf_df.iloc[0]["trade_date"] == "20260904"
        assert abs(float(rf_df.iloc[0]["yield"]) - 1.85) < 1e-9

    def test_quote_date_falls_back_to_today(self, monkeypatch):
        from tushare_modules import other_data

        monkeypatch.setattr(other_data, "_now", lambda: pd.Timestamp("2026-09-30"))
        monkeypatch.setenv("FUYAO_RISK_FREE_RATE", "1.85")
        monkeypatch.delenv("FUYAO_RISK_FREE_ASOF", raising=False)
        client = TushareClient(provider=NoCallProvider())
        client.get_risk_free_rate("600887.SH")

        assert client._store["risk_free_rate"].iloc[0]["trade_date"] == "20260930"

    def test_yc_cb_is_never_requested_during_assembly(self):
        """Absence test: the dead endpoint must not reappear anywhere in a full run.

        ``assemble_data_pack`` swallows per-section exceptions, so a resurrected
        ``yc_cb`` call would not fail loudly — it would just be served an empty
        frame and quietly cost a request per report.
        """
        client = _make_client({})
        client.assemble_data_pack("600887.SH")
        assert "yc_cb" not in client.provider.called


# --- Feature #36: WarningsCollector wired into assemble_data_pack ---

class TestAssembleDataPackWarnings:
    """§13.1 is fed from ``_store``, not from a second round of requests."""

    STATEMENT_ROW = {
        "ts_code": "600887.SH", "end_date": "20231231",
        "revenue": 100000, "n_income_attr_p": 50000, "n_cashflow_act": 30000,
    }

    def _assemble(self, responses=None):
        client = _make_client(responses if responses is not None else {})
        return client.assemble_data_pack("600887.SH")

    def test_section_13_has_auto_warnings_subsection(self):
        assert "13.1 脚本自动检测" in self._assemble()

    def test_section_13_has_agent_supplement_placeholder(self):
        result = self._assemble()
        assert "13.2 Agent WebSearch" in result
        assert "§13.2 待Agent WebSearch补充" in result

    def test_empty_data_triggers_missing_warnings(self):
        assert "DATA_MISSING" in self._assemble()

    def test_high_debt_ratio_triggers_warning(self):
        """80% 资产负债率 → LEVERAGE_RISK, read from the stored balance sheet."""
        result = self._assemble({
            "balancesheet": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "total_assets": 1000000, "total_liab": 800000, "goodwill": 10000,
            }]),
            "income": pd.DataFrame([self.STATEMENT_ROW]),
            "cashflow": pd.DataFrame([self.STATEMENT_ROW]),
        })
        assert "LEVERAGE_RISK" in result

    def test_no_anomalies_shows_clean_message(self):
        result = self._assemble({
            "balancesheet": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "total_assets": 1000000, "total_liab": 400000, "goodwill": 10000,
            }]),
            "income": pd.DataFrame([self.STATEMENT_ROW]),
            "cashflow": pd.DataFrame([self.STATEMENT_ROW]),
            "dividend": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "cash_div_tax": 0.5, "div_proc": "实施",
            }]),
        })
        assert "未检测到异常" in result

    def test_statements_are_not_re_fetched_for_warnings(self):
        """The §13 scan reads ``_store``; re-fetching would double the report's cost.

        One request per statement endpoint, not two — this is the assertion that
        breaks if someone "fixes" a missing warning by calling the endpoint again
        inside the warnings block.
        """
        client = _make_client({
            "income": pd.DataFrame([self.STATEMENT_ROW]),
            "balancesheet": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "total_assets": 1000000, "total_liab": 400000, "goodwill": 10000,
            }]),
            "cashflow": pd.DataFrame([self.STATEMENT_ROW]),
        })
        client.assemble_data_pack("600887.SH")

        counts = {}
        for name in client.provider.called:
            counts[name] = counts.get(name, 0) + 1
        # income is fetched twice on purpose: §3 consolidated and §3P parent.
        assert counts["income"] == 2
        assert counts["balancesheet"] == 2   # §4 consolidated and §4P parent
        assert counts["cashflow"] == 1

    def test_audit_risk_is_unreachable_without_an_audit_endpoint(self):
        """AUDIT_RISK cannot fire, and the report must not imply a clean opinion.

        ``check_audit_risk`` still works (``TestWarningsCollector.test_audit_risk``),
        but nothing can populate ``_store["fina_audit"]`` while the endpoint is
        unsupported. The honest outcome is silence in §13.1 plus the 「审计意见」
        entry in the unsupported-sections note — not a 标准无保留意见 by default.
        """
        result = self._assemble({})
        assert "AUDIT_RISK" not in result
        assert "§7 审计意见（PDF AUD）" in result


class TestGetPayoutByYear:
    """分红率 = Σ每股分红 ÷ 基本每股收益 — the per-share route.

    The amount-based formula this replaced (``cash_div × base_share × 10000 ÷
    归母净利润``) needed 分红基数股本, which the data source does not publish. Both
    per-share figures are disclosed, and their quotient is the same ratio with the
    share count cancelled out — so this route is not a downgrade, it drops a unit
    conversion and a dependency on the EPS-derived share estimate.

    Reads ``_store`` only, so no provider is needed. The HK branch that
    cross-validated against ``divi_ratio`` went with the HK market.
    """

    def test_computes_from_per_share_figures(self):
        client = _make_client()
        client._store["dividends"] = pd.DataFrame({
            "end_date": ["20231231", "20221231"],
            "cash_div_tax": [0.5, 0.4],
            "div_proc": ["实施", "实施"],
        })
        client._store["income"] = pd.DataFrame({
            "end_date": ["20231231", "20221231"],
            "basic_eps": [1.0, 0.8],
        })
        result = client._get_payout_by_year()
        assert abs(result["2023"] - 50.0) < 0.01   # 0.5 / 1.0
        assert abs(result["2022"] - 50.0) < 0.01   # 0.4 / 0.8

    def test_multiple_events_in_one_year_are_summed(self):
        """An interim plus a final dividend is one year's payout, not two halves.

        The source emits one row per ex-dividend event and §6 no longer dedups by
        ``end_date``, so this is the assertion that catches a regression to
        last-row-wins — which would report this company at 20% instead of 35%.
        """
        client = _make_client()
        client._store["dividends"] = pd.DataFrame({
            "end_date": ["20231231", "20231231"],
            "cash_div_tax": [0.15, 0.20],
            "div_proc": ["实施", "实施"],
        })
        client._store["income"] = pd.DataFrame({
            "end_date": ["20231231"],
            "basic_eps": [1.0],
        })
        assert abs(client._get_payout_by_year()["2023"] - 35.0) < 0.01

    def test_interim_period_dividends_join_their_calendar_year(self):
        """A dividend attributed to 0630 still measures against annual EPS.

        The report period is inferred from the ex-date (9–12月 → 当年中报), so an
        autumn interim payment lands on ``{y}0630``. Bucketing by the four-digit
        year makes that granularity irrelevant to the ratio: the payment is part of
        that fiscal year's payout, and the denominator is the full-year EPS. Dividing
        by a half-year EPS instead would roughly double the reported ratio.
        """
        client = _make_client()
        client._store["dividends"] = pd.DataFrame({
            "end_date": ["20231231", "20230630"],
            "cash_div_tax": [0.30, 0.20],
            "div_proc": ["实施", "实施"],
        })
        client._store["income"] = pd.DataFrame({
            "end_date": ["20231231", "20230630"],
            "basic_eps": [1.0, 0.5],
        })
        assert abs(client._get_payout_by_year()["2023"] - 50.0) < 0.01

    def test_loss_year_yields_no_ratio(self):
        """Negative EPS has no meaningful payout ratio — 「-」 beats a negative %."""
        client = _make_client()
        client._store["dividends"] = pd.DataFrame({
            "end_date": ["20231231"],
            "cash_div_tax": [0.5],
            "div_proc": ["实施"],
        })
        client._store["income"] = pd.DataFrame({
            "end_date": ["20231231"],
            "basic_eps": [-0.2],
        })
        assert client._get_payout_by_year() == {}

    def test_empty_dividends_returns_empty(self):
        assert _make_client()._get_payout_by_year() == {}

    def test_empty_income_returns_empty(self):
        """No EPS means no ratio — not a 100% payout."""
        client = _make_client()
        client._store["dividends"] = pd.DataFrame({
            "end_date": ["20231231"],
            "cash_div_tax": [0.5],
            "div_proc": ["实施"],
        })
        assert client._get_payout_by_year() == {}


class TestUnitLabelHelpers:
    """Units are A-share constants now, not currency-dispatched."""

    def test_cny_units(self):
        client = _make_client()
        assert client._unit_label() == "百万元"
        assert client._price_unit() == "元"

    def test_currency_dispatch_is_gone(self):
        """Setting a currency attribute must not change the labels.

        The HK/US labels ('百万港元', '百万美元') were reachable only through
        ``_detect_currency``, which is deleted. A stray ``_currency`` left behind by
        old code should be inert rather than silently re-labelling a report.
        """
        client = _make_client()
        client._currency = "HKD"
        assert client._unit_label() == "百万元"
        assert client._price_unit() == "元"
        assert not hasattr(client, "_detect_currency")
