#!/usr/bin/env python3
"""Turtle Investment Framework — A-share data collector (Phase 1A).

Facade module: re-exports the public names and defines ``TushareClient``, which
composes the mixins in ``tushare_modules/``.

The data source is the 同花顺/fuyao REST API (``scripts/fuyao/``), reached through
``FuyaoProvider.safe_call``. The class name ``TushareClient`` and the
``_safe_call(api_name, **kwargs) -> DataFrame`` signature are kept deliberately:
they are the seam the 1600-line ``financials.py`` and 1700-line
``derived_metrics.py`` are written against, and renaming them would turn a
data-source swap into a rewrite of the whole collector.

Usage:
    python3 scripts/tushare_collector.py --code 600887.SH
    python3 scripts/tushare_collector.py --code 600887.SH --output output/data_pack.md
    python3 scripts/tushare_collector.py --code 600887.SH --dry-run
"""

import argparse
import functools
import os
import sys
import time

import pandas as pd

from config import get_api_key, validate_stock_code
from format_utils import format_number, format_table, format_header
from fuyao import FuyaoAuthError, FuyaoProvider, auth_failure_hint

# Re-export the constants and mixin classes for backward compatibility.
# Tests and external code import these from tushare_collector directly:
#   from tushare_collector import TushareClient, WarningsCollector, rate_limit
from tushare_modules import (
    InfrastructureMixin, FinancialsMixin,
    OtherDataMixin, DerivedMetricsMixin, AssemblyMixin,
    WarningsCollector,
)

# ============================================================
# TTL cache configuration for heavy (non-market) endpoints
# ============================================================
# Map endpoint name → TTL tier.
#   "financial": statements & indicators — refresh only a few times/year
#   "market":    price/rate series — refresh daily
# Endpoints NOT listed here are never cached (daily/daily_basic snapshots;
# *_basic use their own file cache).
#
# The six endpoints fuyao cannot serve (fina_audit, fina_mainbz, top10_holders,
# repurchase, pledge_stat, yc_cb) are still listed. They return an empty frame,
# empty frames are never cached, so the entries are inert — but leaving them in
# keeps the table a description of the *project's* endpoint taxonomy rather than
# of one data source's coverage, which is what makes it survive the next swap.
_CACHE_TTL_CATEGORY = {
    # --- Financial statements & indicators (168h / 7-day TTL) ---
    "income": "financial",
    "balancesheet": "financial",
    "cashflow": "financial",
    "dividend": "financial",
    "fina_indicator": "financial",
    "fina_audit": "financial",
    "fina_mainbz": "financial",
    "top10_holders": "financial",
    "repurchase": "financial",
    "pledge_stat": "financial",
    # --- Market data (24h TTL) ---
    "weekly": "market",
    "yc_cb": "market",
}

_CACHE_TTL_HOURS = {"financial": 168, "market": 24}


def rate_limit(func):
    """Decorator to enforce a delay between API calls.

    The delay (seconds) is read from the ``FUYAO_RATE_DELAY`` env var at call time
    (default ``0``, i.e. off). ``FuyaoClient`` already throttles to ~5 QPS, so this
    exists only as an extra brake for a rate-limited key. ``TUSHARE_RATE_DELAY`` is
    still honoured as a fallback so an existing ``.env`` keeps working.
    ``time.sleep`` is called through the module-level ``time`` import so tests can
    patch it.
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        raw = (os.environ.get("FUYAO_RATE_DELAY")
               or os.environ.get("TUSHARE_RATE_DELAY") or "0")
        try:
            delay = float(raw)
        except ValueError:
            delay = 0.0
        if delay > 0:
            time.sleep(delay)
        return func(*args, **kwargs)
    return wrapper


class TushareClient(
    InfrastructureMixin,
    FinancialsMixin,
    OtherDataMixin,
    DerivedMetricsMixin,
    AssemblyMixin,
):
    """A-share data client. Kept under its historical name — see module docstring."""

    BASIC_CACHE_TTL = 7 * 86400  # 7 days in seconds

    def __init__(self, api_key: str = None, provider=None):
        # ``provider`` is injectable so tests can drive the whole collector off a
        # fake transport, and so ``screener_core`` can share one provider (and one
        # industry map, one memoised calendar) with the collector.
        self.provider = provider or FuyaoProvider(api_key=api_key)
        self._store = {}  # {key: pd.DataFrame} for derived metrics computation
        self._cache_dir = os.path.join("output", ".collector_cache")
        self._cache_enabled = True  # TTL cache for heavy financial endpoints
        self._ttl_cache = None       # lazily constructed ScreenerCache
        self._fy_end_month: int = 12  # A-share fiscal year always ends in December

    @rate_limit
    def _safe_call(self, api_name: str, **kwargs) -> pd.DataFrame:
        """Fetch one endpoint and return a Tushare-shaped DataFrame.

        Retries, throttling and error classification all live in
        ``FuyaoClient``/``FuyaoProvider``; this stays a one-liner so there is
        exactly one place where request policy is defined.

        Never raises for data reasons — a missing endpoint or a server error
        yields an empty frame carrying the expected columns, so one dead section
        cannot take the other twelve down with it. ``FuyaoAuthError`` does
        propagate: a missing key is a setup problem the user has to see.
        """
        return self.provider.safe_call(api_name, **kwargs)

    def _cached_basic_call(self, api_name: str, **kwargs) -> pd.DataFrame:
        """Call ``stock_basic`` with a 7-day file cache.

        The listing directory changes only on IPO/delisting, and rebuilding it
        also rebuilds the 90-request industry map, so a week-old copy is the right
        trade.
        """
        ts_code = kwargs.get("ts_code", "all")
        cache_file = os.path.join(self._cache_dir, f"{api_name}_{ts_code}.json")
        if os.path.exists(cache_file):
            mtime = os.path.getmtime(cache_file)
            if time.time() - mtime < self.BASIC_CACHE_TTL:
                return pd.read_json(cache_file)
        df = self._safe_call(api_name, **kwargs)
        if not df.empty:
            os.makedirs(self._cache_dir, exist_ok=True)
            df.to_json(cache_file, orient="records", force_ascii=False)
        return df

    # --- Phase 2.3: TTL cache for heavy financial endpoints ---

    def _get_ttl_cache(self):
        """Lazily build a ScreenerCache rooted at ``{self._cache_dir}/ttl``.

        Re-derives from the current ``self._cache_dir`` at call time; if the
        directory changed since the last build (e.g. tests override
        ``_cache_dir`` after construction), a fresh cache object is created.
        """
        from cache_utils import ScreenerCache
        ttl_dir = os.path.join(self._cache_dir, "ttl")
        if self._ttl_cache is None or self._ttl_cache.cache_dir != ttl_dir:
            self._ttl_cache = ScreenerCache(ttl_dir)
        return self._ttl_cache

    @staticmethod
    def _ttl_cache_key(api_name: str, kwargs: dict) -> str:
        """Build a deterministic cache key for a cacheable endpoint call.

        Keyed on the api_name, the ts_code (so per-stock invalidation via
        ``collector_{ts_code}_`` works), and a deterministic signature of the
        sorted kwargs (so report_type=1 vs 6 are cached separately).
        """
        ts_code = kwargs.get("ts_code", "global")
        sig = ";".join(f"{k}={kwargs[k]}" for k in sorted(kwargs))
        return f"collector_{ts_code}_{api_name}_{sig}"

    def _cached_call(self, api_name: str, **kwargs) -> pd.DataFrame:
        """Call an endpoint through the TTL disk cache when eligible.

        Non-cacheable endpoints (or when ``_cache_enabled`` is False) pass
        straight through to ``_safe_call``. On a cache hit the cached DataFrame
        is returned with no ``_safe_call`` (hence no rate-limit sleep). Empty
        results are never cached — which also means the six endpoints fuyao cannot
        serve are re-attempted (and re-warned) rather than caching a hole.
        """
        category = _CACHE_TTL_CATEGORY.get(api_name)
        if category is None or not self._cache_enabled:
            return self._safe_call(api_name, **kwargs)

        cache = self._get_ttl_cache()
        ttl_seconds = _CACHE_TTL_HOURS[category] * 3600
        key = self._ttl_cache_key(api_name, kwargs)

        cached = cache.get(key, ttl_seconds)
        if cached is not None:
            return cached

        df = self._safe_call(api_name, **kwargs)
        if df is not None and not df.empty:
            cache.put(key, df)
        return df


def parse_args():
    parser = argparse.ArgumentParser(
        description="Collect A-share financial data from the 同花顺/fuyao API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --code 600887.SH
  %(prog)s --code 600887 --output output/data_pack_market.md
  %(prog)s --code 000858.SZ --extra-fields balancesheet.defer_tax_assets
  %(prog)s --code 600887.SH --cache-refresh   # 财报季（4/8/10月）建议刷新

Note: 财报接口结果会缓存 7 天（行情 24 小时）。财报季（4/8/10 月）
建议加 --cache-refresh 以获取最新披露的财报数据。
仅支持 A 股（.SH/.SZ）。
        """,
    )
    parser.add_argument(
        "--code",
        required=True,
        help="A-share code (e.g., 600887.SH, 000858.SZ, or plain digits)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="fuyao API key (defaults to the HITHINK_FINANCE_API_KEY env var "
             "or .env; prefer those over passing it on the command line, where "
             "it lands in your shell history)",
    )
    parser.add_argument(
        "--output",
        default="output/data_pack_market.md",
        help="Output file path (default: output/data_pack_market.md)",
    )
    parser.add_argument(
        "--extra-fields",
        nargs="*",
        help="Additional fields to fetch (format: endpoint.field_name)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print parsed arguments and exit without calling API",
    )
    parser.add_argument(
        "--refresh-market",
        action="store_true",
        help="Only refresh market-sensitive sections (§1/§2/§11/§14) in existing data pack",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable the TTL disk cache for financial endpoints (always fetch live)",
    )
    parser.add_argument(
        "--cache-refresh",
        action="store_true",
        help="Invalidate this stock's cached financial data before collecting "
             "(recommended during earnings season: 4/8/10 月)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # Validate and normalize stock code
    try:
        ts_code = validate_stock_code(args.code)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if args.dry_run:
        print("=== Dry Run ===")
        print(f"  Stock code: {args.code} -> {ts_code}")
        print(f"  API key: {'provided via --api-key' if args.api_key else 'from env/.env'}")
        print(f"  Output: {args.output}")
        print(f"  Extra fields: {args.extra_fields or 'none'}")
        return

    # Resolve the key. Never echoed — only whether one was found.
    api_key = args.api_key or get_api_key()
    client = TushareClient(api_key)

    # TTL cache controls
    if args.no_cache:
        client._cache_enabled = False
    if args.cache_refresh:
        client._get_ttl_cache().invalidate_prefix(f"collector_{ts_code}_")
        print(f"Cache invalidated for {ts_code}")

    if args.refresh_market:
        from pathlib import Path
        output_path = Path(args.output)
        if not output_path.exists():
            print(f"⚠️ {output_path} does not exist, falling back to full collection")
            print(f"Collecting data for {ts_code}...")
            data_pack = client.assemble_data_pack(ts_code)
        else:
            existing = output_path.read_text(encoding="utf-8")
            age_days = client._check_staleness(existing)
            if age_days > 7:
                print(f"⚠️ Data pack is {age_days} days old, falling back to full collection")
                print(f"Collecting data for {ts_code}...")
                data_pack = client.assemble_data_pack(ts_code)
            else:
                print(f"Refreshing market data for {ts_code} (data pack is {age_days} day(s) old)...")
                data_pack = client.refresh_market_sections(ts_code, existing)
    else:
        print(f"Collecting data for {ts_code}...")
        data_pack = client.assemble_data_pack(ts_code)

    # Handle extra fields
    if args.extra_fields:
        extra_lines = ["\n", format_header(2, "附加字段"), ""]
        for field_spec in args.extra_fields:
            parts = field_spec.split(".", 1)
            if len(parts) != 2:
                extra_lines.append(f"- 无效字段格式: {field_spec} (应为 endpoint.field_name)")
                continue
            endpoint, field_name = parts
            try:
                df = client._safe_call(endpoint, ts_code=ts_code, fields=f"ts_code,end_date,{field_name}")
                if not df.empty:
                    extra_lines.append(f"**{endpoint}.{field_name}**:")
                    extra_lines.append(df.to_markdown(index=False))
                    extra_lines.append("")
                else:
                    extra_lines.append(f"- {endpoint}.{field_name}: 无数据")
            except Exception as e:
                extra_lines.append(f"- {endpoint}.{field_name}: 获取失败 ({e})")
        data_pack += "\n".join(extra_lines)

    # Write output
    import os
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(data_pack)
    print(f"Output written to {args.output}")
    print(f"File size: {os.path.getsize(args.output):,} bytes")


if __name__ == "__main__":
    # A rejected key is a configuration problem, not a crash: print one
    # actionable block (no key material) and exit 2, matching fuyao_selfcheck.
    try:
        main()
    except FuyaoAuthError as exc:
        print(f"❌ API Key 被拒: {exc}", file=sys.stderr)
        print(auth_failure_hint(), file=sys.stderr)
        sys.exit(2)
    except RuntimeError as exc:
        # ``config.get_api_key`` raises RuntimeError when nothing is configured;
        # its message is already actionable, so surface it without a traceback.
        if "HITHINK_FINANCE_API_KEY" not in str(exc):
            raise
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(2)
