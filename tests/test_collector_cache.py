"""Tests for the collector's speed-track behaviour:

  * configurable rate limit via ``FUYAO_RATE_DELAY`` (``TUSHARE_RATE_DELAY`` kept
    as a legacy fallback so an existing ``.env`` keeps working)
  * §13 warnings read from ``_store`` instead of re-fetching
  * TTL cache for heavy endpoints (``_cached_call``)

Request counting goes through the provider double rather than a mocked
``_safe_call``: the question these tests ask is *how many requests did the
collector make*, and the provider is where a request actually leaves the
collector — counting one layer above would still pass if ``_cached_call`` were
rewired to call the transport directly.

The ``TestCachedCall`` cases need ``pyarrow`` (``ScreenerCache`` is Parquet-backed
and swallows write failures by design); the one case that requires a genuine cache
hit skips itself when the Parquet engine is absent, since a silent no-op cache is
graceful degradation rather than a defect.
"""

import tempfile
from unittest.mock import patch

import pandas as pd
import pytest

from tests.support import make_client
from tushare_collector import rate_limit


def _make_client(responses=None):
    """Client on a provider double, with the TTL cache rooted in a temp dir."""
    client = make_client(responses if responses is not None else {})
    client._cache_dir = tempfile.mkdtemp(prefix="collector_cache_test_")
    return client


# ============================================================
# configurable rate limit
# ============================================================

class TestConfigurableRateLimit:
    """The brake is off by default now.

    ``FuyaoClient`` already throttles to ~5 QPS, so this decorator is only an extra
    brake for a rate-limited key. The old 0.5s default added ~20 s to every data
    pack for no benefit, so "unset means no sleep" is the contract being pinned
    here — including for a malformed value, which must not silently reintroduce a
    delay the operator never asked for.
    """

    @staticmethod
    def _call_dummy():
        """Run a decorated no-op and return the patched ``time.sleep`` mock."""
        @rate_limit
        def dummy():
            return 42

        with patch("tushare_collector.time.sleep") as mock_sleep:
            assert dummy() == 42
        return mock_sleep

    def test_unset_env_does_not_sleep(self):
        """No env var → the brake is off (conftest guarantees both are unset)."""
        self._call_dummy().assert_not_called()

    def test_explicit_zero_does_not_sleep(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RATE_DELAY", "0")
        self._call_dummy().assert_not_called()

    def test_custom_delay_value(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RATE_DELAY", "0.1")
        self._call_dummy().assert_called_once_with(0.1)

    def test_legacy_tushare_var_still_honoured(self, monkeypatch):
        """A pre-migration ``.env`` with TUSHARE_RATE_DELAY must keep working."""
        monkeypatch.setenv("TUSHARE_RATE_DELAY", "0.2")
        self._call_dummy().assert_called_once_with(0.2)

    def test_fuyao_var_wins_over_legacy(self, monkeypatch):
        monkeypatch.setenv("FUYAO_RATE_DELAY", "0.3")
        monkeypatch.setenv("TUSHARE_RATE_DELAY", "0.9")
        self._call_dummy().assert_called_once_with(0.3)

    def test_invalid_delay_disables_the_brake(self, monkeypatch):
        """A non-numeric value must not crash and must not invent a delay."""
        monkeypatch.setenv("FUYAO_RATE_DELAY", "not-a-number")
        self._call_dummy().assert_not_called()

    def test_delay_is_read_per_call(self, monkeypatch):
        """The env var is read at call time, not at import time.

        ``refresh_market`` flips the delay mid-process for its burst of calls, so a
        value cached at decoration time would be read before that ever happened.
        """
        monkeypatch.setenv("FUYAO_RATE_DELAY", "0.05")
        self._call_dummy().assert_called_once_with(0.05)
        monkeypatch.setenv("FUYAO_RATE_DELAY", "0.15")
        self._call_dummy().assert_called_once_with(0.15)


# ============================================================
# §13 warnings read from _store (no re-fetch)
# ============================================================

class TestSection13NoRefetch:
    """A full assemble reads income/balance/cashflow/audit from ``_store``
    instead of re-fetching them for the §13 warnings block."""

    @staticmethod
    def _standard_responses():
        """One annual row per core statement endpoint; everything else empty."""
        return {
            "income": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "revenue": 100000, "n_income_attr_p": 50000,
            }]),
            "balancesheet": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "total_assets": 1000000, "total_liab": 800000,
                "goodwill": 10000,
            }]),
            "cashflow": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "n_cashflow_act": 30000,
            }]),
            "fina_audit": pd.DataFrame([{
                "ts_code": "600887.SH", "end_date": "20231231",
                "audit_agency": "普华永道", "audit_result": "标准无保留意见",
            }]),
        }

    def _run(self, responses):
        client = _make_client(responses)
        return client, client.assemble_data_pack("600887.SH")

    def test_endpoint_call_counts(self):
        """Each core statement endpoint is requested the minimum number of times."""
        client, _ = self._run(self._standard_responses())

        counts = {}
        for name in client.provider.called:
            counts[name] = counts.get(name, 0) + 1

        # income: consolidated (report_type=1) + parent (report_type=6) = 2
        assert counts.get("income") == 2
        # balancesheet: consolidated + parent = 2 (§13 no longer re-fetches)
        assert counts.get("balancesheet") == 2
        # cashflow: single fetch (§13 no longer re-fetches)
        assert counts.get("cashflow") == 1
        # fina_audit: single fetch in get_audit (§13 reads from _store)
        assert counts.get("fina_audit") == 1


    def test_store_populated_for_section13(self):
        """The §13 warnings source (``_store``) is populated after assembly."""
        client, _ = self._run(self._standard_responses())
        assert client._store.get("income") is not None
        assert client._store.get("balance_sheet") is not None
        assert client._store.get("cashflow") is not None
        assert client._store.get("fina_audit") is not None

    def test_leverage_risk_still_fires_from_store(self):
        """High debt ratio (from the stored balance sheet) → LEVERAGE_RISK."""
        _, result = self._run(self._standard_responses())
        assert "LEVERAGE_RISK" in result
        assert "13.1 脚本自动检测" in result

    def test_audit_risk_still_fires_from_store(self):
        """Non-standard audit opinion (from stored fina_audit) → AUDIT_RISK."""
        responses = self._standard_responses()
        responses["fina_audit"] = pd.DataFrame([{
            "ts_code": "600887.SH", "end_date": "20231231",
            "audit_agency": "某会计所", "audit_result": "保留意见",
        }])
        _, result = self._run(responses)
        assert "AUDIT_RISK" in result

    def test_missing_data_still_fires(self):
        """All endpoints empty → DATA_MISSING warnings (store empty).

        An unmapped endpoint returns an empty frame, which is also how the real
        provider degrades on a capability the source lacks — so ``{}`` exercises
        the missing-data path rather than an error path.
        """
        _, result = self._run({})
        assert "DATA_MISSING" in result


# ============================================================
# TTL cache for heavy endpoints (_cached_call)
# ============================================================

class TestCachedCall:
    """Requires pyarrow — see the module docstring."""

    @staticmethod
    def _income_df():
        return pd.DataFrame([{
            "ts_code": "600887.SH", "end_date": "20231231", "revenue": 1,
        }])

    def _client(self):
        return _make_client({"income": self._income_df(),
                             "daily": self._income_df()})

    @staticmethod
    def _requests(client, api_name="income"):
        return len(client.provider.calls_to(api_name))

    def test_cache_hit_skips_the_request(self):
        """A second identical cacheable call is served from cache."""
        pytest.importorskip("pyarrow")  # ScreenerCache stores Parquet
        client = self._client()
        df = self._income_df()

        r1 = client._cached_call("income", ts_code="600887.SH", report_type="1")
        r2 = client._cached_call("income", ts_code="600887.SH", report_type="1")

        assert self._requests(client) == 1  # miss then hit
        assert r1.equals(df)
        assert r2.reset_index(drop=True).equals(df.reset_index(drop=True))

    def test_kwargs_differentiation(self):
        """Different kwargs (report_type 1 vs 6) → separate cache entries."""
        client = self._client()
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        client._cached_call("income", ts_code="600887.SH", report_type="6")
        assert self._requests(client) == 2

    def test_non_cacheable_endpoint_passthrough(self):
        """``daily`` is never cached → one request every time."""
        client = self._client()
        client._cached_call("daily", ts_code="600887.SH")
        client._cached_call("daily", ts_code="600887.SH")
        assert self._requests(client, "daily") == 2


    def test_cache_disabled_bypass(self):
        """``_cache_enabled=False`` → one request per call."""
        client = self._client()
        client._cache_enabled = False
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        assert self._requests(client) == 2

    def test_empty_df_not_cached(self):
        """An empty result is not cached → the next call requests again."""
        client = _make_client({})  # every endpoint empty
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        assert self._requests(client) == 2

    def test_ttl_expiry_refetches(self):
        """When the TTL has expired, a re-fetch occurs."""
        client = self._client()
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        assert self._requests(client) == 1

        # Simulate the cached entry aging past the financial TTL (168h).
        future = __import__("time").time() + 200 * 3600
        with patch("cache_utils.time.time", return_value=future):
            client._cached_call("income", ts_code="600887.SH", report_type="1")

        assert self._requests(client) == 2

    def test_cache_dir_override_respected(self):
        """Overriding ``_cache_dir`` after construction re-roots the TTL cache."""
        client = self._client()
        cache = client._get_ttl_cache()
        assert client._cache_dir in cache.cache_dir

        new_dir = tempfile.mkdtemp(prefix="collector_cache_test2_")
        client._cache_dir = new_dir
        assert new_dir in client._get_ttl_cache().cache_dir

    def test_invalidate_prefix_via_cache_refresh(self):
        """``invalidate_prefix`` drops entries for a given ts_code prefix."""
        client = self._client()
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        assert self._requests(client) == 1

        client._get_ttl_cache().invalidate_prefix("collector_600887.SH_")
        client._cached_call("income", ts_code="600887.SH", report_type="1")
        assert self._requests(client) == 2  # cache was invalidated
