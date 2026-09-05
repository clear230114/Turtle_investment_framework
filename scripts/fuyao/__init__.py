"""fuyao (同花顺金融数据 API) data-source provider for Turtle Investment Framework.

This package replaces Tushare Pro as the sole upstream data source. It exposes a
single entry point, :meth:`provider.FuyaoProvider.safe_call`, whose signature is
deliberately identical to the former ``TushareClient._safe_call``::

    safe_call(api_name: str, **kwargs) -> pandas.DataFrame

The returned DataFrame is in *Tushare shape*: Tushare column names, Tushare
units, 8-character ``YYYYMMDD`` string dates, and rows sorted newest-first by
``end_date`` / ``trade_date``. Every downstream consumer
(``valuation_engine``, ``assembly``, ``derived_metrics``) is therefore unchanged.

See ``docs/FUYAO_MIGRATION.md`` for the full field mapping, unit conversion
table, derived-quantity formulas, and the list of capabilities that fuyao does
not provide.
"""

from __future__ import annotations

from .errors import FuyaoApiError, FuyaoAuthError, FuyaoDataUnavailable
from .client import (
    FuyaoClient,
    auth_failure_hint,
    describe_key_source,
    key_fingerprint,
    key_shape_problems,
    resolved_key_fingerprint,
)
from .provider import FuyaoProvider, UNSUPPORTED_APIS

__all__ = [
    "FuyaoApiError",
    "FuyaoAuthError",
    "FuyaoDataUnavailable",
    "FuyaoClient",
    "FuyaoProvider",
    "UNSUPPORTED_APIS",
    "auth_failure_hint",
    "describe_key_source",
    "key_fingerprint",
    "key_shape_problems",
    "resolved_key_fingerprint",
]
