"""One adapter per Tushare ``api_name``, each returning a Tushare-shaped frame.

Every function here has the same job: call one or more fuyao endpoints, rename
and re-unit the payload, and hand back a DataFrame that the existing project code
cannot distinguish from what Tushare Pro used to return — same column names,
same units, ``YYYYMMDD`` string dates, newest row first.

Two decisions worth knowing before reading:

**Statements are fetched twice, as ``annual`` and ``quarterly``, then merged.**
The contract doc does not say whether ``period=quarterly`` includes the Q4/annual
period. Guessing wrong would silently empty either §3's 5-year annual column or
its latest-interim column, and the failure would look like "this company hasn't
reported" rather than like a bug. Two cheap requests remove the ambiguity.

**``daily_basic`` behaves differently per mode.** Asked about one stock it derives
share count and market cap; asked about the whole market on a trade date it
cannot (that would need one statement call per stock, ~5000 requests), so it
fills ``circ_mv`` from the auction snapshot and leaves ``total_mv`` missing rather
than passing 流通市值 off as 总市值.

``ctx`` is duck-typed: anything exposing ``get(path, params) -> dict`` and
``industry_map() -> dict``. ``FuyaoProvider`` supplies both.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

import pandas as pd

from . import derive, mapping
from .convert import (
    CST,
    ensure_columns,
    empty_frame,
    ms_to_yyyymmdd,
    nan_if_non_positive,
    sort_desc,
    to_float,
    yyyymmdd_to_ms,
)
from .errors import NON_RETRYABLE_CODES, FuyaoApiError, FuyaoAuthError


def _get_per_item(ctx: Any, path: str, params: Dict[str, Any], *,
                  what: str, warn_key: str) -> Dict[str, Any]:
    """One ``ctx.get`` whose failure degrades **only this item**.

    A few endpoints are enumerated item by item — one request per report period,
    one per industry index — and letting a single item's server-side failure
    escape throws away every sibling that already succeeded. The observed shape
    of that bug: §12 关键财务指标 came back completely empty for 600887.SH because
    the *current, not-yet-published* annual period answered ``5003`` after its
    retries, while nine published years were sitting there fine.

    Caller bugs (``1xxx``/``2xxx``) and auth failures still propagate. A wrong
    parameter degrades *every* item, and swallowing that would turn a one-line
    fix into 「这家公司没有财务指标」 — the exact class of silence this project
    treats as a correctness bug.
    """
    try:
        return ctx.get(path, params) or {}
    except FuyaoAuthError:
        raise
    except FuyaoApiError as exc:
        if exc.code in NON_RETRYABLE_CODES:
            raise
        derive.warn_once(
            warn_key,
            f"{what} 取数失败（code={exc.code}），已跳过该项；"
            f"其余期间正常返回，缺口不代表数值为零",
        )
        return {}

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

#: Above this many explicitly-named codes, ``daily_basic`` stops deriving share
#: count and market cap. Each derivation costs 3 statement requests, so 5 codes is
#: 15 requests (~3s) — a Phase 1A run on a handful of stocks — while a screener
#: pass over the market would be ~15000.
MAX_DERIVE_CODES = 5

#: 北交所 is absent from ``tickers/list``'s default ``exchange=SH,SZ`` and its
#: coverage is unverified, so it stays off unless the user opts in.
def _exchanges() -> str:
    if os.environ.get("FUYAO_ENABLE_BJ", "").strip() in {"1", "true", "yes"}:
        return "SH,SZ,BJ"
    return "SH,SZ"


def _snapshot_page_size() -> int:
    raw = os.environ.get("FUYAO_SNAPSHOT_PAGE", "").strip()
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = 100
    return max(1, min(size, 1000))


def _norm_code(code: Any) -> Optional[str]:
    """Normalise a Tushare ``ts_code`` to a fuyao ``thscode``.

    They are already the same shape for A-shares (``600519.SH``), so this only
    upper-cases the suffix and rejects the markets that were dropped from scope.
    """
    if not code:
        return None
    text = str(code).strip().upper()
    if "." not in text:
        return None
    suffix = text.rsplit(".", 1)[1]
    if suffix not in {"SH", "SZ", "BJ"}:
        derive.warn_once(
            f"non_ashare:{suffix}",
            f"{text} 不是 A 股代码；本项目已限定 A 股（.SH/.SZ），该请求返回空表",
        )
        return None
    return text


def _split_codes(raw: Any) -> List[str]:
    """Split a comma-separated ``ts_code`` argument into normalised codes."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items: Iterable[Any] = raw
    else:
        items = str(raw).split(",")
    out: List[str] = []
    for item in items:
        code = _norm_code(item)
        if code and code not in out:
            out.append(code)
    return out


def _batched(items: Sequence[str], size: int) -> Iterable[List[str]]:
    for start in range(0, len(items), size):
        yield list(items[start:start + size])

# ---------------------------------------------------------------------------
# trade_cal
# ---------------------------------------------------------------------------

def adapt_trade_cal(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """Trading calendar. fuyao's endpoint takes **no parameters at all**.

    It returns exactly ``[今日-1年, 今日]`` in ascending order, and non-trading days
    are simply absent rather than flagged ``is_open=0``. Two consequences:

    * every row emitted has ``is_open = 1``. The only consumer,
      ``screener_core._get_latest_trade_date``, filters on ``is_open == 1`` and
      takes the newest, so this is sufficient — but a caller asking "was
      2024-05-01 a trading day?" gets *absence*, not ``0``.
    * a request reaching further back than one year cannot be served. That warns
      once instead of quietly returning a short frame, because a silently
      truncated calendar shifts every date-window computation built on it.
    """
    columns = mapping.EXPECTED_COLUMNS["trade_cal"]
    data = ctx.get(mapping.PATH_CALENDAR, {}) or {}
    items = data.get("item") or []
    if not items:
        return empty_frame(columns)

    days = sorted(
        {
            (item or {}).get("date") or ms_to_yyyymmdd((item or {}).get("date_ms"))
            for item in items
        }
        - {None}
    )

    start = str(kwargs.get("start_date") or "").replace("-", "") or None
    end = str(kwargs.get("end_date") or "").replace("-", "") or None
    if start and days and start < days[0]:
        derive.warn_once(
            "calendar_window",
            f"交易日历仅覆盖 {days[0]}~{days[-1]}（固定近一年），"
            f"请求起点 {start} 超出范围，早于 {days[0]} 的交易日不可得",
        )

    exchange = kwargs.get("exchange") or "SSE"
    rows = []
    for idx, day in enumerate(days):
        if start and day < start:
            continue
        if end and day > end:
            continue
        rows.append({
            "exchange": exchange,
            "cal_date": day,
            "is_open": 1,
            "pretrade_date": days[idx - 1] if idx else None,
        })

    df = pd.DataFrame(rows)
    if df.empty:
        return empty_frame(columns)
    return sort_desc(ensure_columns(df, columns), by="cal_date")

# ---------------------------------------------------------------------------
# stock_basic
# ---------------------------------------------------------------------------

def _board(ts_code: str) -> Optional[str]:
    """Tushare's ``market`` column, recovered from the code prefix.

    This is a *rule*, not an estimate: A-share board membership is encoded in the
    number range by regulation, so the mapping is exact and needs no API support.
    Worth doing because ``market`` drives the screener's board exclusions (科创板 /
    北交所 have different investor-suitability and liquidity profiles).
    """
    ticker = ts_code.split(".", 1)[0]
    if ticker.startswith("688") or ticker.startswith("689"):
        return "科创板"
    if ticker.startswith("300") or ticker.startswith("301"):
        return "创业板"
    if ticker.startswith(("4", "8", "9")):
        return "北交所"
    if ticker.startswith("60") or ticker.startswith("000") or ticker.startswith("001"):
        return "主板"
    if ticker.startswith("002") or ticker.startswith("003"):
        return "主板"  # 原中小板 2021 年与主板合并
    return None


#: fuyao's ``asset_type`` enum for ordinary A-share equities. The endpoint
#: rejects any unknown token with ``code=1003 Parameter value out of range``
#: (``docs/api/endpoints-meta.md``), so this must never be a Tushare-flavoured
#: word like ``stock``. Named rather than inlined because both the single-code
#: search path and the whole-market list path must agree.
_ASSET_TYPE_A_SHARE = "a-share"


def adapt_stock_basic(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """Ticker directory.

    fuyao's ``TickerItem`` carries only ``thscode, ticker, name, exchange,
    asset_type, currency``. Of Tushare's directory columns, ``market`` is
    recovered exactly from the code prefix and ``industry`` from the THS
    industry-index reverse map; ``area``, ``list_date``, ``fullname``, ``enname``,
    ``cnspell`` and ``is_hs`` have no source and stay NA.

    Only currently-listed tickers are returned — delisted names are absent rather
    than marked ``list_status='D'``, so any survivorship-sensitive analysis built
    on this frame is biased. That is a property of the upstream, not of the
    adapter, and is recorded in §7 of the migration doc.
    """
    columns = mapping.EXPECTED_COLUMNS["stock_basic"]
    wanted = str(kwargs.get("fields") or "")
    codes = _split_codes(kwargs.get("ts_code"))

    items: List[Dict[str, Any]] = []
    if len(codes) == 1:
        bare = codes[0].split(".", 1)[0]
        data = ctx.get(mapping.PATH_TICKER_SEARCH,
                       {"q": bare, "asset_type": _ASSET_TYPE_A_SHARE, "limit": 50}) or {}
        items = [i for i in (data.get("item") or [])
                 if (i or {}).get("thscode") == codes[0]]
    else:
        offset = 0
        page = 10000
        while True:
            data = ctx.get(mapping.PATH_TICKER_LIST, {
                "exchange": kwargs.get("exchange") or _exchanges(),
                "asset_type": _ASSET_TYPE_A_SHARE,
                "limit": page,
                "offset": offset,
            }) or {}
            batch = data.get("item") or []
            items.extend(batch)
            if len(batch) < page:
                break
            offset += page

    if not items:
        return empty_frame(columns)

    industry = ctx.industry_map() if ("industry" in wanted or not wanted) else {}

    rows = []
    for item in items:
        code = (item or {}).get("thscode")
        if not code:
            continue
        if codes and code not in codes:
            continue
        rows.append({
            "ts_code": code,
            "symbol": (item or {}).get("ticker"),
            "name": (item or {}).get("name"),
            "industry": industry.get(code),
            "market": _board(code),
            "exchange": (item or {}).get("exchange"),
            "curr_type": (item or {}).get("currency"),
            "list_status": "L",
        })

    df = pd.DataFrame(rows)
    if df.empty:
        return empty_frame(columns)
    return ensure_columns(df, columns)

# ---------------------------------------------------------------------------
# daily / weekly  (prices/historical)
# ---------------------------------------------------------------------------

#: Tushare ``adj`` → fuyao ``adjust``. Default is ``none`` so the frames match
#: what Tushare's ``daily``/``weekly`` used to return (未复权). Set
#: ``FUYAO_PRICE_ADJUST=forward`` for 前复权 — analytically the better choice for
#: the 10-year §11 series, but a behaviour change, so it is opt-in.
_ADJUST = {None: "none", "": "none", "qfq": "forward", "hfq": "backward",
           "none": "none", "forward": "forward", "backward": "backward"}

#: 3652 days — ten calendar years including the two leap days that fall in any
#: ten-year span, i.e. the *exact* ten years back from ``end``, not one day less.
#: (An earlier comment here claimed "10 years minus a day", which contradicted the
#: arithmetic and would have invited someone to "fix" the constant downwards.)
#: A live §11 pull reaching 20160914 confirms the server accepts this width, so
#: the boundary is inclusive; anything wider comes back ``code=1003``.
_MAX_WINDOW_MS = int((365 * 10 + 2) * 86_400_000)


def _window_ms(kwargs: Dict[str, Any]) -> tuple:
    """Resolve a Tushare date window into the ms ``(start, end)`` fuyao requires.

    ``start``/``end`` are mandatory upstream (missing → 1001), so a call that
    specifies neither is given the widest legal window rather than failing.
    """
    trade_date = kwargs.get("trade_date")
    if trade_date:
        one = yyyymmdd_to_ms(trade_date)
        return one, yyyymmdd_to_ms(trade_date, end_of_day=True)

    end = yyyymmdd_to_ms(kwargs.get("end_date"), end_of_day=True)
    start = yyyymmdd_to_ms(kwargs.get("start_date"))
    if end is None:
        end = int(datetime.now(tz=CST).timestamp() * 1000)
    if start is None:
        start = end - _MAX_WINDOW_MS
    if end - start > _MAX_WINDOW_MS:
        derive.warn_once(
            "window_clamped",
            f"行情窗口超过 10 年上限，已截取最近 10 年（{ms_to_yyyymmdd(end - _MAX_WINDOW_MS)}"
            f"~{ms_to_yyyymmdd(end)}）",
        )
        start = end - _MAX_WINDOW_MS
    return start, end


def _price_history(ctx: Any, code: str, start: int, end: int,
                   adjust: str) -> List[Dict[str, Any]]:
    """Fetch all bars for one code, paging through ``offset``.

    The endpoint documents ``offset`` but not a page size, so the cap is
    discovered: whatever the first page returns is treated as the page size, and
    paging stops on a short page, an empty page, or no new dates. The iteration
    cap is a guard against a server that ignores ``offset`` — without it a
    mis-behaving endpoint would loop forever appending duplicates.
    """
    collected: List[Dict[str, Any]] = []
    seen = set()
    page_size = None
    offset = 0
    for _ in range(20):
        params = {"thscode": code, "interval": "1d", "start": start, "end": end,
                  "adjust": adjust}
        if offset:
            params["offset"] = offset
        data = ctx.get(mapping.PATH_PRICE_HISTORICAL, params) or {}
        batch = data.get("item") or []
        if not batch:
            break
        fresh = [b for b in batch if (b or {}).get("date_ms") not in seen]
        for bar in fresh:
            seen.add(bar.get("date_ms"))
        collected.extend(fresh)
        if page_size is None:
            page_size = len(batch)
        if not fresh or len(batch) < page_size:
            break
        offset += len(batch)
    return collected

def adapt_daily(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """Daily bars, Tushare ``daily`` shape.

    Unit conversions applied here (see ``mapping.UNIT_FACTORS``): fuyao reports
    ``volume`` in 股 and ``turnover`` in 元, Tushare reports ``vol`` in 手 and
    ``amount`` in 千元. Six sites average ``df["vol"]`` to size a position against
    typical turnover, so a 100× error would silently mis-scale every liquidity
    check.

    ``pre_close``/``change``/``pct_chg`` are computed from the series itself, not
    fetched — the historical endpoint does not return a previous close. The oldest
    bar therefore has no ``pre_close``, which is correct rather than zero.
    """
    columns = mapping.EXPECTED_COLUMNS["daily"]
    codes = _split_codes(kwargs.get("ts_code"))
    if not codes:
        return empty_frame(columns)

    adjust = _ADJUST.get(
        (os.environ.get("FUYAO_PRICE_ADJUST") or kwargs.get("adj") or "none").lower(),
        "none",
    )
    start, end = _window_ms(kwargs)

    frames = []
    for code in codes:
        bars = _price_history(ctx, code, start, end, adjust)
        if not bars:
            continue
        rows = [{
            "ts_code": code,
            "trade_date": ms_to_yyyymmdd(bar.get("date_ms")),
            "open": to_float(bar.get("open_price")),
            "high": to_float(bar.get("high_price")),
            "low": to_float(bar.get("low_price")),
            "close": to_float(bar.get("close_price")),
            "vol": (lambda v: None if v is None else v / mapping.UNIT_FACTORS["vol"])(
                to_float(bar.get("volume"))),
            "amount": (lambda v: None if v is None else v / mapping.UNIT_FACTORS["amount"])(
                to_float(bar.get("turnover"))),
        } for bar in bars]
        one = pd.DataFrame(rows).dropna(subset=["trade_date"])
        if one.empty:
            continue
        one = one.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
        one["pre_close"] = one["close"].shift(1)
        one["change"] = one["close"] - one["pre_close"]
        one["pct_chg"] = [
            (c - p) / p * 100.0 if (pd.notna(p) and p not in (0, None) and pd.notna(c))
            else float("nan")
            for c, p in zip(one["close"], one["pre_close"])
        ]
        frames.append(one)

    if not frames:
        return empty_frame(columns)
    df = pd.concat(frames, ignore_index=True)
    return sort_desc(ensure_columns(df, columns), by="trade_date")


def adapt_weekly(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """Weekly bars, resampled locally — ``interval`` upstream only accepts ``1d``.

    §11 十年周线行情 wants ~520 weekly bars, which means pulling ~2400 daily bars
    per stock and aggregating. That is one request per page of daily history
    instead of one request total, so this is the most expensive supported call;
    the provider caches it in the 24h market tier.
    """
    columns = mapping.EXPECTED_COLUMNS["weekly"]
    daily = adapt_daily(ctx, **kwargs)
    if daily.empty:
        return empty_frame(columns)
    frames = [derive.resample_weekly(group)
              for _, group in daily.groupby("ts_code", sort=False)]
    frames = [f for f in frames if f is not None and not f.empty]
    if not frames:
        return empty_frame(columns)
    df = pd.concat(frames, ignore_index=True)
    return sort_desc(ensure_columns(df, columns), by="trade_date")

# ---------------------------------------------------------------------------
# daily_basic  (valuations + price snapshot + auction cap + derived share count)
# ---------------------------------------------------------------------------

def _valuation_items(ctx: Any, codes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """``{thscode: item}`` from ``valuations/snapshot``, batched at 100.

    The doc is explicit that the 100-token ceiling is checked against the **raw**
    argument before de-duplication, so codes are de-duplicated by ``_split_codes``
    first and only then batched.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for batch in _batched(list(codes), mapping.MAX_VALUATION_BATCH):
        data = ctx.get(mapping.PATH_VALUATIONS, {"thscodes": ",".join(batch)}) or {}
        for item in data.get("item") or []:
            code = (item or {}).get("thscode")
            if code:
                out[code] = item
    return out


def _snapshot_items(ctx: Any, codes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """``{thscode: item}`` from ``prices/snapshot``.

    With codes, batches explicitly. Without codes, walks whole-market pagination —
    terminating on ``total`` when the envelope supplies it and on a short page
    otherwise, since only one of the two is reliable in any given response.
    """
    out: Dict[str, Dict[str, Any]] = {}
    if codes:
        for batch in _batched(list(codes), mapping.MAX_VALUATION_BATCH):
            data = ctx.get(mapping.PATH_PRICE_SNAPSHOT,
                           {"thscodes": ",".join(batch)}) or {}
            for item in data.get("item") or []:
                code = (item or {}).get("thscode")
                if code:
                    out[code] = item
        return out

    page = _snapshot_page_size()
    offset = 0
    total = None
    while True:
        data = ctx.get(mapping.PATH_PRICE_SNAPSHOT,
                       {"limit": page, "offset": offset}) or {}
        batch = data.get("item") or []
        if total is None:
            total = data.get("total")
        for item in batch:
            code = (item or {}).get("thscode")
            if code:
                out[code] = item
        offset += len(batch)
        if not batch or len(batch) < page:
            break
        if isinstance(total, int) and total > 0 and offset >= total:
            break
    return out


def _float_caps(ctx: Any, codes: Sequence[str]) -> Dict[str, float]:
    """``{thscode: 流通市值(元)}`` from the auction snapshot.

    The pre-open auction endpoint is the **only** place in the entire fuyao API
    that returns any market-capitalisation figure. It is 流通市值, not 总市值, so it
    populates ``circ_mv`` and never ``total_mv``.

    Failures are swallowed: the auction feed is empty outside session hours in
    some deployments, and losing ``circ_mv`` must not abort a whole screening run.
    """
    out: Dict[str, float] = {}
    for batch in _batched(list(codes), mapping.MAX_AUCTION_BATCH):
        try:
            data = ctx.get(mapping.PATH_AUCTION_SNAPSHOT,
                           {"thscodes": ",".join(batch), "stage": "final"}) or {}
        except Exception:
            derive.warn_once("auction_unavailable",
                             "集合竞价快照不可用，流通市值(circ_mv)将为空")
            return out
        for item in data.get("item") or []:
            code = (item or {}).get("thscode")
            cap = to_float((item or {}).get("float_market_cap"))
            if code and cap:
                out[code] = cap
    return out

def _latest_calendar_day(ctx: Any) -> Optional[str]:
    data = ctx.get(mapping.PATH_CALENDAR, {}) or {}
    days = [
        (i or {}).get("date") or ms_to_yyyymmdd((i or {}).get("date_ms"))
        for i in (data.get("item") or [])
    ]
    days = sorted(d for d in days if d)
    return days[-1] if days else None


def adapt_daily_basic(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """Valuation + market-cap row per stock — the widest gap in the migration.

    Two modes, deliberately different:

    * **up to ``MAX_DERIVE_CODES`` explicit ``ts_code``** — full derivation.
      Valuation multiples and last price come from the API; share count is
      reconstructed from ``归母净利润 ÷ 基本每股收益`` and cross-checked against
      ``pb_mrq × 权益 ÷ 价格`` (``derive.cross_check_total_share`` warns past 20%
      divergence), giving ``total_share``, ``total_mv`` and ``bps``.
    * **whole market on a ``trade_date``** — no derivation. Deriving share counts
      would need one statement call per listed company (~5000 requests, ~17
      minutes at the 5 QPS budget), so ``total_mv``/``total_share``/``bps`` stay
      NA and ``circ_mv`` is filled from the auction snapshot instead. The screener
      must therefore filter on 流通市值; substituting it for 总市值 under the
      ``total_mv`` name would be a silent change of definition.

    The mode is chosen by **what the caller asked for**, not by how many rows came
    back: a whole-market request keeps the bulk column contract even if the
    snapshot happens to return three rows (a suspended market, a truncated page),
    because the screener joins against a fixed set of columns and switching them
    based on market breadth would make its behaviour weather-dependent.

    ``dv_ttm`` and ``turnover_rate`` have no source in either mode — dividend yield
    would need a TTM dividend series aligned to today's price, and turnover rate
    needs free-float share count.

    A note on ``trade_date``: the snapshot is *latest*, not as-of. If a caller asks
    for an older date the frame is still today's data, so that case warns rather
    than pretending to be point-in-time.
    """
    columns = mapping.EXPECTED_COLUMNS["daily_basic"]
    codes = _split_codes(kwargs.get("ts_code"))
    requested_date = str(kwargs.get("trade_date") or "").replace("-", "") or None

    snapshots = _snapshot_items(ctx, codes)
    if not snapshots:
        return empty_frame(columns)
    universe = codes or sorted(snapshots)

    valuations = _valuation_items(ctx, universe)
    caps = _float_caps(ctx, universe)

    latest = _latest_calendar_day(ctx)
    if requested_date and latest and requested_date < latest:
        derive.warn_once(
            "snapshot_backdated",
            f"估值/行情快照只提供最新值（最新交易日 {latest}），"
            f"无法回溯到 {requested_date}；该行标注的日期为请求日期，数据为最新值",
        )
    trade_date = requested_date or latest

    single = bool(codes) and len(codes) <= MAX_DERIVE_CODES
    rows = []
    for code in universe:
        snap = snapshots.get(code) or {}
        val = valuations.get(code) or {}
        price = to_float(snap.get("last_price"))
        row: Dict[str, Any] = {
            "ts_code": code,
            "trade_date": trade_date,
            "close": price,
            "pe_ttm": nan_if_non_positive(val.get("pe_ttm")),
            "pb": to_float(val.get("pb_mrq")),
            "ps_ttm": nan_if_non_positive(val.get("ps_ttm")),
            "pe_mrq": nan_if_non_positive(val.get("pe_mrq")),
            "pcf_ttm": to_float(val.get("pcf_ttm")),
            "circ_mv": (lambda c: None if c is None else
                        c / mapping.UNIT_FACTORS["circ_mv"])(caps.get(code)),
        }
        if single:
            row.update(_derive_cap_fields(ctx, code, price, val.get("pb_mrq")))
        rows.append(row)

    if not single:
        derive.warn_once(
            "bulk_no_total_mv",
            "全市场模式下总市值(total_mv)无法推导（需逐股财报），已改用"
            "流通市值(circ_mv)；市值筛选口径为流通市值",
        )

    df = pd.DataFrame(rows)
    if df.empty:
        return empty_frame(columns)
    return ensure_columns(df, columns)


def _derive_cap_fields(ctx: Any, code: str, price: Optional[float],
                       pb_mrq: Any) -> Dict[str, Any]:
    """Share count, market cap, BPS and OCFPS for a single stock.

    Kept separate from ``adapt_daily_basic`` because it costs three extra requests
    (income, balance sheet, cash flow) and must never run in the whole-market path.
    """
    income = _statement_items(ctx, mapping.PATH_INCOME, code, limit=1)
    balance = _statement_items(ctx, mapping.PATH_BALANCE, code, limit=1)
    cash = _statement_items(ctx, mapping.PATH_CASHFLOW, code, limit=1)
    if not income:
        return {}
    latest_income = income[0]
    equity = (balance[0].get("holder_equity_total") if balance else None)

    shares = derive.total_share_from_eps(
        latest_income.get("parent_holder_net_profit"),
        latest_income.get("basic_eps"),
    )
    shares = derive.cross_check_total_share(code, shares, price, pb_mrq, equity)
    if shares is None:
        derive.warn_once(
            f"no_shares:{code}",
            f"{code} 无法推导总股数（缺少归母净利润或基本每股收益），"
            "总市值/每股净资产将为空",
        )
        return {}

    cap = derive.market_cap(price, shares)
    ocf = cash[0].get("act_cash_flow_net") if cash else None
    return {
        "total_share": shares / mapping.UNIT_FACTORS["total_share"],
        "total_mv": None if cap is None else cap / mapping.UNIT_FACTORS["total_mv"],
        "bps": derive.per_share(equity, shares),
        "ocfps": derive.per_share(ocf, shares),
    }

# ---------------------------------------------------------------------------
# income / balancesheet / cashflow
# ---------------------------------------------------------------------------

_FREQS = ("annual", "quarterly")


def _statement_items(
    ctx: Any,
    path: str,
    code: str,
    limit: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    freqs: Sequence[str] = _FREQS,
) -> List[Dict[str, Any]]:
    """Merged statement rows for one code, newest period first.

    ``limit`` and ``start``+``end`` are **mutually exclusive** upstream — sending
    both returns 1004 — so exactly one is put on the wire.

    Both ``annual`` and ``quarterly`` are requested and merged because the contract
    does not state whether ``quarterly`` covers the Q4/annual period. Annual is
    fetched first and wins on collision, so an annual row is never displaced by a
    quarterly row describing the same period.
    """
    merged: Dict[Any, Dict[str, Any]] = {}
    for freq in freqs:
        params: Dict[str, Any] = {"thscode": code, "period": freq}
        if start is not None and end is not None:
            params["start"] = start
            params["end"] = end
        else:
            params["limit"] = max(1, min(int(limit or 20), 20))
        data = ctx.get(path, params) or {}
        for item in data.get("item") or []:
            key = (item or {}).get("period_end_ms")
            if key is not None and key not in merged:
                merged[key] = item
    return [merged[k] for k in sorted(merged, reverse=True)]


def _statement_frame(ctx: Any, api_name: str, path: str,
                     field_map: Dict[str, str], **kwargs: Any) -> pd.DataFrame:
    """Shared body of the three statement adapters."""
    columns = mapping.EXPECTED_COLUMNS[api_name]
    codes = _split_codes(kwargs.get("ts_code"))
    if not codes:
        return empty_frame(columns)

    if str(kwargs.get("report_type") or "") == "6":
        derive.warn_once(
            "parent_company",
            "母公司单体报表(report_type=6)在 fuyao 中无对应接口，"
            "§3P/§4P 将标记为数据源不支持",
        )
        return empty_frame(columns)

    period = str(kwargs.get("period") or "").replace("-", "") or None
    limit = kwargs.get("limit")
    start = end = None
    freqs: Sequence[str] = _FREQS
    if period and len(period) == 8:
        start = yyyymmdd_to_ms(period)
        end = yyyymmdd_to_ms(period, end_of_day=True)
        freqs = ("annual",) if period.endswith("1231") else ("quarterly",)
    elif kwargs.get("start_date") or kwargs.get("end_date"):
        start, end = _window_ms(kwargs)

    frames = []
    for code in codes:
        items = _statement_items(ctx, path, code, limit=limit, start=start, end=end,
                                 freqs=freqs)
        for item in items:
            row: Dict[str, Any] = {
                "ts_code": code,
                "end_date": ms_to_yyyymmdd(item.get("period_end_ms")),
                "ann_date": ms_to_yyyymmdd(item.get("report_date_ms")),
                "f_ann_date": ms_to_yyyymmdd(item.get("report_date_ms")),
                # fuyao publishes consolidated statements only; 1 = 合并报表.
                "report_type": "1",
            }
            for src, dst in field_map.items():
                row[dst] = to_float(item.get(src))
            frames.append(row)

    if not frames:
        return empty_frame(columns)
    df = pd.DataFrame(frames).dropna(subset=["end_date"])
    if df.empty:
        return empty_frame(columns)
    return sort_desc(ensure_columns(df, columns), by="end_date")


def adapt_income(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """利润表 — 13 of 23 requested line items.

    ``interest_expenses`` lands in ``interest_exp``, **not** ``fin_exp``: 财务费用
    nets interest income and FX against interest expense, so using 利息支出 as
    财务费用 overstates it for any company with a large cash pile. The cost-of-debt
    input degrades to unavailable rather than to wrong.
    """
    return _statement_frame(ctx, "income", mapping.PATH_INCOME,
                            mapping.INCOME_MAP, **kwargs)


def adapt_balancesheet(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """资产负债表 — only 7 of 34 requested line items.

    The thinnest endpoint in the API, and the reason EV, net debt and the
    interest-bearing-debt view are gone: ``st_borr``, ``lt_borr``,
    ``bond_payable`` and ``non_cur_liab_due_1y`` have no counterpart, and neither
    does ``goodwill`` (which ``DataWarnings.check_goodwill_ratio`` needs) or
    ``inventories``.

    ``holder_equity_total`` **includes** minority interest, so it fills
    ``total_hldr_eqy_inc_min_int`` exactly and ``total_hldr_eqy_exc_min_int``
    approximately — see ``_approx_parent_equity``.
    """
    df = _statement_frame(ctx, "balancesheet", mapping.PATH_BALANCE,
                          mapping.BALANCE_MAP, **kwargs)
    return _approx_parent_equity(df)


def _approx_parent_equity(df: pd.DataFrame) -> pd.DataFrame:
    """Fill ``total_hldr_eqy_exc_min_int`` from the inclusive figure.

    ``minority_int`` is not disclosed by fuyao, so the two equity figures cannot
    be separated. The inclusive number is copied across because leaving it NA
    would empty ROE, PB and book-value paths for every company, whereas the
    overstatement equals minority interest — typically low single-digit percent,
    and larger only for holding structures. The substitution is warned about once
    per process so it is never invisible.
    """
    if df.empty or "total_hldr_eqy_inc_min_int" not in df.columns:
        return df
    out = df.copy()
    filled = out["total_hldr_eqy_inc_min_int"]
    if filled.notna().any():
        derive.warn_once(
            "equity_incl_minority",
            "fuyao 仅披露含少数股东权益的股东权益合计，已用它近似归母权益"
            "（少数股东权益无数据源）；净资产相关指标略有高估",
        )
    out["total_hldr_eqy_exc_min_int"] = filled
    return out


def adapt_cashflow(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """现金流量表 — 5 of 13, and no depreciation/amortisation at all.

    Losing the three D&A add-backs removes EBITDA and FCFF, hence EV/EBITDA and
    the DCF built on FCFF. ``derived_metrics`` falls back to
    ``FCF = 经营现金流净额 − 购建固定资产等支付的现金``, which is a defensible free
    cash flow definition, just not the same one.
    """
    return _statement_frame(ctx, "cashflow", mapping.PATH_CASHFLOW,
                            mapping.CASHFLOW_MAP, **kwargs)

# ---------------------------------------------------------------------------
# fina_indicator
# ---------------------------------------------------------------------------

def _max_indicator_periods() -> int:
    raw = os.environ.get("FUYAO_INDICATOR_PERIODS", "").strip()
    try:
        return max(1, min(int(raw), 20))
    except (TypeError, ValueError):
        return 11  # 10 annual + latest interim


def _report_periods(kwargs: Dict[str, Any]) -> List[tuple]:
    """Decide which ``report=YYYY-N`` periods to request.

    fuyao's indicators endpoint serves **one report period per request**, so a
    10-year annual history is 10 round trips. The period list is therefore
    enumerated explicitly rather than inferred from a date window server-side.

    Returns ``[(report, end_date)]`` newest-first, containing only periods that
    have actually ended. Over-asking is *not* free: an unpublished period is
    supposed to answer 3002 (missing data, swallowed by the client) but was
    observed answering 5003 instead, which after retries raises — see
    :func:`_get_per_item` for why that used to empty the whole section.
    """
    period = str(kwargs.get("period") or "").replace("-", "") or None
    if period and len(period) == 8:
        quarter = mapping.QUARTER_SUFFIX.get(period[4:])
        if quarter:
            return [(f"{period[:4]}-{quarter}", period)]
        return []

    now = datetime.now(tz=CST)
    end_year = now.year
    start_year = None
    end_date = str(kwargs.get("end_date") or "").replace("-", "")
    start_date = str(kwargs.get("start_date") or "").replace("-", "")
    if len(end_date) >= 4 and end_date[:4].isdigit():
        end_year = int(end_date[:4])
    if len(start_date) >= 4 and start_date[:4].isdigit():
        start_year = int(start_date[:4])

    budget = _max_indicator_periods()
    today = now.strftime("%Y%m%d")
    periods: List[tuple] = []
    # Latest interim first: §12 关键财务指标 shows the most recent half-year beside
    # the annual series, and it is the row most likely to be missing. Skipped
    # before 06-30 has passed — a period that has not ended cannot be published.
    if end_year >= now.year and f"{now.year}0630" <= today:
        periods.append((f"{now.year}-2", f"{now.year}0630"))
    # Never ask for an annual period that has not ended yet. It is a guaranteed
    # wasted request, and it does not fail *quietly*: 600887.SH answered 5003
    # (upstream anomaly, retried then raised) rather than 3002 for the current
    # year, and that single raise used to discard all nine published years with
    # it. Starting one year lower buys a real extra year at the same cost.
    newest_annual = now.year if f"{now.year}1231" <= today else now.year - 1
    year = min(end_year, newest_annual)
    floor = start_year if start_year else year - budget
    while len(periods) < budget and year >= floor:
        periods.append((f"{year}-4", f"{year}1231"))
        year -= 1
    return periods


def _indicator_rows(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten ``abilities`` into ``{tushare_column: value}``.

    ``abilities`` is a fixed-order **array** of 5 buckets, not an object keyed by
    ability name, so it must be iterated — subscripting by name raises. Each
    bucket holds ``indicators: [{index_id, value}]`` where ``value`` is a *string*
    or null.

    Unknown ``index_id``s warn once and are skipped. The id catalog was recovered
    from an example page rather than a published dictionary, so it is certainly
    incomplete; raising on an unrecognised id would turn "fuyao added an
    indicator" into "the report cannot be generated".
    """
    out: Dict[str, Any] = {}
    for bucket in payload.get("abilities") or []:
        for entry in (bucket or {}).get("indicators") or []:
            index_id = (entry or {}).get("index_id")
            if not index_id:
                continue
            column = mapping.INDEX_ID_MAP.get(index_id)
            if column is None:
                derive.warn_once(
                    f"unknown_index_id:{index_id}",
                    f"未知财务指标 index_id={index_id}（ability="
                    f"{(bucket or {}).get('ability')}），已忽略",
                )
                continue
            out[column] = to_float((entry or {}).get("value"))
    return out


def adapt_fina_indicator(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """财务指标 — 24 ratios, one request per report period.

    ``profit_dedt`` (扣非归母净利润) is not a fuyao field; it is reconstructed as
    ``归母净利润 × 扣非加权ROE ÷ 加权ROE``, which requires the income statement, so one
    extra statement fetch happens per code. ``ebitda``, ``fcff``, ``netdebt`` and
    ``interestdebt`` cannot be reconstructed at all and stay NA.
    """
    columns = mapping.EXPECTED_COLUMNS["fina_indicator"]
    codes = _split_codes(kwargs.get("ts_code"))
    if not codes:
        return empty_frame(columns)

    periods = _report_periods(kwargs)
    if not periods:
        return empty_frame(columns)

    rows = []
    for code in codes:
        profits = {
            ms_to_yyyymmdd(i.get("period_end_ms")): i.get("parent_holder_net_profit")
            for i in _statement_items(ctx, mapping.PATH_INCOME, code, limit=20)
        }
        for report, end_date in periods:
            data = _get_per_item(
                ctx, mapping.PATH_INDICATORS,
                {"thscode": code, "report": report},
                what=f"财务指标 {report}",
                warn_key=f"indicator_period:{report}",
            )
            flat = _indicator_rows(data)
            if not flat:
                continue
            flat["ts_code"] = code
            flat["end_date"] = end_date
            flat["profit_dedt"] = derive.profit_dedt(
                flat.get("roe_dt"), flat.get("roe_waa"), profits.get(end_date))
            rows.append(flat)

    if not rows:
        return empty_frame(columns)
    return sort_desc(ensure_columns(pd.DataFrame(rows), columns), by="end_date")

# ---------------------------------------------------------------------------
# dividend
# ---------------------------------------------------------------------------

def _dash_date(value: Any) -> Optional[str]:
    """``YYYYMMDD`` → ``YYYY-MM-DD``.

    The corporate-actions endpoint takes ``from``/``to`` as dashed date strings,
    while every other windowed endpoint takes millisecond timestamps. They are not
    interchangeable — sending ms here yields 1002.
    """
    raw = str(value or "").replace("-", "")
    if len(raw) != 8 or not raw.isdigit():
        return None
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"


def adapt_dividend(ctx: Any, **kwargs: Any) -> pd.DataFrame:
    """分红历史, rebuilt from the ex-dividend event feed.

    fuyao has no dividend endpoint. What it has is
    ``corporate-actions/adjustment-factors``, which returns ``ex_date_ms``,
    ``dividend_per_share`` and ``per_share_bonus`` — the cash amount and the ex-date,
    but **no report period**, and Tushare's ``dividend`` is keyed by ``end_date``.
    ``derive.dividend_period`` bridges that with a calendar heuristic and every
    row it touches is flagged ``_derived_end_date = True`` so §6 can footnote it.

    One row per ex-dividend event is emitted rather than one row per period. That
    matches Tushare's shape, so a consumer summing by ``end_date`` still gets the
    annual total while one taking the newest row still gets the latest event —
    collapsing events would have quietly changed the second case.

    ``div_proc`` is set to 「实施」 because this feed only contains dividends that
    actually went ex; proposed-but-unapproved plans are invisible here, so a
    forward-looking dividend view is not available. ``cash_div`` (税后实派) is left
    NA — only the disclosed per-share amount is available, and guessing a tax rate
    to fill it would be inventing data.
    """
    columns = mapping.EXPECTED_COLUMNS["dividend"]
    codes = _split_codes(kwargs.get("ts_code"))
    if not codes:
        return empty_frame(columns)

    params_window = {}
    if _dash_date(kwargs.get("start_date")):
        params_window["from"] = _dash_date(kwargs.get("start_date"))
    if _dash_date(kwargs.get("end_date")):
        params_window["to"] = _dash_date(kwargs.get("end_date"))

    rows = []
    for code in codes:
        params = {"thscode": code, **params_window}
        data = ctx.get(mapping.PATH_ADJUSTMENT_FACTORS, params) or {}
        items = data.get("item") or []
        if not items:
            continue
        for item in items:
            ex_date = ms_to_yyyymmdd((item or {}).get("ex_date_ms"))
            cash = to_float((item or {}).get("dividend_per_share"))
            bonus = to_float((item or {}).get("per_share_bonus"))
            if ex_date is None or (cash is None and bonus is None):
                continue
            end_date = derive.dividend_period(ex_date)
            rows.append({
                "ts_code": code,
                "end_date": end_date,
                "ex_date": ex_date,
                "cash_div_tax": cash,
                "stk_div": bonus,
                "div_proc": "实施",
                "_derived_end_date": True,
            })

    if not rows:
        return empty_frame(columns)
    df = pd.DataFrame(rows).dropna(subset=["end_date"])
    if df.empty:
        return empty_frame(columns)
    derive.warn_once(
        "dividend_period_derived",
        "fuyao 无分红报告期字段，报告期由除权除息日推断（1-8月→上年年报，"
        "9-12月→当年中报）；分红率等比率为近似值",
    )
    return sort_desc(ensure_columns(df, columns), by="end_date")


#: ``api_name`` → adapter. ``provider.FuyaoProvider`` dispatches through this.
ADAPTERS = {
    "trade_cal": adapt_trade_cal,
    "stock_basic": adapt_stock_basic,
    "daily_basic": adapt_daily_basic,
    "daily": adapt_daily,
    "weekly": adapt_weekly,
    "income": adapt_income,
    "balancesheet": adapt_balancesheet,
    "cashflow": adapt_cashflow,
    "fina_indicator": adapt_fina_indicator,
    "dividend": adapt_dividend,
}
