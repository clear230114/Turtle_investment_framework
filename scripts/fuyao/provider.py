"""``FuyaoProvider`` — the single seam the rest of the project talks to.

``safe_call(api_name, **kwargs) -> DataFrame`` is signature-identical to the
``TushareClient._safe_call`` it replaces, and returns Tushare-shaped frames. That
is the whole point: ``valuation_engine.py``, ``assembly.py`` and
``derived_metrics.py`` never learn that the data source changed.

Three behaviours are load-bearing:

**Failures degrade, they do not propagate.** A business error returns an empty
frame *with the right columns*, so the affected section renders a placeholder and
the other twelve sections still get written. The one exception is authentication:
a bad or missing key is a configuration problem the user must see, so
``FuyaoAuthError`` is re-raised.

**Six apis are answered without a request at all.** ``fina_audit``,
``pledge_stat``, ``repurchase``, ``top10_holders``, ``fina_mainbz`` and ``yc_cb``
have no fuyao counterpart. They return a correctly-shaped empty frame and log
once, rather than raising or silently returning ``DataFrame()``.

**Requested-but-unknown columns are materialised as NA.** ``--extra-fields`` lets
a user ask for any Tushare column name; a missing one must show as 「-」 rather
than raise ``KeyError`` two files away from the cause.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Iterable, Optional

import pandas as pd

from . import derive
from .adapters import ADAPTERS
from .client import FuyaoClient
from .convert import empty_frame
from .errors import FuyaoApiError, FuyaoAuthError
from .mapping import EXPECTED_COLUMNS, VIP_ALIASES

#: Tushare apis with no fuyao equivalent. See ``docs/FUYAO_MIGRATION.md`` §7 for
#: which report section each one powered and what replaces it.
UNSUPPORTED_APIS = frozenset({
    "fina_audit",      # 审计意见 — §13 风险提示的审计标记
    "pledge_stat",     # 股权质押 — §16
    "repurchase",      # 股份回购 — §15
    "top10_holders",   # 十大股东 — §7
    "fina_mainbz",     # 主营构成 — §9
    "yc_cb",           # 国债收益率曲线 — §14 无风险利率
})

#: 30 days: THS industry membership changes quarterly at most, and rebuilding it
#: costs ~90 requests.
INDUSTRY_TTL_SECONDS = 30 * 86400

class FuyaoProvider:
    """Tushare-compatible facade over the fuyao REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        client: Optional[FuyaoClient] = None,
        cache_dir: str = os.path.join("output", ".fuyao_cache"),
        verbose: bool = False,
    ):
        # ``client`` is injectable so tests can drive every adapter with a fake
        # transport and no API key — the only way the conversion, ordering and
        # unit rules are testable without network access.
        self.client = client or FuyaoClient(api_key=api_key)
        self.cache_dir = cache_dir
        self.verbose = verbose
        self._industry: Optional[Dict[str, str]] = None
        self._calendar_cache: Optional[Dict[str, Any]] = None

    # -- ctx protocol used by adapters -------------------------------------

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Single HTTP GET, with the trading calendar memoised per process.

        The calendar takes no parameters and its content changes once a day, but
        ``daily_basic`` and ``trade_cal`` both want it and the screener calls them
        in sequence. Memoising turns three identical requests into one.
        """
        from .mapping import PATH_CALENDAR

        if path == PATH_CALENDAR and not params:
            if self._calendar_cache is None:
                self._calendar_cache = self.client.get(path, {})
            return self._calendar_cache
        if self.verbose:
            print(f"[fuyao] GET {path} {sorted((params or {}).keys())}")
        return self.client.get(path, params)

    def industry_map(self) -> Dict[str, str]:
        """``{ts_code: 行业}``, cached on disk for 30 days.

        Cached as JSON rather than through ``ScreenerCache`` because that stores
        parquet (needing pyarrow) and this is a plain dict. A corrupt or
        unreadable cache file is treated as a miss, never as an error — the map is
        an enrichment, and losing it must not stop a run.
        """
        if self._industry is not None:
            return self._industry

        path = os.path.join(self.cache_dir, "industry_map.json")
        try:
            age = time.time() - os.path.getmtime(path)
            if age < INDUSTRY_TTL_SECONDS:
                with open(path, "r", encoding="utf-8") as handle:
                    cached = json.load(handle)
                if isinstance(cached, dict) and cached:
                    self._industry = cached
                    return cached
        except (OSError, ValueError):
            pass

        built = derive.build_industry_map(self.get)
        self._industry = built
        if built:
            try:
                os.makedirs(self.cache_dir, exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(built, handle, ensure_ascii=False)
            except OSError:
                pass  # a read-only workspace must not break the run
        return built

    # -- the seam ----------------------------------------------------------

    @staticmethod
    def _requested_columns(fields: Any) -> Iterable[str]:
        if not fields:
            return ()
        if isinstance(fields, (list, tuple, set)):
            return [str(f).strip() for f in fields if str(f).strip()]
        return [part.strip() for part in str(fields).split(",") if part.strip()]

    def safe_call(self, api_name: str, **kwargs: Any) -> pd.DataFrame:
        """Fetch ``api_name`` and return a Tushare-shaped DataFrame.

        Never raises for data reasons — an unsupported api, an unknown api, an
        empty result and a server error all produce an empty frame carrying the
        expected columns. Only ``FuyaoAuthError`` escapes, because no amount of
        graceful degradation fixes a missing API key and hiding it would send the
        user hunting through 13 empty report sections for the cause.
        """
        name = VIP_ALIASES.get(api_name, api_name)
        requested = list(self._requested_columns(kwargs.get("fields")))
        columns = list(EXPECTED_COLUMNS.get(name, ())) or requested

        if name in UNSUPPORTED_APIS:
            derive.warn_once(
                f"unsupported:{name}",
                f"UNSUPPORTED api={name} → 该节将标记为数据源不支持",
            )
            return self._fill_requested(empty_frame(columns), requested)

        adapter = ADAPTERS.get(name)
        if adapter is None:
            derive.warn_once(
                f"unknown_api:{name}",
                f"未知 api={name}（fuyao provider 未实现），返回空表",
            )
            return self._fill_requested(empty_frame(columns), requested)

        try:
            df = adapter(self, **kwargs)
        except FuyaoAuthError:
            raise
        except FuyaoApiError as exc:
            derive.warn_once(
                f"api_error:{name}:{exc.code}",
                f"api={name} 调用失败 (code={exc.code})，该节数据将为空",
            )
            return self._fill_requested(empty_frame(columns), requested)
        except Exception as exc:  # adapter bug or unexpected payload shape
            derive.warn_once(
                f"adapter_error:{name}",
                f"api={name} 适配失败: {type(exc).__name__}: {exc}",
            )
            return self._fill_requested(empty_frame(columns), requested)

        if df is None:
            return self._fill_requested(empty_frame(columns), requested)
        return self._fill_requested(df, requested)

    @staticmethod
    def _fill_requested(df: pd.DataFrame, requested: Iterable[str]) -> pd.DataFrame:
        """Materialise any explicitly requested column that is still absent.

        Extra columns are *not* dropped even though Tushare would have honoured
        ``fields`` exactly. Returning a superset is harmless — every consumer
        selects by name — while returning a subset can raise ``KeyError`` far from
        the call site.
        """
        missing = [c for c in requested if c not in df.columns]
        if not missing:
            return df
        out = df.copy()
        for col in missing:
            out[col] = pd.NA
        return out

    # Aliases: the two former clients exposed the seam under a private name, and
    # some call sites use it directly. Both spellings work so no caller has to
    # care which object it holds.
    _safe_call = safe_call

    @property
    def request_count(self) -> int:
        """Requests issued so far — reported by ``fuyao_selfcheck.py``."""
        return self.client.request_count
