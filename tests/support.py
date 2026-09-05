"""Shared test doubles for the data layer.

Both ``TushareClient`` and ``TurtleScreener`` reach their data source through a
single method — ``provider.safe_call(api_name, **kwargs) -> DataFrame`` — and both
accept a ``provider=`` argument. Tests inject one of the doubles below instead of
patching a module global.

That distinction is what keeps this suite honest across a data-source change: a
test that patches ``tushare_collector.ts`` asserts something about the *transport*
and breaks when the transport is replaced, whereas a test that injects a provider
asserts something about the collector's **contract** — Tushare column names,
Tushare units, ``YYYYMMDD`` strings, newest row first — which is the thing the
project actually depends on.

Imported as ``from tests.support import make_client``; ``tests`` is a package, so
pytest puts the repo root on ``sys.path`` before importing anything here.
"""

from __future__ import annotations

import pandas as pd


class NoCallProvider:
    """Fails loudly on any request.

    For tests that pre-populate ``client._store`` or patch ``_safe_call``
    themselves. A ``MagicMock`` provider would return a Mock for every endpoint
    and let such a test pass while exercising nothing, so refusing is the more
    useful default.
    """

    def safe_call(self, api_name: str, **kwargs):
        raise AssertionError(
            f"unexpected API call: {api_name}({kwargs}) — this test is meant to "
            "run entirely off pre-loaded data"
        )


class FakeProvider:
    """Serves ``safe_call`` from a dict, recording every request.

    ``responses`` maps an api_name to a DataFrame, or to a callable receiving the
    request kwargs (for endpoints the collector calls once per report period). An
    unmapped endpoint yields an empty frame, which is also how the real provider
    degrades on a capability the data source does not have — so a test that omits
    an endpoint is exercising the *missing data* path, not an error path.
    """

    def __init__(self, responses: dict | None = None):
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, dict]] = []

    def safe_call(self, api_name: str, **kwargs):
        self.calls.append((api_name, kwargs))
        value = self.responses.get(api_name)
        if callable(value):
            value = value(**kwargs)
        if value is None:
            return pd.DataFrame()
        # Copy so a test cannot mutate its own fixture through the collector.
        return value.copy() if isinstance(value, pd.DataFrame) else value

    # --- assertions helpers ---

    def calls_to(self, api_name: str) -> list[dict]:
        """Every kwargs dict seen for one endpoint, in call order."""
        return [kwargs for name, kwargs in self.calls if name == api_name]

    @property
    def called(self) -> list[str]:
        """Endpoint names in call order (duplicates kept)."""
        return [name for name, _ in self.calls]


def make_client(responses: dict | None = None, **kwargs):
    """Build a ``TushareClient`` wired to a provider double.

    ``make_client()`` refuses network calls; ``make_client({"income": df})``
    serves those endpoints and returns an empty frame for the rest.
    """
    from tushare_collector import TushareClient

    provider = FakeProvider(responses) if responses is not None else NoCallProvider()
    return TushareClient(provider=provider, **kwargs)


def make_screener(responses: dict | None = None, config=None, **kwargs):
    """Build a ``TushareScreener`` wired to a provider double."""
    from screener_core import TushareScreener

    provider = FakeProvider(responses) if responses is not None else NoCallProvider()
    return TushareScreener(config=config, provider=provider, **kwargs)
