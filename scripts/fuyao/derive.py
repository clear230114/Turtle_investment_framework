"""Derived quantities: what fuyao does not return but the project cannot lose.

Six things are reconstructed here (``docs/FUYAO_MIGRATION.md`` §6). Each one is
an *estimate*, and each is written so the estimate is visible rather than
disguised:

* every function returns ``None``/NaN instead of guessing when an input is
  missing, so a hole stays a hole;
* ``total_share`` is cross-checked against an independent second route and warns
  loudly when the two disagree by more than 20%;
* nothing here rounds, clips, or absolute-values a financial figure.

The single most consequential derivation is share count. Market capitalisation
and share count appear **nowhere** in the fuyao API (checked prices, valuations,
market dumps, special-data, index and auction endpoints — only the auction
snapshot has ``float_market_cap``), yet ``total_mv`` is read at 29 sites. So it
is rebuilt from EPS, which is exact only to the precision of the disclosed EPS.
"""

from __future__ import annotations

import math
import sys
from typing import Any, Dict, Optional, Set

import pandas as pd

from .convert import to_float
from .mapping import PATH_INDEX_CATALOG, PATH_INDEX_CONSTITUENTS

#: Keys already warned about, so a per-symbol loop over 4000 stocks emits one
#: line rather than 4000. Reset only by process restart.
_WARNED: Set[str] = set()


def warn_once(key: str, message: str) -> None:
    """Emit ``message`` on stderr the first time ``key`` is seen.

    stderr, not stdout: Phase 1A writes its Markdown data pack to stdout in some
    invocations, and a warning interleaved into the document would corrupt it.
    """
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(f"[fuyao] {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Share count and market capitalisation
# ---------------------------------------------------------------------------

def total_share_from_eps(
    parent_net_profit: Any,
    basic_eps: Any,
) -> Optional[float]:
    """Estimate total shares outstanding (股) as 归母净利润 ÷ 基本每股收益.

    Both inputs come from the same income statement period, so the quotient is
    the *weighted average* share count for that period — not the point-in-time
    count on the balance-sheet date. For a company that did not issue or buy back
    stock the two are identical; after a large placement the estimate lags.

    Returns None when either input is missing or ``basic_eps`` is at/near zero.
    A near-zero denominator is the dangerous case: a company earning 0.001元/share
    would otherwise yield a share count off by orders of magnitude, which then
    propagates into ``total_mv`` and every market-cap filter. The 1-分 floor is
    deliberately coarse for that reason.
    """
    profit = to_float(parent_net_profit)
    eps = to_float(basic_eps)
    if profit is None or eps is None:
        return None
    if abs(eps) < 0.01:
        return None
    shares = profit / eps
    if shares <= 0 or not math.isfinite(shares):
        return None
    return shares


def payout_ratio(
    dividend_per_share: Any,
    basic_eps: Any,
) -> Optional[float]:
    """分红率 (%) as 每股分红 ÷ 基本每股收益 — the per-share route.

    fuyao publishes no ``base_share`` (分红基数股本), so the Tushare formula
    ``现金分红 × 基数股本 ÷ 归母净利润`` has no inputs here. Dividing two per-share
    figures from the same period is the exact same ratio with the share count
    cancelled out, which makes it *better* than the original: no unit factor, no
    股/万股 conversion, and no dependence on the share estimate in
    :func:`total_share_from_eps`.

    ``dividend_per_share`` should already be the period total — sum every
    ex-dividend event attributed to the period before calling, or an
    interim-plus-final payer reads as half its real payout.

    Returns None when either input is missing or EPS is at/below zero: a loss-making
    year has no meaningful payout ratio, and a near-zero EPS would print a
    four-digit percentage that is arithmetic, not information.
    """
    dps = to_float(dividend_per_share)
    eps = to_float(basic_eps)
    if dps is None or eps is None or eps <= 0.01:
        return None
    ratio = dps / eps * 100
    if not math.isfinite(ratio):
        return None
    return ratio


def cross_check_total_share(
    ts_code: str,
    shares: Optional[float],
    last_price: Any,
    pb_mrq: Any,
    holder_equity_total: Any,
    tolerance: float = 0.20,
) -> Optional[float]:
    """Validate the EPS-derived share count against an independent route.

    Second route: ``总市值 ≈ pb_mrq × 归属股东权益``, therefore
    ``股数 ≈ pb_mrq × 权益 ÷ 最新价``. It shares no inputs with the EPS route, so
    agreement is real evidence and disagreement localises the fault.

    Divergence beyond ``tolerance`` warns and the EPS estimate is still returned:
    the check exists to tell the user the number is soft, not to substitute a
    different soft number silently. Common legitimate causes are a share issue
    during the period, and ``pb_mrq`` being computed against a later equity
    balance than the statement we have.
    """
    if shares is None:
        return None
    price = to_float(last_price)
    pb = to_float(pb_mrq)
    equity = to_float(holder_equity_total)
    if not price or pb is None or equity is None or price <= 0:
        return shares
    alt = pb * equity / price
    if alt <= 0 or not math.isfinite(alt):
        return shares
    divergence = abs(alt - shares) / shares
    if divergence > tolerance:
        warn_once(
            f"share_xcheck:{ts_code}",
            f"{ts_code} 股数推导存在分歧: EPS 路径 {shares / 1e8:.2f} 亿股 vs "
            f"PB 路径 {alt / 1e8:.2f} 亿股 (偏差 {divergence:.0%})。"
            "已采用 EPS 路径；总市值相关指标请按估计值看待。",
        )
    return shares


def market_cap(last_price: Any, shares: Optional[float]) -> Optional[float]:
    """总市值 in 元 = 最新价 × 总股数. Caller converts to Tushare's 万元."""
    price = to_float(last_price)
    if price is None or shares is None or price <= 0:
        return None
    return price * shares


def per_share(numerator: Any, shares: Optional[float]) -> Optional[float]:
    """Generic per-share figure — used for ``bps`` (权益/股) and ``ocfps`` (经营现金流/股)."""
    value = to_float(numerator)
    if value is None or not shares:
        return None
    return value / shares


def profit_dedt(
    roe_dt: Any,
    roe_waa: Any,
    parent_net_profit: Any,
) -> Optional[float]:
    """Estimate 扣非归母净利润 from the ratio of deducted to weighted-average ROE.

    ``扣非净利润 ≈ 归母净利润 × (扣非加权ROE ÷ 加权ROE)``. Both ROEs are computed
    against the same average-equity denominator, so it cancels and the ratio is
    the ratio of the two profit figures.

    Returns None when ``roe_waa`` is at/near zero — a company at break-even has
    an unstable ratio, and the screener would rather see 「-」 than a fabricated
    number, since ``profit_dedt`` feeds an earnings-quality score.
    """
    dt = to_float(roe_dt)
    waa = to_float(roe_waa)
    profit = to_float(parent_net_profit)
    if dt is None or waa is None or profit is None:
        return None
    if abs(waa) < 0.5:  # ROE in percent; below 0.5% the ratio is noise
        return None
    result = profit * (dt / waa)
    return result if math.isfinite(result) else None

# ---------------------------------------------------------------------------
# Weekly bars
# ---------------------------------------------------------------------------

def resample_weekly(daily: pd.DataFrame) -> pd.DataFrame:
    """Aggregate daily bars into weekly bars, Tushare ``weekly`` shape.

    fuyao's ``prices/historical`` accepts ``interval=1d`` only, so §11 十年周线行情
    (520 weekly bars) has to be built locally from ~2400 daily bars.

    Grouping is by **ISO week**, and ``trade_date`` is the last *actual trading
    day* in the group rather than the calendar Friday — Tushare's convention, and
    the one that survives holidays. A week containing a single trading day
    (Spring Festival, National Day) still produces one bar, as it should.
    """
    if daily is None or daily.empty or "trade_date" not in daily.columns:
        return daily if daily is not None else pd.DataFrame()

    df = daily.copy()
    stamps = pd.to_datetime(df["trade_date"], format="%Y%m%d", errors="coerce")
    keep = stamps.notna()
    if not keep.any():
        return df.iloc[0:0]
    df = df.loc[keep].copy()
    df["_dt"] = stamps.loc[keep]
    df = df.sort_values("_dt", kind="mergesort")

    iso = df["_dt"].dt.isocalendar()
    df["_wk"] = iso["year"].to_numpy() * 100 + iso["week"].to_numpy()

    for col in ("open", "high", "low", "close", "vol", "amount"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    spec: Dict[str, Any] = {"trade_date": "last"}
    if "ts_code" in df.columns:
        spec["ts_code"] = "last"
    for col, how in (("open", "first"), ("high", "max"), ("low", "min"),
                     ("close", "last"), ("vol", "sum"), ("amount", "sum")):
        if col in df.columns:
            spec[col] = how

    weekly = df.groupby("_wk", sort=True).agg(spec).reset_index(drop=True)

    if "close" in weekly.columns:
        weekly["pre_close"] = weekly["close"].shift(1)
        weekly["change"] = weekly["close"] - weekly["pre_close"]
        # Guard the divide: a suspended stock can carry a 0 close in some feeds,
        # and inf pct_chg would poison downstream mean/std of the return series.
        weekly["pct_chg"] = pd.Series(
            [
                (c - p) / p * 100.0
                if (p is not None and pd.notna(p) and p != 0 and pd.notna(c))
                else float("nan")
                for c, p in zip(weekly["close"], weekly["pre_close"])
            ],
            index=weekly.index,
        )

    return (weekly.sort_values("trade_date", ascending=False, kind="mergesort")
                  .reset_index(drop=True))


# ---------------------------------------------------------------------------
# Dividend report-period attribution
# ---------------------------------------------------------------------------

def dividend_period(ex_date: Optional[str]) -> Optional[str]:
    """Guess the report period a dividend belongs to, from its ex-dividend date.

    fuyao's ``corporate-actions/adjustment-factors`` returns ``ex_date_ms`` and
    ``dividend_per_share`` but **no report period**, while Tushare's ``dividend``
    is keyed by ``end_date``. §6 的启发式:

    * ex-date in Jan–Aug  → 上一年度年报 ``{y-1}1231`` (A-share annual dividends
      are approved at the AGM and paid Apr–Jul, so this covers the bulk);
    * ex-date in Sep–Dec  → 当年中报 ``{y}0630``.

    This is a **heuristic, not a fact**, and rows produced through it carry
    ``_derived_end_date = True`` so §6 can footnote them. It mis-attributes
    special dividends and companies that pay quarterly. Payout *ratios* computed
    from it are therefore approximate; the DPS totals themselves are exact.
    """
    if not ex_date or len(str(ex_date)) != 8 or not str(ex_date).isdigit():
        return None
    text = str(ex_date)
    year = int(text[:4])
    month = int(text[4:6])
    if month <= 8:
        return f"{year - 1}1231"
    return f"{year}0630"

# ---------------------------------------------------------------------------
# Industry classification (reverse index)
# ---------------------------------------------------------------------------

def build_industry_map(fetch: Any) -> Dict[str, str]:
    """Build ``{thscode: 行业名称}`` by inverting THS industry-index membership.

    fuyao's ticker endpoints return ``thscode, ticker, name, exchange,
    asset_type, currency`` and nothing else — no ``industry``, ``area``,
    ``market`` or ``list_date``. The only industry signal in the whole API is
    membership of a 同花顺行业指数, which is exposed the wrong way round: index →
    constituents. So the map is built by walking every industry index once and
    inverting it.

    Cost: 1 catalog call + one call per industry index (~90 at ~5 QPS ≈ 20s).
    The caller is expected to cache the result for 30 days — industry membership
    changes on a quarterly-at-best cadence, so a fresh build per run would be
    pure waste.

    Args:
        fetch: callable ``(path, params) -> data`` — normally
            ``FuyaoClient.get``. Injected rather than imported so this stays
            unit-testable without a network or an API key.

    Returns:
        ``{thscode: name}``. Empty dict if the catalog is unavailable — callers
        must treat a missing industry as 「-」, not as an error. A stock in two
        industry indexes keeps the **first** one seen; THS industry classification
        is nominally exclusive, and picking arbitrarily-but-deterministically
        beats emitting a list that no downstream consumer can render.
    """
    catalog = fetch(PATH_INDEX_CATALOG, {"tag": "industry"}) or {}
    indexes = catalog.get("item") or []
    if not indexes:
        warn_once("industry_catalog",
                  "行业指数目录为空，§1 基本信息的「行业」将显示为 -")
        return {}

    mapping: Dict[str, str] = {}
    failures = 0
    for entry in indexes:
        code = (entry or {}).get("thscode")
        label = (entry or {}).get("name")
        if not code or not label:
            continue
        try:
            payload = fetch(PATH_INDEX_CONSTITUENTS, {"thscode": code}) or {}
        except Exception:
            # One bad index must not abandon the other 89. Counted, reported once.
            failures += 1
            continue
        for member in payload.get("item") or []:
            member_code = (member or {}).get("thscode")
            if member_code and member_code not in mapping:
                mapping[member_code] = label

    if failures:
        warn_once("industry_partial",
                  f"{failures}/{len(indexes)} 个行业指数成分股拉取失败，"
                  "行业映射不完整")
    return mapping


def index_name_map(fetch: Any, tag: str = "industry") -> Dict[str, str]:
    """``{index thscode: name}`` for one catalog tag — used by the self-check."""
    catalog = fetch(PATH_INDEX_CATALOG, {"tag": tag}) or {}
    return {
        (e or {}).get("thscode"): (e or {}).get("name")
        for e in (catalog.get("item") or [])
        if (e or {}).get("thscode")
    }
