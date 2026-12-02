"""Tests for Turtle Screener (龟龟选股器).

Tests cover:
- ScreenerConfig defaults, overrides, validation
- Tier 1 bulk data, filtering, ranking
- Tier 2 dividend gate, financial quality, Factor 2/4, floor price
- Composite scoring and full pipeline

Data reaches the screener through one method — ``provider.safe_call(api_name,
**kwargs)`` — so every test below injects a provider double instead of replacing
``screener._safe_call``. That matters for the caching tests in particular: they ask
"how many requests did this cost", and the provider is where a request actually
leaves the screener, so counting there still fails if ``_cached_call`` is ever
rewired to bypass ``_safe_call``.

Two Tier 1 gates moved or vanished with the data source (see ``_tier1_filter``):
换手率 is gone for want of a free-float share count, and the 股息率 gate moved to
Tier 2 as ``_check_dividend``. The tests that used to pin them now pin the move,
because a row surviving Tier 1 for the *wrong* reason looks identical to one
surviving for the right one.
"""

import json
import math
import os
from datetime import datetime
from unittest.mock import patch

import pandas as pd
import pytest

from screener_config import ScreenerConfig
from screener_core import TushareScreener
from tests.support import make_screener

MOCK_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "mock_tushare_responses")


def _load_bulk_mock(filename: str) -> pd.DataFrame:
    """Load a bulk mock fixture as DataFrame."""
    with open(os.path.join(MOCK_DIR, filename), encoding="utf-8") as f:
        data = json.load(f)
    return pd.DataFrame(data)


# ============================================================
# Feature #96: ScreenerConfig
# ============================================================


class TestScreenerConfig:
    """Tests for ScreenerConfig dataclass."""

    def test_default_values(self):
        cfg = ScreenerConfig()
        assert cfg.min_listing_years == 3
        assert cfg.min_market_cap_yi == 5.0
        assert cfg.min_turnover_pct == 0.1
        assert cfg.max_pb == 10.0
        assert cfg.max_pe == 50.0
        assert cfg.obs_channel_limit == 50
        assert cfg.tier2_main_limit == 150
        assert cfg.min_roe == 8.0
        assert cfg.min_gross_margin == 15.0
        assert cfg.max_debt_ratio == 70.0
        assert cfg.max_pledge_pct == 70.0
        assert cfg.cache_tier2_financial_ttl_hours == 168
        assert cfg.cache_tier2_market_ttl_hours == 24
        assert cfg.cache_tier2_global_ttl_hours == 24
        # Observation channel quality params
        assert cfg.min_roe_obs == 0.0
        assert cfg.min_fcf_margin_obs == 0.0
        assert cfg.min_fcf_positive_years_obs == 2
        assert cfg.obs_require_ocf_positive is True

    def test_scoring_weights_sum_to_one(self):
        cfg = ScreenerConfig()
        total = sum(cfg.scoring_weights.values())
        assert abs(total - 1.0) < 0.001

    def test_tier2_max_stocks(self):
        cfg = ScreenerConfig()
        assert cfg.tier2_max_stocks == 200  # 150 + 50

    def test_override_from_dict(self):
        overrides = {"min_roe": 15.0, "max_pe": 30.0, "tier2_main_limit": 100}
        cfg = ScreenerConfig.from_dict(overrides)
        assert cfg.min_roe == 15.0
        assert cfg.max_pe == 30.0
        assert cfg.tier2_main_limit == 100
        # Defaults still intact
        assert cfg.min_listing_years == 3

    def test_from_dict_ignores_unknown_keys(self):
        overrides = {"min_roe": 10.0, "unknown_key": "hello"}
        cfg = ScreenerConfig.from_dict(overrides)
        assert cfg.min_roe == 10.0

    def test_to_dict(self):
        cfg = ScreenerConfig(min_roe=12.0)
        d = cfg.to_dict()
        assert d["min_roe"] == 12.0
        assert "min_listing_years" in d

    def test_validate_ok(self):
        cfg = ScreenerConfig()
        errors = cfg.validate()
        assert errors == []

    def test_validate_bad_weights(self):
        cfg = ScreenerConfig(weight_roe=0.5, weight_fcf_yield=0.5,
                             weight_penetration_r=0.5, weight_ev_ebitda=0.0,
                             weight_floor_premium=0.0)
        errors = cfg.validate()
        assert any("weights" in e.lower() for e in errors)

    def test_validate_negative_listing_years(self):
        cfg = ScreenerConfig(min_listing_years=-1)
        errors = cfg.validate()
        assert any("listing" in e.lower() for e in errors)

    def test_scoring_weights_keys(self):
        cfg = ScreenerConfig()
        keys = set(cfg.scoring_weights.keys())
        assert keys == {"roe", "fcf_yield", "penetration_r", "ev_ebitda", "floor_premium"}

    def test_dv_pe_pb_weights(self):
        cfg = ScreenerConfig()
        assert cfg.dv_weight == 0.4
        assert cfg.pe_weight == 0.3
        assert cfg.pb_weight == 0.3

    def test_cache_defaults(self):
        cfg = ScreenerConfig()
        assert cfg.cache_stock_basic_ttl_days == 7
        assert cfg.cache_daily_basic_ttl_days == 0
        assert cfg.cache_dir == "output/.screener_cache"


class TestBulkMockFixtures:
    """The bulk fixtures must match what the whole-market snapshot really returns.

    ``daily_basic_bulk.json`` was Tushare-shaped: it carried ``total_mv``,
    ``dv_ttm`` and ``turnover_rate`` with real values. The new source supplies none
    of them in whole-market mode — ``adapt_daily_basic`` leaves ``total_mv`` and
    ``total_share`` NA because deriving a share count costs one statement call per
    listed company, and dividend yield and turnover rate have no source at all.
    A fixture that keeps filling them in is worse than useless here: every Tier 1
    test downstream would keep passing if ``_tier1_filter`` regressed to gating on
    总市值 or 股息率, which is precisely the regression the migration risks.
    """

    #: Columns the whole-market snapshot cannot fill (see ``adapt_daily_basic``).
    BULK_UNAVAILABLE = ("total_mv", "total_share", "float_share", "free_share",
                        "dv_ttm", "dv_ratio", "turnover_rate", "turnover_rate_f",
                        "bps")

    def test_stock_basic_bulk_exists(self):
        df = _load_bulk_mock("stock_basic_bulk.json")
        assert len(df) == 10
        assert "ts_code" in df.columns
        assert "name" in df.columns
        assert "list_date" in df.columns

    def test_daily_basic_bulk_exists(self):
        """The columns Tier 1 actually gates on are present and populated."""
        df = _load_bulk_mock("daily_basic_bulk.json")
        assert len(df) == 10
        for col in ("ts_code", "trade_date", "close", "pe_ttm", "pb", "circ_mv"):
            assert col in df.columns, f"missing gate input {col}"
        assert df["circ_mv"].notna().all()   # the size gate reads 流通市值
        assert df["pb"].notna().all()

    def test_daily_basic_bulk_matches_expected_columns(self):
        """Column set matches the adapter's contract exactly — no more, no less."""
        from fuyao import mapping
        df = _load_bulk_mock("daily_basic_bulk.json")
        assert list(df.columns) == list(mapping.EXPECTED_COLUMNS["daily_basic"])

    def test_daily_basic_bulk_leaves_underivable_fields_empty(self):
        """The fields the bulk snapshot cannot derive must be empty, not invented."""
        df = _load_bulk_mock("daily_basic_bulk.json")
        for col in self.BULK_UNAVAILABLE:
            assert df[col].isna().all(), \
                f"{col} has values the whole-market snapshot cannot supply"

    def test_stock_basic_has_st_stock(self):
        df = _load_bulk_mock("stock_basic_bulk.json")
        st_stocks = df[df["name"].str.contains(r"\*ST|ST", na=False)]
        assert len(st_stocks) >= 1

    def test_stock_basic_has_new_ipo(self):
        df = _load_bulk_mock("stock_basic_bulk.json")
        # 301234 listed 2025-01-01, less than 3 years from 2026
        new = df[df["list_date"] == "20250101"]
        assert len(new) == 1

    def test_daily_basic_has_nan_pe(self):
        """A loss-making stock has NaN pe_ttm, not a negative one.

        ``nan_if_non_positive`` enforces this in the adapter; the observation
        channel is selected by ``pe_ttm.isna()``, so a negative PE leaking through
        would route a loss-maker into the main channel instead.
        """
        df = _load_bulk_mock("daily_basic_bulk.json")
        assert df["pe_ttm"].isna().sum() >= 1
        assert not (df["pe_ttm"] <= 0).any()

    def test_daily_basic_has_negative_pb(self):
        df = _load_bulk_mock("daily_basic_bulk.json")
        neg_pb = df[df["pb"] < 0]
        assert len(neg_pb) >= 1


# ============================================================
# Feature #97: TushareScreener + Cache
# ============================================================


def _make_screener(tmp_path=None, config=None, responses=None):
    """Build a screener on a provider double, with its cache under ``tmp_path``.

    ``responses=None`` gives a provider that raises on any request — the right
    default for the many tests that hand a DataFrame straight to a scoring method,
    since an accidental fetch then fails loudly instead of quietly returning empty.
    Pass ``responses={"income": df, ...}`` to serve endpoints; anything unmapped
    comes back as an empty frame, which is how the real provider degrades on a
    capability the source lacks.
    """
    cfg = config or ScreenerConfig()
    if tmp_path:
        cfg = ScreenerConfig(**{**cfg.to_dict(), "cache_dir": str(tmp_path / "cache")})
    return make_screener(responses, config=cfg)


def _merged_mock_df() -> pd.DataFrame:
    """Load and merge stock_basic + daily_basic mock data."""
    sb = _load_bulk_mock("stock_basic_bulk.json")
    db = _load_bulk_mock("daily_basic_bulk.json")
    return sb.merge(db, on="ts_code", how="inner")


class TestScreenerCache:
    """``ScreenerCache`` reached through its old import path.

    The class itself moved to ``cache_utils`` and is re-exported here, so these
    cases are about the path still resolving and behaving — the exhaustive
    behaviour suite lives in test_cache_utils.py.

    Stores are Parquet-backed and ``put`` swallows write errors on purpose, so
    without pyarrow every store is a silent no-op and the "is None" assertions
    below would pass for the wrong reason. Those cases skip instead.
    """

    def test_reexport_is_the_canonical_class(self):
        """The old and new import paths must be the same object, not a copy."""
        from cache_utils import ScreenerCache as Canonical
        from screener_core import ScreenerCache as ReExported
        assert ReExported is Canonical

    def test_put_and_get(self, tmp_path):
        pytest.importorskip("pyarrow")
        from screener_core import ScreenerCache
        cache = ScreenerCache(str(tmp_path / "cache"))
        df = pd.DataFrame({"a": [1, 2, 3]})
        cache.put("test_key", df)
        result = cache.get("test_key", ttl_seconds=3600)
        assert result is not None
        assert len(result) == 3

    def test_get_expired(self, tmp_path):
        pytest.importorskip("pyarrow")
        from screener_core import ScreenerCache
        cache = ScreenerCache(str(tmp_path / "cache"))
        df = pd.DataFrame({"a": [1]})
        cache.put("test_key", df)
        # Stored, then read back with TTL=0 → expired.
        assert cache.get("test_key", ttl_seconds=3600) is not None
        result = cache.get("test_key", ttl_seconds=0)
        assert result is None

    def test_get_missing(self, tmp_path):
        from screener_core import ScreenerCache
        cache = ScreenerCache(str(tmp_path / "cache"))
        result = cache.get("nonexistent", ttl_seconds=3600)
        assert result is None

    def test_invalidate(self, tmp_path):
        pytest.importorskip("pyarrow")
        from screener_core import ScreenerCache
        cache = ScreenerCache(str(tmp_path / "cache"))
        df = pd.DataFrame({"a": [1]})
        cache.put("test_key", df)
        assert cache.get("test_key", ttl_seconds=3600) is not None
        cache.invalidate("test_key")
        result = cache.get("test_key", ttl_seconds=3600)
        assert result is None

    def test_clear(self, tmp_path):
        pytest.importorskip("pyarrow")
        from screener_core import ScreenerCache
        cache = ScreenerCache(str(tmp_path / "cache"))
        cache.put("k1", pd.DataFrame({"a": [1]}))
        cache.put("k2", pd.DataFrame({"b": [2]}))
        assert cache.get("k1", 3600) is not None
        cache.clear()
        assert cache.get("k1", 3600) is None
        assert cache.get("k2", 3600) is None


class TestTier1BulkData:
    """Tests for _tier1_bulk_data and _get_latest_trade_date."""

    def test_get_latest_trade_date(self, tmp_path):
        cal_df = pd.DataFrame({
            "cal_date": ["20260306", "20260307", "20260308"],
            "is_open": [1, 0, 0],
        })
        screener = _make_screener(tmp_path, responses={"trade_cal": cal_df})
        result = screener._get_latest_trade_date()
        assert result == "20260306"

    def test_trade_date_before_7pm(self, tmp_path):
        """Before 19:00, should use yesterday to avoid incomplete daily_basic data."""
        from datetime import datetime as real_datetime, timedelta

        # Friday 2026-03-06 at 14:00 (before 19:00)
        fake_now = real_datetime(2026, 3, 6, 14, 0, 0)
        cal_df = pd.DataFrame({
            "cal_date": ["20260302", "20260303", "20260304", "20260305"],
            "is_open": [1, 1, 1, 1],
        })
        screener = _make_screener(tmp_path, responses={"trade_cal": cal_df})

        with patch("screener_core.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            mock_dt.side_effect = lambda *a, **kw: real_datetime(*a, **kw)
            result = screener._get_latest_trade_date()

        # Should NOT return 20260306 (today); should use previous trade date
        assert result == "20260305"
        # Verify end_date passed to trade_cal is yesterday (20260305)
        assert screener._provider.calls_to("trade_cal")[0]["end_date"] == "20260305"

    def test_trade_date_after_7pm(self, tmp_path):
        """After 19:00, today's data is ready so today should be included."""
        from datetime import datetime as real_datetime, timedelta

        # Friday 2026-03-06 at 20:00 (after 19:00)
        fake_now = real_datetime(2026, 3, 6, 20, 0, 0)
        cal_df = pd.DataFrame({
            "cal_date": ["20260303", "20260304", "20260305", "20260306"],
            "is_open": [1, 1, 1, 1],
        })
        screener = _make_screener(tmp_path, responses={"trade_cal": cal_df})

        with patch("screener_core.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            mock_dt.side_effect = lambda *a, **kw: real_datetime(*a, **kw)
            result = screener._get_latest_trade_date()

        # Should return today since it's after 19:00
        assert result == "20260306"
        assert screener._provider.calls_to("trade_cal")[0]["end_date"] == "20260306"

    def test_tier1_bulk_data_merge(self, tmp_path):
        screener = _make_screener(tmp_path, responses={
            "trade_cal": pd.DataFrame({"cal_date": ["20260306"], "is_open": [1]}),
            "stock_basic": _load_bulk_mock("stock_basic_bulk.json"),
            "daily_basic": _load_bulk_mock("daily_basic_bulk.json"),
        })
        result = screener._tier1_bulk_data(force_refresh=True)
        assert len(result) == 10
        assert "name" in result.columns
        assert "pe_ttm" in result.columns

    def test_bulk_data_requests_each_endpoint_once(self, tmp_path):
        """One universe pass costs three requests: trade_cal, stock_basic, daily_basic.

        A 4000-stock pass is the screener's cheap half by design; if a refactor
        moved either bulk fetch inside a per-stock loop the count is what notices.
        """
        screener = _make_screener(tmp_path, responses={
            "trade_cal": pd.DataFrame({"cal_date": ["20260306"], "is_open": [1]}),
            "stock_basic": _load_bulk_mock("stock_basic_bulk.json"),
            "daily_basic": _load_bulk_mock("daily_basic_bulk.json"),
        })
        screener._tier1_bulk_data(force_refresh=True)
        assert screener._provider.called == ["trade_cal", "stock_basic", "daily_basic"]


# ============================================================
# Feature #98: Tier 1 Filter
# ============================================================


class TestTier1Filter:
    """Tests for _tier1_filter: each filter individually."""

    def _get_screener(self, tmp_path):
        return _make_screener(tmp_path)

    def test_removes_st_stocks(self, tmp_path):
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        names = result["name"].tolist()
        assert not any("ST" in n for n in names)

    def test_removes_new_ipo(self, tmp_path):
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        # 301234 listed 2025-01-01 (< 3 years from 2026-03-08)
        assert "301234.SZ" not in result["ts_code"].values

    def test_removes_low_market_cap(self, tmp_path):
        """circ_mv < 50000 万 (5亿) should be removed.

        The gate reads 流通市值, not 总市值 — the whole-market snapshot has no share
        count to derive total_mv from — so the total_mv column here is deliberately
        large enough to pass a 总市值 gate and must not save the row.
        """
        screener = self._get_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["小盘股"],
            "industry": ["测试"], "list_date": ["20100101"],
            "close": [5.0], "pe_ttm": [10.0], "pb": [1.5],
            "total_mv": [600000], "circ_mv": [20000],
            "dv_ttm": [2.0], "turnover_rate": [0.5],
        })
        result = screener._tier1_filter(df)
        assert len(result) == 0

    def test_turnover_gate_is_gone(self, tmp_path):
        """A near-illiquid row now survives Tier 1 — 换手率 has no source.

        Was ``test_removes_low_turnover``. 换手率 needs a free-float share count,
        which the whole-market snapshot does not carry, so the gate was removed
        rather than fed a zero. Pinning the survival is the point: scoring the
        missing input as zero would silently drop every name instead, and the two
        outcomes are indistinguishable from a passing "removes low turnover" test.
        """
        screener = self._get_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["僵尸股"],
            "industry": ["测试"], "list_date": ["20100101"],
            "close": [5.0], "pe_ttm": [10.0], "pb": [1.5],
            "total_mv": [500000], "circ_mv": [400000],
            "dv_ttm": [2.0], "turnover_rate": [0.05],
        })
        result = screener._tier1_filter(df)
        assert list(result["ts_code"]) == ["A.SH"]

    def test_turnover_column_is_not_required(self, tmp_path):
        """Tier 1 must not touch turnover_rate at all — absent column included."""
        screener = self._get_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["无换手率字段"],
            "industry": ["测试"], "list_date": ["20100101"],
            "close": [5.0], "pe_ttm": [10.0], "pb": [1.5],
            "circ_mv": [400000],
        })
        result = screener._tier1_filter(df)
        assert list(result["ts_code"]) == ["A.SH"]

    def test_removes_negative_pb(self, tmp_path):
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        # 000666 has PB = -0.30
        assert "000666.SZ" not in result["ts_code"].values

    def test_removes_high_pb(self, tmp_path):
        screener = self._get_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["高PB"],
            "industry": ["测试"], "list_date": ["20100101"],
            "close": [100.0], "pe_ttm": [20.0], "pb": [15.0],
            "total_mv": [500000], "circ_mv": [400000],
            "dv_ttm": [1.0], "turnover_rate": [0.5],
        })
        result = screener._tier1_filter(df)
        assert len(result) == 0

    def test_dividend_gate_moved_out_of_tier1(self, tmp_path):
        """A zero-dividend row survives Tier 1 — the gate now lives in Tier 2.

        Was ``test_removes_zero_dividend``, which passed by accident after the
        move: both stocks it named were also excluded for other reasons (ST, IPO
        age), so it would have stayed green with the dividend gate deleted outright
        rather than relocated. This row is clean on every other gate, so only the
        dividend rule could remove it.
        """
        screener = self._get_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["不分红"],
            "industry": ["测试"], "list_date": ["20100101"],
            "close": [5.0], "pe_ttm": [10.0], "pb": [1.5],
            "total_mv": [500000], "circ_mv": [400000],
            "dv_ttm": [0.0], "turnover_rate": [0.5],
        })
        result = screener._tier1_filter(df)
        assert list(result["ts_code"]) == ["A.SH"]

    def test_tier2_reapplies_the_dividend_gate(self, tmp_path):
        """_check_dividend rejects a stock with no payout and accepts one with.

        The other half of the move: Tier 1 letting the row through is only correct
        if something downstream still stops it.
        """
        no_div = _make_screener(tmp_path, responses={})
        passed, metrics = no_div._check_dividend("A.SH", close=5.0)
        assert not passed
        assert metrics["dv_ttm"] is None

        paid = _make_screener(tmp_path, responses={"dividend": pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": [datetime.now().strftime("%Y%m%d")],
            "cash_div_tax": [0.25],
        })})
        passed, metrics = paid._check_dividend("A.SH", close=5.0)
        assert passed
        assert metrics["dv_ttm"] == pytest.approx(5.0)  # 0.25 / 5.00 → 5%

    def test_dual_channel_pe(self, tmp_path):
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        if not result.empty:
            main = result[result["channel"] == "main"]
            obs = result[result["channel"] == "observation"]
            # All main channel PE should be > 0 and <= 50
            if not main.empty:
                assert (main["pe_ttm"] > 0).all()
                assert (main["pe_ttm"] <= 50).all()
            # Observation channel PE should be NaN (loss-making)
            if not obs.empty:
                assert obs["pe_ttm"].isna().all()

    def test_high_pe_excluded_from_main(self, tmp_path):
        """PE > 50 should be excluded from main channel."""
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        # 688981 has pe_ttm=55 — should not be in result (also has low dv_ttm=0.20)
        main = result[result["channel"] == "main"]
        if not main.empty:
            assert (main["pe_ttm"] <= 50).all()

    def test_observation_channel_limit(self, tmp_path):
        cfg = ScreenerConfig(obs_channel_limit=1)
        screener = _make_screener(tmp_path, config=cfg)
        # Create data with multiple NaN PE stocks (Tushare returns NaN for loss-making)
        df = pd.DataFrame({
            "ts_code": ["A.SH", "B.SH", "C.SH"],
            "name": ["亏损1", "亏损2", "亏损3"],
            "industry": ["测试", "测试", "测试"],
            "list_date": ["20100101", "20100101", "20100101"],
            "close": [10.0, 20.0, 30.0],
            "pe_ttm": [float("nan"), float("nan"), float("nan")],
            "pb": [1.0, 2.0, 3.0],
            "total_mv": [500000, 800000, 300000],
            "circ_mv": [400000, 700000, 250000],
            "dv_ttm": [1.0, 2.0, 0.5],
            "turnover_rate": [0.5, 0.6, 0.3],
        })
        result = screener._tier1_filter(df)
        obs = result[result["channel"] == "observation"]
        assert len(obs) <= 1

    def test_filter_preserves_columns(self, tmp_path):
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        if not result.empty:
            assert "channel" in result.columns
            assert "ts_code" in result.columns
            assert "pe_ttm" in result.columns

    def test_empty_input(self, tmp_path):
        screener = self._get_screener(tmp_path)
        result = screener._tier1_filter(pd.DataFrame())
        assert result.empty

    def test_excludes_banks_by_default(self, tmp_path):
        """Default include_bank=False should exclude 银行 industry stocks."""
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        passed_industries = result["industry"].tolist()
        assert "银行" not in passed_industries

    def test_includes_banks_when_enabled(self, tmp_path):
        """include_bank=True should keep bank stocks."""
        cfg = ScreenerConfig(include_bank=True)
        screener = _make_screener(tmp_path, config=cfg)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        passed_industries = result["industry"].tolist()
        assert "银行" in passed_industries

    def test_excludes_insurance_and_brokers_by_default(self, tmp_path):
        """The 金融 three pillars are all excluded by default, not just banks."""
        screener = self._get_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["B.SH", "C.SH", "D.SH"],
            "name": ["保险公司", "证券公司", "制造公司"],
            "industry": ["保险", "证券", "通用设备"],
            "list_date": ["20100101"] * 3,
            "close": [5.0] * 3, "pe_ttm": [10.0] * 3, "pb": [1.5] * 3,
            "circ_mv": [400000] * 3,
        })
        result = screener._tier1_filter(df)
        assert list(result["ts_code"]) == ["D.SH"]

    def test_custom_exclude_industries(self, tmp_path):
        """An explicit list replaces the default set (银行 comes back)."""
        cfg = ScreenerConfig(exclude_industries=("白酒",))
        screener = _make_screener(tmp_path, config=cfg)
        df = pd.DataFrame({
            "ts_code": ["E.SH", "F.SH"],
            "name": ["白酒公司", "银行公司"],
            "industry": ["白酒", "银行"],
            "list_date": ["20100101"] * 2,
            "close": [5.0] * 2, "pe_ttm": [10.0] * 2, "pb": [1.5] * 2,
            "circ_mv": [400000] * 2,
        })
        result = screener._tier1_filter(df)
        assert list(result["ts_code"]) == ["F.SH"]

    def test_include_bank_keeps_banks_but_still_drops_insurers(self, tmp_path):
        """include_bank only re-admits 银行; 保险/证券 stay excluded."""
        cfg = ScreenerConfig(include_bank=True)
        screener = _make_screener(tmp_path, config=cfg)
        df = pd.DataFrame({
            "ts_code": ["G.SH", "H.SH"],
            "name": ["银行公司", "保险公司"],
            "industry": ["银行", "保险"],
            "list_date": ["20100101"] * 2,
            "close": [5.0] * 2, "pe_ttm": [10.0] * 2, "pb": [1.5] * 2,
            "circ_mv": [400000] * 2,
        })
        result = screener._tier1_filter(df)
        assert list(result["ts_code"]) == ["G.SH"]

    def test_full_mock_filter_results(self, tmp_path):
        """With mock data, verify expected stocks pass/fail."""
        screener = self._get_screener(tmp_path)
        df = _merged_mock_df()
        result = screener._tier1_filter(df)
        passed_codes = set(result["ts_code"].values)
        # Main channel: 600887 (PE=18.5, dv>0), 000858 (PE=20, dv>0),
        #   300750 (PE=35, dv=0.80), 600519 (PE=25, PB=8.5≤10, dv>0)
        # Observation: 600100 (PE=NaN, loss-making → obs channel)
        # Excluded: 000666 (ST + neg PB + low mkt cap), 301234 (new IPO, dv=0 but PE valid)
        # Excluded: 601398, 000001 (银行, excluded by default)
        # Excluded: 688981 (PE=55 >50, dv=0.20 but PE too high → neither channel)
        assert "000666.SZ" not in passed_codes
        assert "301234.SZ" not in passed_codes
        assert "601398.SH" not in passed_codes
        assert "000001.SZ" not in passed_codes
        # 600100 should be in observation channel (NaN PE)
        assert "600100.SH" in passed_codes
        obs = result[result["channel"] == "observation"]
        assert "600100.SH" in obs["ts_code"].values


# ============================================================
# Feature #99: Tier 1 Rank & Cut
# ============================================================


class TestTier1RankAndCut:
    """Tests for _tier1_rank_and_cut."""

    def test_sort_order(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH", "B.SH", "C.SH"],
            "channel": ["main", "main", "main"],
            "pe_ttm": [10.0, 20.0, 30.0],
            "pb": [2.0, 3.0, 4.0],
            "dv_ttm": [5.0, 3.0, 1.0],
            "total_mv": [100000, 200000, 300000],
        })
        result = screener._tier1_rank_and_cut(df)
        # A.SH should rank highest (lowest PE, PB + highest div)
        assert result.iloc[0]["ts_code"] == "A.SH"
        assert "tier1_score" in result.columns

    def test_channel_merge(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH", "B.SH", "C.SH"],
            "channel": ["main", "main", "observation"],
            "pe_ttm": [10.0, 20.0, -5.0],
            "pb": [2.0, 3.0, 1.5],
            "dv_ttm": [5.0, 3.0, 2.0],
            "total_mv": [100000, 200000, 300000],
        })
        result = screener._tier1_rank_and_cut(df)
        assert len(result) == 3
        assert "C.SH" in result["ts_code"].values

    def test_cutoff_at_limit(self, tmp_path):
        cfg = ScreenerConfig(tier2_main_limit=2)
        screener = _make_screener(tmp_path, config=cfg)
        df = pd.DataFrame({
            "ts_code": [f"S{i}.SH" for i in range(5)],
            "channel": ["main"] * 5,
            "pe_ttm": [10.0, 15.0, 20.0, 25.0, 30.0],
            "pb": [2.0] * 5,
            "dv_ttm": [5.0, 4.0, 3.0, 2.0, 1.0],
            "total_mv": [100000] * 5,
        })
        result = screener._tier1_rank_and_cut(df)
        main = result[result["channel"] == "main"]
        assert len(main) <= 2

    def test_observation_gets_zero_score(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH", "B.SH"],
            "channel": ["main", "observation"],
            "pe_ttm": [10.0, -5.0],
            "pb": [2.0, 1.5],
            "dv_ttm": [5.0, 2.0],
            "total_mv": [100000, 300000],
        })
        result = screener._tier1_rank_and_cut(df)
        obs = result[result["channel"] == "observation"]
        assert (obs["tier1_score"] == 0.0).all()

    def test_empty_input(self, tmp_path):
        screener = _make_screener(tmp_path)
        result = screener._tier1_rank_and_cut(pd.DataFrame())
        assert result.empty


# ============================================================
# Feature #100: Tier 2 Hard Vetoes (no longer evaluable)
# ============================================================


class TestTier2HardVetoes:
    """``_check_hard_vetoes`` is now a documented no-op.

    The 股权质押比例 and 审计意见 vetoes had no endpoint in the new data source, so
    neither can be evaluated. The seam is kept — and named in ``skipped_vetoes`` —
    precisely so the gap stays visible: a screener that silently passes every stock
    reads as "no stock had a pledge problem", which is a much worse failure than an
    admitted blind spot. These tests pin the admission, not the veto.
    """

    def test_passes_without_requesting_anything(self, tmp_path):
        """No pledge/audit request is made — the provider double would raise."""
        screener = _make_screener(tmp_path)  # refuses any request
        passed, reason = screener._check_hard_vetoes("A.SH")
        assert passed
        assert reason == ""

    def test_skipped_vetoes_are_named(self, tmp_path):
        """The two dropped vetoes must be enumerated for the run report."""
        screener = _make_screener(tmp_path)
        assert "股权质押比例" in screener.skipped_vetoes
        assert "审计意见" in screener.skipped_vetoes

    def test_pledge_and_audit_data_cannot_flip_the_result(self, tmp_path):
        """Even served a damning pledge ratio and a qualified opinion, it passes.

        Guards against a half-restored veto: if someone re-wires the pledge check
        without a real endpoint behind it, this test and ``skipped_vetoes`` have to
        be updated together, which is the point where the run report gets fixed too.
        """
        screener = _make_screener(tmp_path, responses={
            "pledge_stat": pd.DataFrame({
                "ts_code": ["A.SH"], "end_date": ["20251231"],
                "pledge_count": [5], "pledge_ratio": [85.0],
            }),
            "fina_audit": pd.DataFrame({
                "ts_code": ["A.SH"], "end_date": ["20251231"],
                "audit_result": ["保留意见"],
            }),
        })
        passed, reason = screener._check_hard_vetoes("A.SH")
        assert passed
        assert reason == ""
        assert screener._provider.calls == []


# ============================================================
# Feature #101: Tier 2 Financial Quality
# ============================================================


class TestTier2FinancialQuality:
    """Tests for _check_financial_quality."""

    def _make_fina_df(self, roe=15.0, gm=30.0, debt=50.0, profit_dedt=1e8):
        return pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "roe_waa": [roe], "grossprofit_margin": [gm],
            "debt_to_assets": [debt], "profit_dedt": [profit_dedt],
        })

    def test_good_stock_passes(self, tmp_path):
        screener = _make_screener(
            tmp_path, responses={"fina_indicator": self._make_fina_df()})
        passed, metrics = screener._check_financial_quality("A.SH")
        assert passed
        assert metrics["roe_waa"] == 15.0

    def test_low_roe_fails(self, tmp_path):
        screener = _make_screener(
            tmp_path, responses={"fina_indicator": self._make_fina_df(roe=5.0)})
        passed, metrics = screener._check_financial_quality("A.SH")
        assert not passed

    def test_low_gross_margin_fails(self, tmp_path):
        screener = _make_screener(
            tmp_path, responses={"fina_indicator": self._make_fina_df(gm=10.0)})
        passed, metrics = screener._check_financial_quality("A.SH")
        assert not passed

    def test_high_debt_fails(self, tmp_path):
        screener = _make_screener(
            tmp_path, responses={"fina_indicator": self._make_fina_df(debt=80.0)})
        passed, metrics = screener._check_financial_quality("A.SH")
        assert not passed

    @staticmethod
    def _obs_responses(fina_df, cf_df, income_df):
        """Endpoint map for the observation-channel cases.

        Anything not listed comes back empty from the provider double, which is the
        same fallthrough the old ``_mock_call`` router provided.
        """
        return {"fina_indicator": fina_df, "cashflow": cf_df, "income": income_df}

    def test_observation_channel_fcf_quality_passes(self, tmp_path):
        """Obs channel passes with positive OCF, FCF margin, and FCF consistency."""
        fina_df = self._make_fina_df(roe=2.0, gm=20.0, debt=50.0, profit_dedt=-1e7)
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 5,
            "end_date": ["20251231", "20241231", "20231231", "20221231", "20211231"],
            "n_cashflow_act": [5e9, 4e9, 3e9, 2e9, 1e9],
            "c_pay_acq_const_fiolta": [2e9, 1.5e9, 1e9, 1e9, 0.5e9],
        })
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "revenue": [20e9],
        })
        screener = _make_screener(
            tmp_path, responses=self._obs_responses(fina_df, cf_df, income_df))
        passed, metrics = screener._check_financial_quality("A.SH", channel="observation")
        assert passed
        assert metrics.get("fcf_margin") is not None
        assert metrics["fcf_margin"] > 0

    def test_observation_channel_negative_ocf_fails(self, tmp_path):
        """Obs channel fails when OCF is negative."""
        fina_df = self._make_fina_df(roe=2.0, gm=20.0, debt=50.0)
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": ["20251231"],
            "n_cashflow_act": [-1e9],
            "c_pay_acq_const_fiolta": [5e8],
        })
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "revenue": [10e9],
        })
        screener = _make_screener(
            tmp_path, responses=self._obs_responses(fina_df, cf_df, income_df))
        passed, _ = screener._check_financial_quality("A.SH", channel="observation")
        assert not passed

    def test_observation_channel_low_fcf_consistency_fails(self, tmp_path):
        """Obs channel fails when FCF is positive in < 2 of 5 years."""
        fina_df = self._make_fina_df(roe=2.0, gm=20.0, debt=50.0)
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 5,
            "end_date": ["20251231", "20241231", "20231231", "20221231", "20211231"],
            "n_cashflow_act": [5e9, -1e9, -2e9, -1e9, -3e9],
            "c_pay_acq_const_fiolta": [2e9, 1e9, 1e9, 1e9, 1e9],
        })
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "revenue": [20e9],
        })
        screener = _make_screener(
            tmp_path, responses=self._obs_responses(fina_df, cf_df, income_df))
        passed, _ = screener._check_financial_quality("A.SH", channel="observation")
        assert not passed  # Only 1 of 5 years has positive FCF < min 2

    def test_observation_channel_negative_fcf_margin_fails(self, tmp_path):
        """Obs channel fails when FCF margin is negative (capex > OCF)."""
        fina_df = self._make_fina_df(roe=2.0, gm=20.0, debt=50.0)
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "n_cashflow_act": [3e9, 2e9, 2e9],
            "c_pay_acq_const_fiolta": [5e9, 4e9, 3e9],
        })
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "revenue": [20e9],
        })
        screener = _make_screener(
            tmp_path, responses=self._obs_responses(fina_df, cf_df, income_df))
        passed, _ = screener._check_financial_quality("A.SH", channel="observation")
        assert not passed  # FCF margin = (3e9 - 5e9) / 20e9 = -10% < 0%

    def test_empty_data_fails(self, tmp_path):
        """Every endpoint empty → the gate fails closed rather than passing."""
        screener = _make_screener(tmp_path, responses={})
        passed, _ = screener._check_financial_quality("A.SH")
        assert not passed


# ============================================================
# Feature #102: Factor 2 Penetration Return
# ============================================================


class TestFactor2Metrics:
    """Tests for _extract_factor2_metrics.

    Rf is no longer fetched — the API has no government-bond curve, so it comes
    from ``config.get_risk_free_rate()`` (env ``FUYAO_RISK_FREE_RATE``). Most cases
    below therefore pre-seed ``_rf_cache`` to keep the arithmetic assertions
    independent of that setting; ``test_rf_comes_from_config`` covers the wiring.
    """

    def test_basic_computation(self, tmp_path):
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "n_income_attr_p": [1e9, 9e8, 8e8],  # yuan
            "basic_eps": [1.0, 0.9, 0.8],        # yuan/share
            "non_oper_income": [5e7, 4e7, 3e7],
            "oth_income": [2e7, 1e7, 1e7],
            "asset_disp_income": [1e7, 0, 0],
        })
        div_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "cash_div_tax": [0.5, 0.45, 0.40],  # yuan/share, pre-tax
        })
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "n_cashflow_act": [1.5e9, 1.3e9, 1.1e9],  # OCF in yuan
            "c_pay_acq_const_fiolta": [3e8, 2.5e8, 2e8],  # capex in yuan
            "depr_fa_coga_dpba": [0, 0, 0], "amort_intang_assets": [0, 0, 0],
            "lt_amort_deferred_exp": [0, 0, 0],
        })

        screener = _make_screener(tmp_path, responses={
            "income": income_df, "dividend": div_df, "cashflow": cf_df,
        })
        screener._rf_cache = 2.5  # Rf = 2.5%
        # total_mv_wan = 50000 万元 → market cap = 5亿元 = 500百万元
        result = screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
        assert result["Rf"] == 2.5
        assert result["II"] == max(3.5, 2.5 + 2.0)  # 4.5
        # M = mean of 每股分红 ÷ 基本每股收益: 0.5/1.0, 0.45/0.9, 0.40/0.8 → all 50%
        assert abs(result["M"] - 50.0) < 0.01
        assert result["AA"] is not None
        assert result["R"] is not None

        # Verify AA = (OCF + V1 - V_deduct - |Capex|) / 1e6
        # OCF=1.5e9, V1=1e7, V_deduct=5e7+2e7=7e7, Capex=3e8
        # AA = (1.5e9 + 1e7 - 7e7 - 3e8) / 1e6 = (1.5e9 - 3.6e8) / 1e6 = 1140
        expected_AA = (1.5e9 + 1e7 - 7e7 - 3e8) / 1e6
        assert abs(result["AA"] - expected_AA) < 0.01

    def test_payout_sums_multiple_dividend_events(self, tmp_path):
        """Two ex-dividend events in one year are one payout, not two halves.

        The source emits one row per event with the report period *inferred* from
        the ex-date, so a year can legitimately carry two rows. Overwriting instead
        of summing would report this company at 20% and fail the 分红 screen it
        should pass.
        """
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": ["20251231"],
            "n_income_attr_p": [1e9],
            "basic_eps": [1.0],
            "non_oper_income": [0], "oth_income": [0], "asset_disp_income": [0],
        })
        div_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 2,
            "end_date": ["20251231", "20251231"],
            "cash_div_tax": [0.20, 0.15],
        })
        screener = _make_screener(tmp_path, responses={
            "income": income_df, "dividend": div_df,
        })
        screener._rf_cache = 2.5
        result = screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
        assert abs(result["M"] - 35.0) < 0.01

    def test_payout_is_none_without_eps(self, tmp_path):
        """No ``basic_eps`` means no payout ratio — not a zero that fails the screen.

        A cached ``income`` frame written before ``basic_eps`` joined the requested
        fields lands here, so the distinction matters: M=None is 「数据缺失」, M=0
        would be a company that pays nothing.
        """
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": ["20251231"],
            "n_income_attr_p": [1e9],
            "non_oper_income": [0], "oth_income": [0], "asset_disp_income": [0],
        })
        div_df = pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": ["20251231"],
            "cash_div_tax": [0.5],
        })
        screener = _make_screener(tmp_path, responses={
            "income": income_df, "dividend": div_df,
        })
        screener._rf_cache = 2.5
        result = screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
        assert result["M"] is None

    def test_missing_cashflow_returns_none(self, tmp_path):
        """If cashflow data is empty, AA=None and R=None."""
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": ["20251231"],
            "n_income_attr_p": [1e9],
            "basic_eps": [1.0],
            "non_oper_income": [5e7],
            "oth_income": [2e7],
            "asset_disp_income": [1e7],
        })
        div_df = pd.DataFrame({
            "ts_code": ["A.SH"],
            "end_date": ["20251231"],
            "cash_div_tax": [0.5],
        })

        # cashflow unmapped → empty frame, same as the old router's fallthrough.
        screener = _make_screener(tmp_path, responses={
            "income": income_df, "dividend": div_df,
        })
        screener._rf_cache = 2.5
        result = screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
        assert result["AA"] is None
        assert result["R"] is None

    def test_rf_comes_from_config_not_the_api(self, tmp_path):
        """Rf is read from ``get_risk_free_rate`` once and cached on the screener.

        Was ``test_rf_cached_globally``, which served a ``yc_cb`` bond curve and
        asserted the yield ended up in ``_rf_cache``. That endpoint has no
        counterpart in the new source, so the meaningful assertion is now twofold:
        the value comes from config, and no rate endpoint is requested at all.
        """
        screener = _make_screener(tmp_path, responses={})
        with patch("screener_core.get_risk_free_rate", return_value=(2.8, True)) as rf:
            screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
            assert screener._rf_cache == 2.8
            # A second stock reuses the cached value rather than re-reading config.
            screener._extract_factor2_metrics("B.SH", total_mv_wan=50000)
        assert rf.call_count == 1
        assert "yc_cb" not in screener._provider.called

    def test_rf_default_when_unconfigured(self, tmp_path):
        """With no env override, Rf is the documented default and II floors at 3.5.

        The autouse ``_isolate_env_file`` fixture guarantees ``FUYAO_RISK_FREE_RATE``
        is unset here, so this pins the fallback an operator gets before they
        configure anything — the number that will otherwise silently drive §II.
        """
        from config import DEFAULT_RISK_FREE_RATE

        screener = _make_screener(tmp_path, responses={})
        result = screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
        assert result["Rf"] == DEFAULT_RISK_FREE_RATE
        assert result["II"] == max(3.5, DEFAULT_RISK_FREE_RATE + 2.0)

    def test_missing_dividend_no_crash(self, tmp_path):
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "n_income_attr_p": [1e9],
            "non_oper_income": [0], "oth_income": [0],
            "asset_disp_income": [0],
        })

        # dividend and cashflow unmapped → empty.
        screener = _make_screener(tmp_path, responses={"income": income_df})
        screener._rf_cache = 2.5
        result = screener._extract_factor2_metrics("A.SH", total_mv_wan=50000)
        assert result["M"] is None
        assert result["R"] is None


# ============================================================
# Feature #103: Factor 4 Valuation Metrics
# ============================================================


class TestFactor4Metrics:
    """Tests for _extract_factor4_metrics."""

    def _make_mock_data(self):
        income_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "operate_profit": [5e9], "finance_exp": [2e8],
            "n_income_attr_p": [4e9],
        })
        bs_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "money_cap": [3e9], "trad_asset": [1e9],
            "st_borr": [5e8], "lt_borr": [2e9],
            "bond_payable": [0], "non_cur_liab_due_1y": [3e8],
            "goodwill": [1e8], "total_assets": [3e10],
            "total_hldr_eqy_exc_min_int": [1.5e10],
        })
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 5,
            "end_date": ["20251231", "20241231", "20231231", "20221231", "20211231"],
            "n_cashflow_act": [6e9, 5.5e9, 5e9, 4.5e9, 4e9],
            "c_pay_acq_const_fiolta": [2e9, 1.8e9, 1.6e9, 1.5e9, 1.4e9],
            "depr_fa_coga_dpba": [8e8, 7e8, 6e8, 5e8, 4e8],
            "amort_intang_assets": [1e8, 1e8, 1e8, 1e8, 1e8],
            "lt_amort_deferred_exp": [5e7, 5e7, 5e7, 5e7, 5e7],
        })
        return income_df, bs_df, cf_df

    @staticmethod
    def _responses(inc, bs, cf, fi=None):
        """Endpoint map for Factor 4. ``fi`` omitted → fina_indicator comes back
        empty, which is the manual-computation path."""
        responses = {"income": inc, "balancesheet": bs, "cashflow": cf}
        if fi is not None:
            responses["fina_indicator"] = fi
        return responses

    def test_ev_ebitda_computation(self, tmp_path):
        inc, bs, cf = self._make_mock_data()
        screener = _make_screener(tmp_path, responses=self._responses(inc, bs, cf))
        # total_mv_wan = 2e7 万元 → mkt_cap = 2e11 yuan = 200000 百万元
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        assert "ev_ebitda" in result
        assert result["ev_ebitda"] > 0

    def test_fcf_yield_positive(self, tmp_path):
        inc, bs, cf = self._make_mock_data()
        screener = _make_screener(tmp_path, responses=self._responses(inc, bs, cf))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        assert result.get("fcf_yield") is not None
        assert result["fcf_yield"] > 0

    def test_fcf_consistency(self, tmp_path):
        inc, bs, cf = self._make_mock_data()
        screener = _make_screener(tmp_path, responses=self._responses(inc, bs, cf))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        assert result.get("fcf_consistency") == 1.0  # all 5 years positive

    def test_fcf_margin_computation(self, tmp_path):
        """FCF margin = (OCF - Capex) / Revenue * 100."""
        inc, bs, cf = self._make_mock_data()
        inc["revenue"] = [10e9]  # 10 billion yuan
        screener = _make_screener(tmp_path, responses=self._responses(inc, bs, cf))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        # FCF = OCF(6e9) - Capex(2e9) = 4e9 → 4000 百万元
        # Revenue = 10e9 → 10000 百万元
        # FCF margin = 4000 / 10000 * 100 = 40%
        assert result.get("fcf_margin") is not None
        assert abs(result["fcf_margin"] - 40.0) < 0.1

    def test_fcf_margin_no_revenue(self, tmp_path):
        """FCF margin is None when revenue is not available."""
        inc, bs, cf = self._make_mock_data()  # no revenue column
        screener = _make_screener(tmp_path, responses=self._responses(inc, bs, cf))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        assert result.get("fcf_margin") is None

    def test_goodwill_ratio(self, tmp_path):
        inc, bs, cf = self._make_mock_data()
        screener = _make_screener(tmp_path, responses=self._responses(inc, bs, cf))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        # goodwill=1e8 / total_assets=3e10 = 0.33%
        assert result.get("goodwill_ratio") is not None
        assert result["goodwill_ratio"] < 1.0

    def test_empty_data_no_crash(self, tmp_path):
        screener = _make_screener(tmp_path, responses={})
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)
        assert isinstance(result, dict)

    def test_precomputed_fina_indicator(self, tmp_path):
        """When fina_indicator has ebitda/netdebt/fcff, use pre-computed values."""
        inc, bs, cf = self._make_mock_data()

        # fina_indicator with pre-computed values (in yuan)
        fi_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "roe_waa": [15.0], "grossprofit_margin": [30.0],
            "debt_to_assets": [40.0], "profit_dedt": [3.8e9],
            "ebitda": [7.5e9], "fcff": [5e9], "netdebt": [-5e8],
            "interestdebt": [2.8e9],
        })

        screener = _make_screener(
            tmp_path, responses=self._responses(inc, bs, cf, fi_df))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)

        # EBITDA should use fina_indicator value: 7.5e9 / 1e6 = 7500
        assert abs(result["ebitda"] - 7500.0) < 0.01
        # FCF should use fina_indicator value: 5e9 / 1e6 = 5000
        assert abs(result["fcf"] - 5000.0) < 0.01
        # Net debt = -5e8 / 1e6 = -500 (net cash position)
        # EV = mkt_cap + net_debt = 200000 + (-500) = 199500
        assert abs(result["ev"] - 199500.0) < 0.01

    def test_fallback_when_fina_indicator_missing(self, tmp_path):
        """When fina_indicator lacks ebitda/netdebt/fcff, fall back to manual."""
        inc, bs, cf = self._make_mock_data()

        # fina_indicator WITHOUT pre-computed fields
        fi_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "roe_waa": [15.0], "grossprofit_margin": [30.0],
            "debt_to_assets": [40.0], "profit_dedt": [3.8e9],
        })

        screener = _make_screener(
            tmp_path, responses=self._responses(inc, bs, cf, fi_df))
        result = screener._extract_factor4_metrics("A.SH", close=100.0,
                                                    total_mv_wan=2e7)

        # Manual EBITDA: oper_profit(5e9) + fin_exp(2e8) + DA(9.5e8) all / 1e6
        manual_ebitda = 5e9/1e6 + 2e8/1e6 + (8e8 + 1e8 + 5e7)/1e6
        assert abs(result["ebitda"] - manual_ebitda) < 0.01
        # Manual FCF: ocf(6e9) - capex(2e9) / 1e6
        manual_fcf = (6e9 - 2e9) / 1e6
        assert abs(result["fcf"] - manual_fcf) < 0.01


# ============================================================
# Feature #104: Floor Price
# ============================================================


class TestFloorPrice:
    """Tests for _extract_floor_price."""

    def test_basic_computation(self, tmp_path):
        bs_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "money_cap": [5e9], "trad_asset": [1e9],
            "st_borr": [5e8], "lt_borr": [1e9],
            "bond_payable": [0], "non_cur_liab_due_1y": [2e8],
            "total_hldr_eqy_exc_min_int": [8e9],
        })
        cf_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "n_cashflow_act": [3e9, 2.5e9, 2e9],
            "c_pay_acq_const_fiolta": [1e9, 9e8, 8e8],
        })
        weekly_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "trade_date": ["20260101", "20250601", "20200101"],
            "close": [50.0, 45.0, 30.0],
        })
        div_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "cash_div_tax": [1.0, 0.9, 0.8],
        })

        screener = _make_screener(tmp_path, responses={
            "balancesheet": bs_df, "cashflow": cf_df,
            "weekly": weekly_df, "dividend": div_df,
        })
        screener._rf_cache = 2.5
        # close=50, total_mv_wan=100000 → total_shares = 100000*10000/50 = 2e7
        result = screener._extract_floor_price("A.SH", close=50.0,
                                                total_mv_wan=100000)
        assert "baselines" in result
        assert len(result["baselines"]) >= 3  # at least NLA, BVPS, 10yr_low
        assert result["composite_baseline"] is not None
        assert result["premium"] is not None

    def test_10yr_low_included(self, tmp_path):
        weekly_df = pd.DataFrame({
            "ts_code": ["A.SH"] * 2,
            "trade_date": ["20260101", "20200101"],
            "close": [50.0, 20.0],
        })

        screener = _make_screener(tmp_path, responses={"weekly": weekly_df})
        screener._rf_cache = None
        result = screener._extract_floor_price("A.SH", close=50.0,
                                                total_mv_wan=100000)
        method_names = [n for n, _ in result.get("baselines", [])]
        assert "10yr_low" in method_names

    def test_missing_data_partial_result(self, tmp_path):
        """Every endpoint empty → a dict with no baselines, not an exception."""
        screener = _make_screener(tmp_path, responses={})
        screener._rf_cache = None
        result = screener._extract_floor_price("A.SH", close=50.0,
                                                total_mv_wan=100000)
        assert isinstance(result, dict)


# ============================================================
# Feature #105: Composite Scoring
# ============================================================


class TestCompositeScoring:
    """Tests for _compute_rankings."""

    def test_percentile_ranking(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "roe_waa": [20.0, 15.0, 10.0, 5.0],
            "fcf_yield": [8.0, 6.0, 4.0, 2.0],
            "R": [5.0, 4.0, 3.0, 2.0],
            "ev_ebitda": [6.0, 8.0, 10.0, 12.0],
            "floor_premium": [10.0, 20.0, 30.0, 50.0],
        })
        result = screener._compute_rankings(df)
        assert "composite_score" in result.columns
        # First row should have highest score (best on all dimensions)
        assert result.iloc[0]["composite_score"] >= result.iloc[-1]["composite_score"]

    def test_sort_order(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "roe_waa": [5.0, 20.0, 10.0],
            "fcf_yield": [2.0, 8.0, 4.0],
            "R": [2.0, 5.0, 3.0],
            "ev_ebitda": [12.0, 6.0, 9.0],
            "floor_premium": [50.0, 10.0, 30.0],
        })
        result = screener._compute_rankings(df)
        scores = result["composite_score"].tolist()
        assert scores == sorted(scores, reverse=True)

    def test_handles_nan(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "roe_waa": [20.0, None, 10.0],
            "fcf_yield": [8.0, 6.0, None],
            "R": [5.0, None, 3.0],
            "ev_ebitda": [6.0, 8.0, None],
            "floor_premium": [10.0, None, 30.0],
        })
        result = screener._compute_rankings(df)
        assert len(result) == 3
        assert not result["composite_score"].isna().all()

    def test_empty_input(self, tmp_path):
        screener = _make_screener(tmp_path)
        result = screener._compute_rankings(pd.DataFrame())
        assert result.empty

    def test_weight_application(self, tmp_path):
        """Verify weights actually affect the scoring."""
        cfg = ScreenerConfig(weight_roe=1.0, weight_fcf_yield=0.0,
                             weight_penetration_r=0.0, weight_ev_ebitda=0.0,
                             weight_floor_premium=0.0)
        screener = _make_screener(tmp_path, config=cfg)
        df = pd.DataFrame({
            "roe_waa": [5.0, 20.0, 10.0],
            "fcf_yield": [100.0, 1.0, 50.0],  # should be ignored
            "R": [100.0, 1.0, 50.0],
            "ev_ebitda": [1.0, 100.0, 50.0],
            "floor_premium": [1.0, 100.0, 50.0],
        })
        result = screener._compute_rankings(df)
        # With 100% weight on ROE, highest ROE should win
        assert result.iloc[0]["roe_waa"] == 20.0


# ============================================================
# Feature #106: Pipeline & Export
# ============================================================


class TestPipelineAndExport:
    """Tests for run() and export methods."""

    def test_tier1_only_mode(self, tmp_path):
        screener = _make_screener(tmp_path, responses={
            "trade_cal": pd.DataFrame({"cal_date": ["20260306"], "is_open": [1]}),
            "stock_basic": _load_bulk_mock("stock_basic_bulk.json"),
            "daily_basic": _load_bulk_mock("daily_basic_bulk.json"),
        })
        result = screener.run(tier1_only=True)
        assert not result.empty
        assert "channel" in result.columns

    def test_csv_export(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["测试"],
            "composite_score": [0.85],
        })
        csv_path = str(tmp_path / "test.csv")
        screener.export_csv(df, csv_path)
        assert os.path.exists(csv_path)
        loaded = pd.read_csv(csv_path)
        assert len(loaded) == 1

    def test_html_export(self, tmp_path):
        screener = _make_screener(tmp_path)
        df = pd.DataFrame({
            "ts_code": ["A.SH"], "name": ["测试"],
            "composite_score": [0.85],
        })
        html_path = str(tmp_path / "test.html")
        screener.export_html(df, html_path)
        assert os.path.exists(html_path)
        with open(html_path, encoding="utf-8") as f:
            content = f.read()
        assert "龟龟选股器" in content

    def test_full_pipeline_mock(self, tmp_path):
        """End-to-end mock pipeline with tier2_limit=1.

        The old version of this test also served ``pledge_stat``, ``fina_audit``
        and ``yc_cb``. All three are gone: the first two vetoes are no longer
        evaluable and Rf is a configured constant, so serving them would have
        described a pipeline that no longer exists.
        """
        sb = _load_bulk_mock("stock_basic_bulk.json")
        db = _load_bulk_mock("daily_basic_bulk.json")

        fina_df = pd.DataFrame({
            "ts_code": ["600887.SH"], "end_date": ["20251231"],
            "roe_waa": [20.0], "grossprofit_margin": [35.0],
            "debt_to_assets": [45.0], "profit_dedt": [5e9],
        })
        income_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "operate_profit": [5e9, 4.5e9, 4e9],
            "finance_exp": [2e8, 1.5e8, 1e8],
            "n_income_attr_p": [4e9, 3.5e9, 3e9],
            "basic_eps": [2.0, 1.8, 1.6],
        })
        bs_df = pd.DataFrame({
            "ts_code": ["600887.SH"], "end_date": ["20251231"],
            "money_cap": [3e9], "trad_asset": [1e9],
            "st_borr": [5e8], "lt_borr": [2e9],
            "bond_payable": [0], "non_cur_liab_due_1y": [3e8],
            "goodwill": [1e8], "total_assets": [3e10],
            "total_hldr_eqy_exc_min_int": [1.5e10],
        })
        cf_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "n_cashflow_act": [6e9, 5.5e9, 5e9],
            "c_pay_acq_const_fiolta": [2e9, 1.8e9, 1.6e9],
            "depr_fa_coga_dpba": [8e8, 7e8, 6e8],
            "amort_intang_assets": [1e8, 1e8, 1e8],
            "lt_amort_deferred_exp": [5e7, 5e7, 5e7],
        })
        weekly_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "trade_date": ["20260101", "20250601", "20200101"],
            "close": [28.0, 25.0, 15.0],
        })
        div_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "cash_div_tax": [1.0, 0.9, 0.8],
        })

        screener = _make_screener(tmp_path, responses={
            "trade_cal": pd.DataFrame({"cal_date": ["20260306"], "is_open": [1]}),
            "stock_basic": sb,
            "daily_basic": db,
            "fina_indicator": fina_df,
            "income": income_df,
            "balancesheet": bs_df,
            "cashflow": cf_df,
            "weekly": weekly_df,
            "dividend": div_df,
        })
        result = screener.run(tier2_limit=1)
        # Should have at least 1 result (or 0 if all vetoed)
        assert isinstance(result, pd.DataFrame)

    def test_pipeline_does_not_request_dead_endpoints(self, tmp_path):
        """A full run must not reach for pledge_stat, fina_audit or yc_cb.

        Those three were live before the data-source change and each has no
        counterpart now. A stray call would be served an empty frame and quietly
        degrade a metric rather than fail, so the request log is what catches it.
        """
        screener = _make_screener(tmp_path, responses={
            "trade_cal": pd.DataFrame({"cal_date": ["20260306"], "is_open": [1]}),
            "stock_basic": _load_bulk_mock("stock_basic_bulk.json"),
            "daily_basic": _load_bulk_mock("daily_basic_bulk.json"),
        })
        screener.run(tier2_limit=1)

        for dead in ("pledge_stat", "fina_audit", "yc_cb"):
            assert dead not in screener._provider.called


# ============================================================
# Feature #108: Tier 2 Per-Stock Data Cache
# ============================================================


class TestTier2Cache:
    """Tests for _cached_call, _clear_stock_cache, and per-stock caching.

    Request counting goes through the injected provider rather than a mocked
    ``_safe_call``: the question here is "how many requests did this cost", and the
    provider is where a request actually leaves the screener — a count taken one
    layer up would still pass if ``_cached_call`` were rewired around ``_safe_call``.

    The disk-round-trip cases need pyarrow. ``ScreenerCache.put`` swallows write
    errors so a cold cache can never take a report down, which means without a
    Parquet engine every store is a silent no-op and "cache miss" assertions would
    pass for the wrong reason. Those cases skip instead.
    """

    @staticmethod
    def _income_df():
        return pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
            "n_income_attr_p": [4e9], "operate_profit": [5e9],
            "finance_exp": [2e8],
        })

    def test_cached_call_stores_to_disk(self, tmp_path):
        """First call writes to disk cache."""
        pytest.importorskip("pyarrow")
        screener = _make_screener(tmp_path, responses={"income": self._income_df()})

        result = screener._cached_call("income", ts_code="A.SH", report_type="1")
        assert not result.empty
        assert len(result) == 1

        # Verify disk cache was written
        disk = screener.cache.get("tier2_A.SH_income", ttl_seconds=999999)
        assert disk is not None
        assert len(disk) == 1

    def test_cached_call_reads_from_disk(self, tmp_path):
        """A warm disk cache is served without any request reaching the provider."""
        pytest.importorskip("pyarrow")
        # The provider refuses every request, so a disk miss fails loudly here
        # rather than quietly returning an empty frame.
        screener = _make_screener(tmp_path)
        screener.cache.put("tier2_A.SH_income", self._income_df())

        result = screener._cached_call("income", ts_code="A.SH", report_type="1")
        assert not result.empty

    def test_cached_call_in_memory_dedup(self, tmp_path):
        """Same stock, same API twice → exactly one request leaves the screener."""
        screener = _make_screener(tmp_path, responses={"income": self._income_df()})

        r1 = screener._cached_call("income", ts_code="A.SH", report_type="1")
        r2 = screener._cached_call("income", ts_code="A.SH", report_type="1")

        assert not r1.empty
        assert not r2.empty
        assert len(screener._provider.calls_to("income")) == 1

    def test_cached_call_ttl_expiry(self, tmp_path):
        """TTL-expired disk cache triggers fresh API call."""
        pytest.importorskip("pyarrow")
        old_df = pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20241231"],
            "n_income_attr_p": [3e9], "operate_profit": [4e9],
            "finance_exp": [1e8],
        })
        new_df = self._income_df()  # end_date 20251231
        screener = _make_screener(tmp_path, responses={"income": new_df})

        # Write cache with a very old timestamp
        screener.cache.put("tier2_A.SH_income", old_df)
        meta_path = screener.cache._meta_path("tier2_A.SH_income")
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write(f"0.0\ntier2_A.SH_income")  # epoch = 0 → always expired

        result = screener._cached_call("income", ts_code="A.SH", report_type="1")
        assert not result.empty
        assert len(screener._provider.calls_to("income")) == 1
        # Verify new data is returned
        assert result.iloc[0]["end_date"] == "20251231"

    def test_cached_call_empty_df_not_cached(self, tmp_path):
        """Empty DataFrame from API should not be stored in cache."""
        screener = _make_screener(tmp_path, responses={})

        result = screener._cached_call("income", ts_code="A.SH", report_type="1")
        assert result.empty

        # Memory cache should not contain the key
        assert "tier2_A.SH_income" not in screener._stock_data_cache
        # Disk cache should not contain the key
        assert screener.cache.get("tier2_A.SH_income", 999999) is None

    def test_clear_stock_cache(self, tmp_path):
        """_clear_stock_cache removes one stock's memory entries without affecting others."""
        screener = _make_screener(tmp_path)
        df_a = pd.DataFrame({"ts_code": ["A.SH"], "end_date": ["20251231"],
                              "n_income_attr_p": [4e9], "operate_profit": [5e9],
                              "finance_exp": [2e8]})
        df_b = pd.DataFrame({"ts_code": ["B.SH"], "end_date": ["20251231"],
                              "n_income_attr_p": [3e9], "operate_profit": [4e9],
                              "finance_exp": [1e8]})

        # Populate memory cache for two stocks
        screener._stock_data_cache["tier2_A.SH_income"] = df_a
        screener._stock_data_cache["tier2_A.SH_balancesheet"] = df_a
        screener._stock_data_cache["tier2_B.SH_income"] = df_b

        screener._clear_stock_cache("A.SH")

        assert "tier2_A.SH_income" not in screener._stock_data_cache
        assert "tier2_A.SH_balancesheet" not in screener._stock_data_cache
        assert "tier2_B.SH_income" in screener._stock_data_cache  # preserved

    def test_field_superset_override(self, tmp_path):
        """_cached_call uses _TIER2_FIELDS superset, not caller-specified fields."""
        from screener_core import _TIER2_FIELDS
        screener = _make_screener(tmp_path, responses={"income": pd.DataFrame({
            "ts_code": ["A.SH"], "end_date": ["20251231"],
        })})

        screener._cached_call("income", ts_code="A.SH", report_type="1",
                              fields="ts_code,end_date")

        # The request that left the screener must carry the superset, not the
        # narrow field list the caller asked for — otherwise the cached frame
        # would be missing columns a later metric needs.
        sent = screener._provider.calls_to("income")[0]
        assert sent["fields"] == _TIER2_FIELDS["income"]

    def test_analyze_dedup_call_count(self, tmp_path):
        """One Tier 2 stock costs exactly seven requests — one per endpoint.

        Re-derived after the data-source change. The endpoint set is now
        daily_basic (``_resolve_total_mv``), dividend (the gate moved down from
        Tier 1), fina_indicator, income, cashflow, balancesheet and weekly.
        ``pledge_stat``, ``fina_audit`` and ``yc_cb`` are gone.

        Uncached, the same run would repeat income, dividend, balancesheet and
        cashflow across Factor 2, Factor 4 and the floor price — so the count is
        what proves the per-stock cache is doing its job. It is also the screener's
        cost model: at 150 candidates this is the difference between ~1,050 and
        ~1,700 requests.
        """
        income_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "operate_profit": [5e9, 4.5e9, 4e9],
            "finance_exp": [2e8, 1.5e8, 1e8],
            "n_income_attr_p": [4e9, 3.5e9, 3e9],
            "basic_eps": [2.0, 1.8, 1.6],
        })
        bs_df = pd.DataFrame({
            "ts_code": ["600887.SH"], "end_date": ["20251231"],
            "money_cap": [3e9], "trad_asset": [1e9],
            "st_borr": [5e8], "lt_borr": [2e9],
            "bond_payable": [0], "non_cur_liab_due_1y": [3e8],
            "goodwill": [1e8], "total_assets": [3e10],
            "total_hldr_eqy_exc_min_int": [1.5e10],
        })
        cf_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "n_cashflow_act": [6e9, 5.5e9, 5e9],
            "c_pay_acq_const_fiolta": [2e9, 1.8e9, 1.6e9],
            "depr_fa_coga_dpba": [8e8, 7e8, 6e8],
            "amort_intang_assets": [1e8, 1e8, 1e8],
            "lt_amort_deferred_exp": [5e7, 5e7, 5e7],
        })
        div_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "end_date": ["20251231", "20241231", "20231231"],
            "cash_div_tax": [1.0, 0.9, 0.8],
        })
        fina_df = pd.DataFrame({
            "ts_code": ["600887.SH"], "end_date": ["20251231"],
            "roe_waa": [20.0], "grossprofit_margin": [35.0],
            "debt_to_assets": [45.0], "profit_dedt": [5e9],
        })
        weekly_df = pd.DataFrame({
            "ts_code": ["600887.SH"] * 3,
            "trade_date": ["20260101", "20250601", "20200101"],
            "close": [28.0, 25.0, 15.0],
        })
        # Tier 2 re-requests daily_basic per candidate for 总市值.
        db_df = pd.DataFrame({
            "ts_code": ["600887.SH"], "trade_date": ["20260306"],
            "close": [28.0], "total_mv": [17500000], "circ_mv": [17000000],
        })

        screener = _make_screener(tmp_path, responses={
            "daily_basic": db_df, "dividend": div_df, "fina_indicator": fina_df,
            "income": income_df, "cashflow": cf_df, "balancesheet": bs_df,
            "weekly": weekly_df,
        })
        screener._rf_cache = 2.5  # Rf is configured, not fetched

        row = pd.Series({
            "ts_code": "600887.SH", "name": "伊利股份",
            "industry": "乳品", "channel": "main",
            "close": 28.0, "circ_mv": 17000000,
            "pe_ttm": 20.0, "pb": 4.0,
        })

        result = screener._analyze_single_stock(row)
        assert result is not None

        counts = {}
        for name in screener._provider.called:
            counts[name] = counts.get(name, 0) + 1
        assert counts == {
            "daily_basic": 1, "dividend": 1, "fina_indicator": 1,
            "income": 1, "cashflow": 1, "balancesheet": 1, "weekly": 1,
        }, f"unexpected request mix: {counts}"

        # Memory cache should be cleared after analysis
        stock_keys = [k for k in screener._stock_data_cache
                      if k.startswith("tier2_600887.SH_")]
        assert len(stock_keys) == 0, "Memory cache should be cleared after analysis"

    def test_global_cache_key(self, tmp_path):
        """The ``global_`` key branch still works for a ts_code-less endpoint.

        Nothing reaches it today — ``yc_cb`` was the only caller and the new source
        has no bond curve — so this covers ``_cached_call``'s remaining branch as an
        extension point rather than live behaviour. Kept because the branch is
        cheap to break and invisible when broken: a future market-wide endpoint
        would silently cache under a per-stock key and get cleared after the first
        stock, quietly re-fetching once per candidate.
        """
        screener = _make_screener(tmp_path, responses={
            "trade_cal": pd.DataFrame({"cal_date": ["20260306"], "is_open": [1]}),
        })

        result = screener._cached_call("trade_cal", ts_code=None, exchange="SSE")
        assert not result.empty
        assert "global_trade_cal" in screener._stock_data_cache

    def test_invalidate_prefix(self, tmp_path):
        """invalidate_prefix removes matching entries but preserves others."""
        pytest.importorskip("pyarrow")
        from screener_core import ScreenerCache
        cache = ScreenerCache(str(tmp_path / "cache"))
        df_a = pd.DataFrame({"x": [1]})
        df_b = pd.DataFrame({"x": [2]})

        cache.put("tier2_A.SH_income", df_a)
        cache.put("tier2_A.SH_bs", df_a)
        cache.put("global_trade_cal", df_b)
        # Assert the entries landed first — otherwise "gone after invalidate" is
        # satisfied by a cache that never stored anything.
        assert cache.get("tier2_A.SH_income", 999999) is not None

        cache.invalidate_prefix("tier2_")

        assert cache.get("tier2_A.SH_income", 999999) is None
        assert cache.get("tier2_A.SH_bs", 999999) is None
        assert cache.get("global_trade_cal", 999999) is not None
