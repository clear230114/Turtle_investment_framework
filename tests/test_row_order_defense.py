"""Regression tests: the data source may return price rows oldest-first.

The collector must not assume newest-first ordering — ``get_basic_info`` and
``get_market_data`` must sort by ``trade_date`` descending before taking
``iloc[0]`` as "latest". See the 2026-07-04 incident: a VIP ``daily_basic`` relay
returned rows ascending from the 1996 IPO, corrupting §1 price/market cap and §2
latest close.

The ascending frames are served through a ``FakeProvider`` rather than by patching
``_safe_call``, so the sort is exercised on the same path production data takes.
Ordering is part of the adapter contract (newest row first), and this file is the
defense for the case where the source violates it anyway.
"""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from tests.support import make_client  # noqa: E402

STOCK_BASIC = pd.DataFrame([{
    "ts_code": "600887.SH", "name": "伊利股份",
    "fullname": "内蒙古伊利实业集团股份有限公司",
    "industry": "乳制品", "area": "内蒙", "exchange": "SSE",
    "list_date": "19960312",
}])


def _make_client(tmp_path, **responses):
    """Client serving ``responses`` from a provider double, cache redirected.

    ``_cached_basic_call`` writes a 7-day JSON cache unconditionally, so the cache
    directory has to land in ``tmp_path``; otherwise a leftover file from an
    earlier run would satisfy the read and the provider would never be consulted.
    """
    client = make_client(responses)
    client._cache_dir = str(tmp_path / "cache")
    client._cache_enabled = False
    return client


def _ascending_daily_basic():
    """Simulate a VIP relay: oldest row first (IPO era), newest last."""
    return pd.DataFrame([
        {"ts_code": "600887.SH", "trade_date": "19960312", "close": 8.39,
         "pe_ttm": 26.08, "pb": 8.48, "total_mv": 42087.12, "circ_mv": 15102.0,
         "total_share": 5017.0, "float_share": 1800.0},
        {"ts_code": "600887.SH", "trade_date": "20260703", "close": 24.60,
         "pe_ttm": 15.20, "pb": 2.95, "total_mv": 15658770.31, "circ_mv": 15496389.8,
         "total_share": 6366.0, "float_share": 6300.0},
    ])


def _ascending_daily():
    return pd.DataFrame([
        {"ts_code": "600887.SH", "trade_date": "20250704", "open": 27.5, "high": 28.0,
         "low": 27.3, "close": 27.77, "vol": 500000, "amount": 1.0e6},
        {"ts_code": "600887.SH", "trade_date": "20260703", "open": 24.4, "high": 24.8,
         "low": 23.9, "close": 24.60, "vol": 520000, "amount": 1.1e6},
    ])


class TestAscendingRowDefense:
    def test_basic_info_uses_latest_daily_basic_row(self, tmp_path):
        client = _make_client(tmp_path, stock_basic=STOCK_BASIC,
                             daily_basic=_ascending_daily_basic())
        result = client.get_basic_info("600887.SH")

        assert "24.6" in result, "should use the NEWEST close, not the IPO-era row"
        assert "8.39" not in result
        # store must also be newest-first for downstream §17 consumers
        stored = client._store["basic_info"]
        assert str(stored.iloc[0]["trade_date"]) == "20260703"

    def test_market_data_latest_close_newest_row(self, tmp_path):
        client = _make_client(tmp_path, daily=_ascending_daily())
        result = client.get_market_data("600887.SH")

        assert "24.60" in result, "最新收盘价 must come from the newest trade_date"
        assert "27.77" not in result.split("52周")[0], \
            "year-old close must not appear as 最新收盘价"

    def test_ascending_frame_reaches_the_collector_unsorted(self, tmp_path):
        """Guard the guard: the double must not be quietly sorting for us.

        If a future ``FakeProvider`` normalised ordering, both tests above would
        pass without the collector's sort ever running.
        """
        client = _make_client(tmp_path, daily=_ascending_daily())
        served = client.provider.safe_call("daily", ts_code="600887.SH")
        assert list(served["trade_date"]) == ["20250704", "20260703"]
