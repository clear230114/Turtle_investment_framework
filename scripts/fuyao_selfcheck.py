#!/usr/bin/env python3
"""逐端点联调自检 —— 唯一能碰到真实接口的验证层。

单元测试证明的是「适配层按*文档约定*的形状工作」。文档可能写错，接口可能改版，
单位可能与描述不符——这些只有真实请求能发现。这个脚本就是验证分层里的 (b)：

    (a) 契约一致性  pytest + mock fixture        ✅ 沙箱可跑
    (b) 真实响应形状  本脚本                      ❌ 必须本机
    (c) 端到端产物   tushare_collector.py 跑完 16 节  ❌ 必须本机

用法::

    python scripts/fuyao_selfcheck.py                    # 默认 600519.SH
    python scripts/fuyao_selfcheck.py --code 600887.SH
    python scripts/fuyao_selfcheck.py --industry         # 额外验行业反查（~90 请求）
    python scripts/fuyao_selfcheck.py --strict           # WARN 也算失败

三个机制值得说明：

**为什么要快照 ``derive._WARNED``。** ``safe_call`` 对数据类失败一律不抛异常，
只返回空表——空表因此是**歧义**的：可能这只股票真没这段数据，可能接口报错被降级
了，可能适配器内部炸了。进程内唯一记录原因的地方就是 ``warn_once`` 的去重集合。
所以每次 ``safe_call`` 前后各取一次快照，差集就是这次调用的真实失败原因。

**为什么要包 ``provider.get`` 而不是 ``client.get``。** 包 provider 层拿到的正是
适配器看见的东西（含交易日历的进程内记忆化），这样落盘的原始 payload 与适配结果
一一对应，可以离线核对某个字段到底是接口没给还是适配器漏了。

**Key 安全。** Key 只走 ``FuyaoClient`` 内部构造的 ``X-api-key`` 请求头，
recorder 拿不到 headers，落盘的 ``path`` + ``params`` + ``data`` 里不含任何 Key
material。这是刻意的设计——所以本脚本可以放心地把整份原始响应写进文件。

**大数据纪律。** 原始响应、适配后的 DataFrame 全部写 ``output/selfcheck/``，
终端只报每个端点的行数、请求数、逐项通过/失败。窗口都取最小可判断的长度
（行情 45 天、周线 400 天、财报 3 期），不做全市场、不做十年拉取。

**刻意不做的检查**：``total_mv ≈ close × total_share``。``total_mv`` 就是这么算
出来的，等式恒成立，测它等于什么都没测。真正的三角验证是
``pb × 权益 ÷ 价格`` 对 ``total_share``（两条路径不共享输入），以及
``circ_mv ≤ total_mv``——后者是整条派生链的**单位锚**，见 ``check_daily_basic``。
"""

from __future__ import annotations

import argparse
import getpass
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
from fuyao import (  # noqa: E402
    FuyaoAuthError,
    FuyaoProvider,
    auth_failure_hint,
    describe_key_source,
    key_fingerprint,
    key_shape_problems,
    resolved_key_fingerprint,
)
from fuyao import derive, mapping  # noqa: E402
from fuyao.client import API_KEY_ENV, API_KEY_ENV_ALIASES  # noqa: E402
from fuyao.errors import FuyaoApiError  # noqa: E402
from fuyao.provider import UNSUPPORTED_APIS  # noqa: E402

DEFAULT_CODE = "600519.SH"
DEFAULT_OUT_DIR = os.path.join("output", "selfcheck")

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
_MARK = {PASS: "✅", FAIL: "❌", WARN: "⚠️ ", SKIP: "··"}


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

@dataclass
class Check:
    """One assertion about the live response."""

    name: str
    status: str
    detail: str = ""


@dataclass
class Probe:
    """One ``safe_call`` and everything observable about it."""

    api: str
    label: str
    kwargs: Dict[str, Any] = field(default_factory=dict)
    rows: int = 0
    cols: int = 0
    seconds: float = 0.0
    requests: int = 0
    warnings: List[str] = field(default_factory=list)
    checks: List[Check] = field(default_factory=list)

    def add(self, name: str, ok: Optional[bool], detail: str = "",
            soft: bool = False) -> None:
        """Record a check. ``ok=None`` means "could not be evaluated" → SKIP."""
        if ok is None:
            status = SKIP
        elif ok:
            status = PASS
        else:
            status = WARN if soft else FAIL
        self.checks.append(Check(name, status, detail))

    @property
    def failed(self) -> int:
        return sum(1 for c in self.checks if c.status == FAIL)

    @property
    def warned(self) -> int:
        return sum(1 for c in self.checks if c.status == WARN)


# ---------------------------------------------------------------------------
# Recorder — raw payloads and degradation causes
# ---------------------------------------------------------------------------

class Recorder:
    """Wrap ``provider.get`` to capture raw payloads, and diff ``derive._WARNED``.

    The ``get`` swap is on the *instance*, so the class stays untouched and a
    second provider in the same process is unaffected. Restored by
    :meth:`release` so a caller that keeps using the provider afterwards gets
    the unwrapped method back.
    """

    def __init__(self, provider: FuyaoProvider):
        self.provider = provider
        self._original = provider.get
        self.calls: List[Dict[str, Any]] = []
        provider.get = self._get  # type: ignore[method-assign]

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        started = time.monotonic()
        try:
            data = self._original(path, params)
        except Exception as exc:
            self.calls.append({
                "path": path, "params": params,
                "error": f"{type(exc).__name__}: {exc}",
                "seconds": round(time.monotonic() - started, 3),
            })
            raise
        self.calls.append({
            "path": path, "params": params, "data": data,
            "seconds": round(time.monotonic() - started, 3),
        })
        return data

    def release(self) -> None:
        self.provider.get = self._original  # type: ignore[method-assign]

    def run(self, probe: Probe, api: str, **kwargs: Any) -> pd.DataFrame:
        """Issue one ``safe_call`` and fill in the probe's observability fields."""
        before_calls = len(self.calls)
        before_requests = self.provider.request_count
        before_warned = set(derive._WARNED)
        started = time.monotonic()
        df = self.provider.safe_call(api, **kwargs)
        probe.seconds = round(time.monotonic() - started, 2)
        probe.requests = self.provider.request_count - before_requests
        probe.warnings = sorted(derive._WARNED - before_warned)
        probe.kwargs = {k: v for k, v in kwargs.items()}
        probe.rows = 0 if df is None else len(df)
        probe.cols = 0 if df is None else len(df.columns)
        probe._payloads = self.calls[before_calls:]  # type: ignore[attr-defined]
        return df if df is not None else pd.DataFrame()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def num(value: Any) -> Optional[float]:
    """Coerce to float, mapping ``pd.NA``/None/NaN/'' to None.

    Not ``float(value)`` guarded by ``if value``: the adapters fill unsourced
    columns with ``pd.NA``, and ``bool(pd.NA)`` raises
    ``TypeError: boolean value of NA is ambiguous``.
    """
    if value is None or value is pd.NA:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def text(value: Any, dash: str = "—") -> str:
    """Stringify a cell for a check's ``detail``, never printing ``<NA>``.

    ``str(pd.NA)`` is the literal ``"<NA>"`` and ``str(float('nan'))`` is
    ``"nan"``; both read as data in the report and, worse, ``"<NA>"`` sorts
    *above* every digit (``0x3C`` > ``0x39``), so one leaking into a set of
    ``YYYYMMDD`` strings makes ``max()`` return it and quietly breaks every
    「最新交易日」 comparison downstream.
    """
    if value is None:
        return dash
    try:
        if pd.isna(value):
            return dash
    except (TypeError, ValueError):
        pass
    out = str(value)
    return out if out.strip() else dash


def has_text(value: Any) -> bool:
    """True when the cell carries an actual string value.

    Neither pre-migration spelling works: ``bool(value)`` raises on ``pd.NA``
    and ``str(value) != "nan"`` still accepts ``"<NA>"``.
    """
    return text(value, dash="") != ""


def flag(value: Any) -> Optional[bool]:
    """Tri-state truthiness: True / False / None for a missing cell."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return bool(value)


def cell(df: pd.DataFrame, row: int, column: str) -> Optional[float]:
    """Numeric value at ``(row, column)``, or None if absent/NA."""
    if df.empty or column not in df.columns or row >= len(df):
        return None
    return num(df.iloc[row][column])


def is_yyyymmdd(value: Any) -> bool:
    text = "" if value is None or value is pd.NA else str(value)
    return len(text) == 8 and text.isdigit() and "1900" <= text[:4] <= "2100"


def all_dates_ok(series: pd.Series) -> bool:
    values = [v for v in series.tolist() if not (v is None or v is pd.NA)]
    return bool(values) and all(is_yyyymmdd(v) for v in values)


def is_desc(series: pd.Series) -> bool:
    """Newest-first with no duplicates — the ordering contract for every frame."""
    values = [str(v) for v in series.tolist() if not (v is None or v is pd.NA)]
    return values == sorted(values, reverse=True) and len(set(values)) == len(values)


def all_na(df: pd.DataFrame, columns: Sequence[str]) -> List[str]:
    """Columns from ``columns`` that carry at least one non-NA value."""
    return [c for c in columns
            if c in df.columns and df[c].notna().any()]


def rel_gap(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """|a−b| ÷ mean(|a|,|b|). None when either side is missing or both are 0."""
    if a is None or b is None:
        return None
    denom = (abs(a) + abs(b)) / 2
    if denom == 0:
        return 0.0
    return abs(a - b) / denom


def pct(value: Optional[float]) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def yyyymmdd(days_ago: int = 0) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y%m%d")


def _jsonable(obj: Any) -> Any:
    """Make a payload safe for ``json.dump``.

    ``kwargs`` can hold anything a caller passed — including numpy scalars from a
    frame — and a single unserialisable value would lose the whole raw payload
    file, which is the artefact this script exists to produce. ``default=str`` on
    ``json.dump`` covers leaves; this walks containers so dict *keys* are strings
    too.
    """
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    return str(obj)


# ---------------------------------------------------------------------------
# The self-check
# ---------------------------------------------------------------------------

class SelfCheck:
    """Runs every probe in order, keeping frames for cross-endpoint checks.

    Order matters: ``trade_cal`` supplies the trading-day set that
    ``weekly``/``daily_basic`` are checked against, ``balancesheet`` supplies the
    equity the share-count triangulation needs, and ``income`` supplies the EPS
    the dividend payout check divides by. Each is fetched once and reused rather
    than re-requested.
    """

    def __init__(self, code: str, provider: FuyaoProvider, out_dir: str,
                 with_industry: bool = False):
        self.code = code
        self.provider = provider
        self.recorder = Recorder(provider)
        self.out_dir = out_dir
        self.with_industry = with_industry
        self.probes: List[Probe] = []
        self.frames: Dict[str, pd.DataFrame] = {}
        self.trading_days: set = set()
        #: Earliest day the calendar endpoint could reach on this run. Anything
        #: older is outside its coverage, not an invalid date — see
        #: :meth:`_in_calendar`.
        self.calendar_start: Optional[str] = None

    # -- plumbing ----------------------------------------------------------

    def probe(self, api: str, label: str, **kwargs: Any) -> tuple:
        p = Probe(api=api, label=label)
        self.probes.append(p)
        df = self.recorder.run(p, api, **kwargs)
        self.frames[api] = df
        self._dump(p, df)
        self._report(p)
        return p, df

    def _dump(self, p: Probe, df: pd.DataFrame) -> None:
        """Write the raw payloads and the adapted frame; never print them.

        The CSV is the artefact a human actually reads to confirm units — a
        magnitude error is obvious in a column of numbers and invisible in a
        pass/fail line.
        """
        os.makedirs(self.out_dir, exist_ok=True)
        stem = os.path.join(self.out_dir, p.api)
        payloads = getattr(p, "_payloads", [])
        with open(f"{stem}.raw.json", "w", encoding="utf-8") as handle:
            json.dump({"api": p.api, "kwargs": _jsonable(p.kwargs),
                       "requests": payloads, "warnings": p.warnings},
                      handle, ensure_ascii=False, indent=2, default=str)
        if not df.empty:
            df.to_csv(f"{stem}.frame.csv", index=False, encoding="utf-8-sig")

    def _report(self, p: Probe) -> None:
        print(f"\n[{p.api}] {p.label}")
        print(f"  行数 {p.rows} · 列数 {p.cols} · 请求 {p.requests} 次 · {p.seconds}s")
        for message in p.warnings:
            print(f"  ⚠️  降级/告警键: {message}")

    def emit(self, p: Probe) -> None:
        """Print a probe's checks. Called after the check functions fill them in."""
        for c in p.checks:
            line = f"  {_MARK[c.status]} {c.name}"
            if c.detail:
                line += f" — {c.detail}"
            print(line)

    # -- 1. trade_cal ------------------------------------------------------

    #: How far back the calendar probe asks. fuyao's calendar endpoint takes no
    #: parameters and always returns exactly ``[今日-1年, 今日]``
    #: (``adapters.adapt_trade_cal``), so asking for more than a year buys nothing
    #: and trips the ``calendar_window`` degradation warning on every single run.
    #: 360 stays just inside the server's own horizon.
    _CAL_DAYS = 360

    def check_trade_cal(self) -> None:
        """Trading calendar. Also builds the day set the other probes reuse.

        The window is one request regardless of width — the endpoint returns the
        whole calendar and the adapter filters locally — but it is *capped* at one
        year upstream. :attr:`_CAL_DAYS` therefore stays inside that cap, and the
        earliest covered day is published as :attr:`calendar_start` so the daily
        and weekly probes can tell "not a trading day" apart from "older than the
        calendar can reach".
        """
        p, df = self.probe("trade_cal", f"交易日历（{self._CAL_DAYS} 天窗口，1 次请求）",
                           exchange="SSE", start_date=yyyymmdd(self._CAL_DAYS),
                           end_date=yyyymmdd(0))
        p.add("返回非空", p.rows > 0, f"{p.rows} 个交易日")
        if p.rows:
            p.add("cal_date 为 YYYYMMDD", all_dates_ok(df["cal_date"]))
            opens = {text(v) for v in df["is_open"].tolist()}
            p.add("is_open 恒为 1", opens == {"1"},
                  f"实际取值 {sorted(opens)}；接口只返回交易日，非交易日不出现")
            # Keep only well-formed dates. A single missing cell stringified to
            # "<NA>" would sort above every digit and make ``max()`` on this set
            # return it, silently disabling the daily_basic staleness check and
            # the two cross-endpoint 「每个 trade_date 都是交易日」 checks.
            raw_dates = [text(v, dash="") for v in df["cal_date"].tolist()]
            self.trading_days = {d for d in raw_dates if is_yyyymmdd(d)}
            dropped = len(raw_dates) - len(self.trading_days)
            p.add("每个 cal_date 都可用于比较", dropped == 0,
                  f"{dropped} 个日期缺失或格式异常，已从交易日集合剔除"
                  if dropped else f"{len(self.trading_days)} 个日期进入交叉验证集合")
            self.calendar_start = min(self.trading_days) if self.trading_days else None
            inside = all(yyyymmdd(self._CAL_DAYS) <= d <= yyyymmdd(0)
                         for d in self.trading_days)
            p.add("本地窗口过滤生效", inside, "所有日期落在请求区间内")
            span = ((max(self.trading_days), min(self.trading_days))
                    if self.trading_days else ("—", "—"))
            expected = self._CAL_DAYS * 5 / 7
            p.add("交易日密度合理", 0.6 * expected <= p.rows <= 1.05 * expected,
                  f"{p.rows} 个交易日 / {self._CAL_DAYS} 自然日，区间 {span[1]}~{span[0]}",
                  soft=True)
        self.emit(p)

    def _in_calendar(self, dates: Sequence[Any]) -> tuple:
        """Split ``dates`` into (checkable, out_of_range) against the calendar.

        A bar older than :attr:`calendar_start` is not evidence of a bad date —
        the calendar endpoint simply cannot reach that far back (one-year cap).
        Asserting membership for those turned a *coverage* limit into a red ❌ on
        every run, which is the worst kind of failing check: real but unactionable.
        """
        checkable, outside = [], []
        for value in dates:
            day = text(value, dash="")
            if self.calendar_start and day and day < self.calendar_start:
                outside.append(day)
            else:
                checkable.append(day)
        return checkable, outside

    # -- 2. stock_basic ----------------------------------------------------

    def check_stock_basic(self) -> None:
        """Ticker directory for one code.

        ``fields`` deliberately omits ``industry``: the adapter builds the THS
        industry reverse map whenever industry is requested (or when no fields
        are given at all), and that costs ~90 requests. It is a separate opt-in
        probe instead — see :meth:`check_industry`.
        """
        fields = "ts_code,symbol,name,market,exchange,curr_type"
        p, df = self.probe("stock_basic", "代码表单只查询（1 次请求）",
                           ts_code=self.code, fields=fields)
        p.add("恰好 1 行", p.rows == 1, f"{p.rows} 行")
        if p.rows:
            row = df.iloc[0]
            p.add("ts_code 回显一致", text(row.get("ts_code")) == self.code)
            name = row.get("name")
            p.add("name 非空", has_text(name), text(name))
            p.add("market 由代码前缀推得", has_text(row.get("market")),
                  text(row.get("market")))
            p.add("list_status 恒为 L", text(row.get("list_status")) == "L",
                  "接口只返回在市代码；退市股不以 D 出现（存活偏差，见 §7）")
            absent = all_na(df, ("area", "list_date", "fullname", "enname",
                                 "cnspell", "is_hs"))
            p.add("无源字段保持 NA", not absent,
                  f"意外有值: {absent}" if absent else
                  "area/list_date/fullname/enname/cnspell/is_hs 均无数据源")
        self.emit(p)

    # -- 3. daily ----------------------------------------------------------

    def check_daily(self) -> None:
        """日线行情。这里的单位检查是全脚本唯一能自我闭合的一处。

        ``vol``（手，÷100）和 ``amount``（千元，÷1000）是四个非 1 单位因子里的两个，
        而它们可以互相校验：``amount × 1000`` 是成交额（元），
        ``vol × 100 × close`` 是用股数重建的同一个量，比值即 VWAP ÷ 收盘价，
        必须落在 1 附近。任一因子错了，比值会差 100 倍——这正是六处按 ``df["vol"]``
        均值定仓位的代码会被静默带偏的地方。
        """
        p, df = self.probe("daily", "日线行情（45 天窗口）", ts_code=self.code,
                           start_date=yyyymmdd(45), end_date=yyyymmdd(0))
        p.add("返回非空", p.rows > 0, f"{p.rows} 根日线")
        if not p.rows:
            self.emit(p)
            return

        p.add("trade_date 为 YYYYMMDD", all_dates_ok(df["trade_date"]))
        p.add("按日期倒序且无重复", is_desc(df["trade_date"]),
              f"{df['trade_date'].iloc[-1]} ~ {df['trade_date'].iloc[0]}")
        checkable, outside = self._in_calendar(df["trade_date"].tolist())
        p.add("每个 trade_date 都是交易日",
              None if not self.trading_days or not checkable else
              all(d in self.trading_days for d in checkable),
              ("交易日历为空，跳过" if not self.trading_days else
               f"与 trade_cal 交叉验证 {len(checkable)} 根"
               + (f"；{len(outside)} 根早于日历起点 {self.calendar_start}，"
                  "不在其覆盖范围内故不判定" if outside else "")))

        bad_ohlc = []
        for _, row in df.iterrows():
            o, h, l, c = (num(row["open"]), num(row["high"]),
                          num(row["low"]), num(row["close"]))
            if None in (o, h, l, c):
                continue
            if h < max(o, c) or l > min(o, c) or l <= 0:
                bad_ohlc.append(text(row["trade_date"]))
        p.add("OHLC 自洽（high ≥ open/close ≥ low > 0）", not bad_ohlc,
              f"异常 {len(bad_ohlc)} 根: {bad_ohlc[:3]}" if bad_ohlc
              else f"{p.rows} 根全部自洽")
        self._check_daily_units(p, df)
        self.emit(p)

    def _check_daily_units(self, p: Probe, df: pd.DataFrame) -> None:
        """Unit ratio plus the three locally-computed columns.

        ``pre_close``/``change``/``pct_chg`` are not fetched — the historical
        endpoint returns no previous close, so the adapter shifts the series
        itself. That makes these identities a check on *our* arithmetic, not on
        the API, which is exactly why they belong here: a shift in the wrong
        direction would invert every return in §11 without changing any row count.
        """
        ratios = []
        for _, row in df.iterrows():
            amount, vol, close = num(row["amount"]), num(row["vol"]), num(row["close"])
            if amount and vol and close:
                ratios.append(amount * 1000 / (vol * 100 * close))
        median = sorted(ratios)[len(ratios) // 2] if ratios else None
        p.add("成交额/成交量单位一致（千元 vs 手）",
              None if median is None else 0.7 <= median <= 1.4,
              f"中位 VWAP÷收盘 = {median:.4f}，应在 1 附近；错一个 100 因子会落到 "
              "0.01 或 100" if median is not None else "amount/vol/close 缺失")

        p.add("最旧一根无 pre_close", num(df.iloc[-1]["pre_close"]) is None,
              "本地 shift 得到，最旧一根没有前收是正确的，不应补 0")
        if len(df) < 2:
            return
        prev = num(df.iloc[1]["close"])
        gap = rel_gap(num(df.iloc[0]["pre_close"]), prev)
        p.add("pre_close 接续上一根收盘", None if gap is None else gap < 1e-9,
              f"{num(df.iloc[0]['pre_close'])} vs 次新收盘 {prev}")

        bad_change, bad_pct = [], []
        for i in range(len(df) - 1):
            close, pre = num(df.iloc[i]["close"]), num(df.iloc[i]["pre_close"])
            change, pct = num(df.iloc[i]["change"]), num(df.iloc[i]["pct_chg"])
            date = text(df.iloc[i]["trade_date"])
            if None in (close, pre, change) or pre == 0:
                continue
            if abs(change - (close - pre)) > 1e-6:
                bad_change.append(date)
            if pct is not None and abs(pct - (close - pre) / pre * 100) > 1e-6:
                bad_pct.append(date)
        p.add("change = close − pre_close", not bad_change,
              f"异常 {bad_change[:3]}" if bad_change else "逐根恒等")
        p.add("pct_chg 为百分数而非比率", not bad_pct,
              f"异常 {bad_pct[:3]}" if bad_pct else
              "逐根等于 (close−pre)/pre×100，量级为 %（如 1.5 表示 1.5%）")

    # -- 4. weekly ---------------------------------------------------------

    def check_weekly(self) -> None:
        """周线 —— 本地重采样，所以检查的是聚合规则而不是接口。

        ``interval`` 上游只接受 ``1d``，周线是把日线按 ISO 周聚合出来的，
        ``trade_date`` 取当周**最后一个真实交易日**（Tushare 口径，能扛节假日）。
        两条最有信息量的断言：每个 ``trade_date`` 必须是真实交易日（否则说明取了
        日历上的周五），最新一根的收盘必须等于日线最新收盘（否则 ``last`` 聚合取错
        了方向，整段收益序列会反过来）。
        """
        p, df = self.probe("weekly", "周线（400 天窗口，日线分页后本地聚合）",
                           ts_code=self.code, start_date=yyyymmdd(400),
                           end_date=yyyymmdd(0))
        p.add("返回非空", p.rows > 0, f"{p.rows} 根周线")
        if not p.rows:
            self.emit(p)
            return

        p.add("按日期倒序且无重复", is_desc(df["trade_date"]),
              f"{df['trade_date'].iloc[-1]} ~ {df['trade_date'].iloc[0]}")
        p.add("周线根数与窗口相符", 40 <= p.rows <= 62,
              f"{p.rows} 根 / 约 57 周（400 自然日）", soft=True)
        w_checkable, w_outside = self._in_calendar(df["trade_date"].tolist())
        p.add("trade_date 是真实交易日而非日历周五",
              None if not self.trading_days or not w_checkable else
              all(d in self.trading_days for d in w_checkable),
              ("交易日历为空，跳过" if not self.trading_days else
               f"与 trade_cal 交叉验证 {len(w_checkable)} 根"
               + (f"；{len(w_outside)} 根早于日历起点 {self.calendar_start}"
                  "（日历上游固定只覆盖近一年），不在覆盖范围内故不判定"
                  if w_outside else "")))

        bad = []
        for _, row in df.iterrows():
            o, h, l, c = (num(row["open"]), num(row["high"]),
                          num(row["low"]), num(row["close"]))
            if None in (o, h, l, c):
                continue
            if h < max(o, c) or l > min(o, c) or l <= 0:
                bad.append(text(row["trade_date"]))
        p.add("聚合后 OHLC 自洽", not bad,
              f"异常 {len(bad)} 根: {bad[:3]}" if bad else f"{p.rows} 根全部自洽")

        daily = self.frames.get("daily", pd.DataFrame())
        if not daily.empty:
            same_day = text(df.iloc[0]["trade_date"]) == text(daily.iloc[0]["trade_date"])
            gap = rel_gap(num(df.iloc[0]["close"]), num(daily.iloc[0]["close"]))
            p.add("最新周线收盘 = 最新日线收盘",
                  None if gap is None else (same_day and gap < 1e-9),
                  f"周 {df.iloc[0]['trade_date']} {num(df.iloc[0]['close'])} vs "
                  f"日 {daily.iloc[0]['trade_date']} {num(daily.iloc[0]['close'])}")
        p.add("最旧一根 pct_chg 为空", num(df.iloc[-1]["pct_chg"]) is None,
              "第一根没有前一周，不应补 0")
        self.emit(p)

    # -- 5. income ---------------------------------------------------------

    def check_income(self) -> None:
        """利润表。同时为后面的分红派息率检查提供 ``basic_eps``。

        ``limit=3`` 会对 annual 和 quarterly 各发一次请求再按期末时间合并（年报优先），
        所以行数上限是 6 而不是 3。

        ``fin_exp`` 必须整列为 NA 是一条**刻意的**契约：``interest_expenses``
        被映射到 ``interest_exp``，没有映射到 ``fin_exp``——财务费用会把利息收入和
        汇兑损益轧掉，拿利息支出当财务费用会高估现金多的公司。这里断言它为空，
        是为了防止将来有人"顺手补上"这个看起来很像的字段。
        """
        p, df = self.probe("income", "利润表（最近 3 期，年报+季报合并）",
                           ts_code=self.code, limit=3)
        p.add("返回非空", p.rows > 0, f"{p.rows} 期（annual+quarterly 合并去重）")
        if not p.rows:
            self.emit(p)
            return

        p.add("end_date 倒序且无重复", is_desc(df["end_date"]),
              " / ".join(text(v) for v in df["end_date"].tolist()))
        p.add("end_date 为 YYYYMMDD", all_dates_ok(df["end_date"]))
        types = {text(v) for v in df["report_type"].tolist()}
        p.add("report_type 恒为 1（合并报表）", types == {"1"},
              f"实际 {sorted(types)}；fuyao 只发布合并报表，母公司单体见 §3P 降级")

        newest = df.iloc[0]
        revenue = num(newest["revenue"])
        p.add("最新期营业收入 > 0", revenue is not None and revenue > 0,
              f"{revenue:,.0f} 元" if revenue is not None else "缺失")
        annual = df[df["end_date"].astype(str).str.endswith("1231")]
        eps = None if annual.empty else num(annual.iloc[0]["basic_eps"])
        p.add("最新年报 basic_eps 有值",
              None if annual.empty else eps is not None,
              f"{annual.iloc[0]['end_date']} basic_eps={eps}（股数派生与派息率都依赖它）"
              if not annual.empty else "窗口内无年报")

        tp, tax, ni = (num(newest["total_profit"]), num(newest["income_tax"]),
                       num(newest["n_income"]))
        gap = rel_gap(None if None in (tp, tax) else tp - tax, ni)
        p.add("利润总额 − 所得税 ≈ 净利润", None if gap is None else gap < 0.005,
              f"偏差 {pct(gap)}（{tp} − {tax} vs {ni}）" if gap is not None
              else "字段缺失，无法核对")
        for column, why in (("fin_exp", "利息支出不得别名为财务费用"),
                            ("diluted_eps", "接口无稀释每股收益")):
            p.add(f"{column} 整列为 NA", not all_na(df, (column,)), why)
        self.emit(p)

    # -- 6. balancesheet ---------------------------------------------------

    def check_balancesheet(self) -> None:
        """资产负债表 —— 全 API 最薄的一个端点，34 项里只有 7 项。

        ``holder_equity_total`` **含**少数股东权益，所以它精确填
        ``total_hldr_eqy_inc_min_int``、近似填 ``total_hldr_eqy_exc_min_int``
        （``adapters._approx_parent_equity`` 记录了这次替代，并 warn 一次）。这里断言
        两列**相等**：它们相等才说明近似仍是那个被记录过的近似，如果哪天不等了，
        说明有人偷偷拆了少数股东权益，而 fuyao 并没有提供 ``minority_int``。

        会计恒等式是这一节的主角：两条独立路径（负债+权益、流动+非流动）都必须
        回到 ``total_assets``。任何一处单位错位（元/万元）都过不了这两条。
        """
        p, df = self.probe("balancesheet", "资产负债表（最近 3 期）",
                           ts_code=self.code, limit=3)
        p.add("返回非空", p.rows > 0, f"{p.rows} 期")
        if not p.rows:
            self.emit(p)
            return

        p.add("end_date 倒序且无重复", is_desc(df["end_date"]),
              " / ".join(text(v) for v in df["end_date"].tolist()))
        row = df.iloc[0]
        assets = num(row["total_assets"])
        liab, equity = num(row["total_liab"]), num(row["total_hldr_eqy_inc_min_int"])
        gap = rel_gap(assets, None if None in (liab, equity) else liab + equity)
        p.add("资产 = 负债 + 所有者权益", None if gap is None else gap < 0.005,
              f"偏差 {pct(gap)}（{assets} vs {liab} + {equity}）" if gap is not None
              else "字段缺失")
        cur, nca = num(row["total_cur_assets"]), num(row["total_nca"])
        gap2 = rel_gap(assets, None if None in (cur, nca) else cur + nca)
        p.add("流动资产 + 非流动资产 = 总资产",
              None if gap2 is None else gap2 < 0.005,
              f"偏差 {pct(gap2)}" if gap2 is not None else "字段缺失")
        p.add("总资产量级为元（非万元）",
              None if assets is None else assets > 1e8,
              f"{assets / 1e8:.2f} 亿元；上市公司总资产低于 1 亿说明单位缩了 1e4"
              if assets is not None else "缺失", soft=True)
        inc, exc = equity, num(row["total_hldr_eqy_exc_min_int"])
        p.add("归母权益 = 含少数股东权益（已记录的替代）",
              None if None in (inc, exc) else inc == exc,
              "接口无 minority_int，无法拆分；两列相等即替代未被静默改写")
        unexpected = all_na(df, mapping.BALANCE_MISSING)
        p.add(f"{len(mapping.BALANCE_MISSING)} 个无源字段全部为 NA", not unexpected,
              f"意外有值: {unexpected}" if unexpected else
              "含 goodwill/inventories/st_borr/lt_borr —— EV 与净负债因此不可得")
        self.emit(p)

    # -- 7. cashflow -------------------------------------------------------

    def check_cashflow(self) -> None:
        """现金流量表。两个下游硬依赖在这里被点名。

        ``c_pay_dist_dpcp_int_exp``（分配股利/利润或偿付利息支付的现金）是
        §17.10 法2 的分子——它是**唯一**独立于每股口径的支付率估计，缺了它，
        三重校验就只剩一条算式。``c_pay_acq_const_fiolta``（购建固定资产等支付的现金）
        是 §17.12 G 系数网格的 Capex 输入。两者都不在缺失清单里，所以它们为空
        意味着接口变了，而不是"本来就没有"。

        三大现金流加总对现金净增加额的偏差按 **WARN** 处理：缺的那一项是
        汇率变动对现金的影响，fuyao 没有这个字段，所以差额本身就是它的估计值——
        报出残差比断言相等更有信息量。
        """
        p, df = self.probe("cashflow", "现金流量表（最近 3 期）",
                           ts_code=self.code, limit=3)
        p.add("返回非空", p.rows > 0, f"{p.rows} 期")
        if not p.rows:
            self.emit(p)
            return

        p.add("end_date 倒序且无重复", is_desc(df["end_date"]),
              " / ".join(text(v) for v in df["end_date"].tolist()))
        row = df.iloc[0]
        legs = [num(row[c]) for c in ("n_cashflow_act", "n_cashflow_inv_act",
                                      "n_cash_flows_fnc_act")]
        net = num(row["n_incr_cash_cash_equ"])
        total = None if any(v is None for v in legs) else sum(legs)
        gap = rel_gap(total, net)
        residual = None if None in (total, net) else net - total
        p.add("经营+投资+筹资 ≈ 现金净增加额",
              None if gap is None else gap < 0.05,
              f"残差 {residual:,.0f} 元（偏差 {pct(gap)}）＝汇率变动影响的估计值，"
              "fuyao 无此字段" if gap is not None else "字段缺失", soft=True)
        for column, why in (
            ("c_pay_dist_dpcp_int_exp", "§17.10 法2 的分子，唯一独立于每股口径的支付率"),
            ("c_pay_acq_const_fiolta", "§17.12 G 网格的 Capex 输入"),
        ):
            value = num(row[column])
            p.add(f"{column} 有值且 > 0", value is not None and value > 0,
                  f"{value:,.0f} 元 —— {why}" if value is not None else f"缺失 —— {why}")
        unexpected = all_na(df, mapping.CASHFLOW_MISSING)
        p.add(f"{len(mapping.CASHFLOW_MISSING)} 个无源字段全部为 NA", not unexpected,
              f"意外有值: {unexpected}" if unexpected else
              "三项折旧摊销加回缺失 → EBITDA / FCFF 无法重建")
        self.emit(p)

    # -- 8. fina_indicator -------------------------------------------------

    #: (column, low, high, why). Bounds are wide on purpose — the target is a
    #: silent ×100 or ÷100, not an unusual company. A ratio-vs-percent mistake
    #: moves these by two orders of magnitude and nothing else does.
    _PERCENT_BOUNDS = (
        ("debt_to_assets", 1.0, 100.0, "资产负债率，比率化会变成 0.6x"),
        ("grossprofit_margin", -100.0, 100.0, "毛利率"),
        ("roe_waa", -100.0, 200.0, "加权ROE"),
        ("netprofit_margin", -500.0, 100.0, "净利率"),
    )

    def check_fina_indicator(self) -> None:
        """财务指标 —— 唯一能发现 ``INDEX_ID_MAP`` 缺了什么的检查。

        ``INDEX_ID_MAP`` 是从 ``examples/inspirations/02-financial-health/example.html``
        里扒出来的，不是接口发布的字典，所以它**按构造就是不完整的**。适配器对未知
        ``index_id`` 只 warn 一次并跳过，于是那些 warning 就是本脚本最有价值的产出：
        它们把"文档没写的指标"变成一份可以照着补的清单。所以这一项即使全 PASS，
        也要把 ``unknown_index_id:*`` 原样打出来。

        报告期取 §5 已经拿到的最新年报年份，而不是 ``now.year``——后者会让
        ``_report_periods`` 一次生成 11 个期间、发 11 次请求。
        """
        income = self.frames.get("income", pd.DataFrame())
        annual = (income[income["end_date"].astype(str).str.endswith("1231")]
                  if not income.empty else pd.DataFrame())
        year = (str(annual.iloc[0]["end_date"])[:4] if not annual.empty
                else str(datetime.now().year - 1))
        before = set(derive._WARNED)
        p, df = self.probe("fina_indicator", f"财务指标（{year} 年报，1 个期间）",
                           ts_code=self.code, start_date=f"{year}0101",
                           end_date=f"{year}1231")
        p.add("恰好 1 期", p.rows == 1,
              f"{p.rows} 期；窗口被收窄到单期以避免 11 次请求")
        unknown = sorted(k for k in derive._WARNED - before
                         if k.startswith("unknown_index_id:"))
        p.add("无未收录的 index_id", not unknown,
              f"{len(unknown)} 个未收录（已忽略，需补 INDEX_ID_MAP）: "
              + ", ".join(k.split(":", 1)[1] for k in unknown[:8])
              if unknown else "本期返回的所有 index_id 都在映射表里", soft=True)
        if not p.rows:
            self.emit(p)
            return
        self._check_indicator_values(p, df, year)
        self.emit(p)

    def _check_indicator_values(self, p: Probe, df: pd.DataFrame,
                                year: str) -> None:
        """Magnitudes, the derived 扣非净利润, and the two solvency ratios."""
        row = df.iloc[0]
        p.add("end_date 与请求期间一致", text(row["end_date"]) == f"{year}1231",
              text(row["end_date"]))
        for column, low, high, why in self._PERCENT_BOUNDS:
            value = num(row[column])
            p.add(f"{column} 量级为百分数",
                  None if value is None else low <= value <= high,
                  f"{value} —— {why}；[{low}, {high}] 之外通常意味着比率/百分数搞反了"
                  if value is not None else f"缺失（{why}）")
        covered = [c for c in mapping.PERCENT_COLUMNS if num(row.get(c)) is not None]
        p.add("PERCENT_COLUMNS 覆盖度",
              len(covered) >= len(mapping.PERCENT_COLUMNS) - 2,
              f"{len(covered)}/{len(mapping.PERCENT_COLUMNS)} 有值: "
              f"{sorted(set(mapping.PERCENT_COLUMNS) - set(covered))} 为空", soft=True)

        dedt = num(row["profit_dedt"])
        income = self.frames.get("income", pd.DataFrame())
        parent = None
        if not income.empty:
            same = income[income["end_date"].astype(str) == f"{year}1231"]
            parent = None if same.empty else num(same.iloc[0]["n_income_attr_p"])
        p.add("profit_dedt 由 ROE 路径重建成功", dedt is not None,
              f"{dedt:,.0f} 元 ＝ 归母净利润 × 扣非ROE ÷ 加权ROE" if dedt is not None
              else "重建失败（roe_dt / roe_waa / 归母净利润 有缺失，或 |roe_waa| < 0.5）")
        p.add("扣非归母 ≤ 归母净利润",
              None if None in (dedt, parent) else dedt <= parent * 1.05,
              f"{dedt:,.0f} vs {parent:,.0f}" if None not in (dedt, parent)
              else "无法比较", soft=True)

        current, quick = num(row["current_ratio"]), num(row["quick_ratio"])
        p.add("速动比率 ≤ 流动比率",
              None if None in (current, quick) else quick <= current * 1.001,
              f"quick={quick} current={current}")
        p.add("流动比率量级为倍数（非百分数）",
              None if current is None else 0.1 <= current <= 50,
              f"{current}；>50 说明这一列被当成百分数了" if current is not None
              else "缺失")
        unexpected = all_na(df, mapping.INDICATOR_MISSING)
        p.add(f"{len(mapping.INDICATOR_MISSING)} 个无源指标全部为 NA", not unexpected,
              f"意外有值: {unexpected}" if unexpected else
              "ebitda/fcff/netdebt/interestdebt/bps/ocfps —— bps 与 ocfps 由 "
              "daily_basic 派生，不从这里来")

    # -- 9. daily_basic ----------------------------------------------------

    def check_daily_basic(self) -> None:
        """估值与市值 —— 迁移里最宽的缺口，也是唯一有真三角验证的一节（≈10 次请求）。

        **刻意不测 ``total_mv ≈ close × total_share``。** ``total_mv`` 就是这么算出来
        的，等式恒成立，测它等于什么都没测。

        真正有效的两条：

        1. **股数三角验证**：``total_share`` 走 ``归母净利润 ÷ 基本每股收益``，
           另一条路走 ``pb_mrq × 股东权益 ÷ 最新价``。两条不共享任何输入——一条来自
           利润表，一条来自资产负债表加估值快照——所以吻合是真证据。20% 是
           ``derive.cross_check_total_share`` 的容差，超了它会 warn 但仍返回 EPS 路径。
        2. **单位锚 ``circ_mv ≤ total_mv``**：``circ_mv`` 来自集合竞价快照的
           ``float_market_cap``，是**整个 fuyao API 里唯一独立来源的市值**；
           ``total_mv`` 则是从利润表一路派生下来的。整条派生链上任何一处
           元/万元 混淆都会让两者差 1e4 倍，这条不等式立刻破。集合竞价在非交易时段
           可能为空，那时判 SKIP 而不是 FAIL。
        """
        p, df = self.probe("daily_basic", "估值+市值（单只，全量派生，≈10 次请求）",
                           ts_code=self.code)
        p.add("恰好 1 行", p.rows == 1, f"{p.rows} 行")
        if not p.rows:
            self.emit(p)
            return

        row = df.iloc[0]
        close = num(row["close"])
        p.add("最新价 > 0", close is not None and close > 0, text(close))
        latest = max(self.trading_days) if self.trading_days else None
        stale = None if latest is None else text(row["trade_date"]) == latest
        p.add("trade_date 为最新交易日", stale,
              f"快照 {row['trade_date']} vs 日历最新 {latest}"
              + ("" if stale else "；快照是 latest 而非 as-of，落后说明日历或快照有一方滞后")
              if latest else "交易日历为空，跳过", soft=True)
        for column in ("pe_ttm", "ps_ttm"):
            value = num(row[column])
            p.add(f"{column} 为正数或 NaN（不得为负）",
                  value is None or value > 0,
                  f"{value}；亏损股必须是 NaN，负 PE 会同时通过'低于阈值'并排到最前")
        self._check_share_triangulation(p, row)
        self._check_cap_units(p, row)
        self.emit(p)

    def _check_share_triangulation(self, p: Probe, row: pd.Series) -> None:
        """EPS 路径 vs PB 路径，两条不共享输入的股数估计。"""
        shares_wan = num(row["total_share"])
        p.add("total_share 量级为万股",
              None if shares_wan is None else 1e3 <= shares_wan <= 1e8,
              f"{shares_wan:,.0f} 万股 ＝ {shares_wan / 1e4:.2f} 亿股"
              if shares_wan is not None else "缺失（basic_eps 或归母净利润取不到）")

        balance = self.frames.get("balancesheet", pd.DataFrame())
        equity = (None if balance.empty else
                  num(balance.iloc[0]["total_hldr_eqy_inc_min_int"]))
        pb, close = num(row["pb"]), num(row["close"])
        alt = (None if None in (pb, equity, close) or not close else
               pb * equity / close)
        shares = None if shares_wan is None else shares_wan * 10000
        gap = rel_gap(shares, alt)
        p.add("股数三角验证（EPS 路径 vs pb×权益÷价格）",
              None if gap is None else gap <= 0.20,
              f"EPS 路径 {shares / 1e8:.2f} 亿股 vs PB 路径 {alt / 1e8:.2f} 亿股，"
              f"偏差 {pct(gap)}（容差 20%；超了只 warn，仍采用 EPS 路径）"
              if gap is not None else "pb / 权益 / 价格 有缺失，无法三角验证")
        bps = num(row["bps"])
        expect_bps = None if None in (equity, shares) or not shares else equity / shares
        bgap = rel_gap(bps, expect_bps)
        p.add("bps = 权益 ÷ 股数", None if bgap is None else bgap < 1e-6,
              f"{bps} 元/股" if bps is not None else "缺失")

    def _check_cap_units(self, p: Probe, row: pd.Series) -> None:
        """The unit anchor, then the columns that must stay empty."""
        total_mv, circ_mv = num(row["total_mv"]), num(row["circ_mv"])
        p.add("total_mv 量级为万元",
              None if total_mv is None else 1e4 <= total_mv <= 1e10,
              f"{total_mv:,.0f} 万元 ＝ {total_mv / 1e4:.1f} 亿元"
              if total_mv is not None else "缺失")
        if circ_mv is None:
            p.add("单位锚 circ_mv ≤ total_mv", None,
                  "集合竞价快照为空（非交易时段常见），流通市值缺失 → 本条无法判定")
        else:
            ratio = None if not total_mv else circ_mv / total_mv
            p.add("单位锚 circ_mv ≤ total_mv",
                  None if ratio is None else 0.05 <= ratio <= 1.02,
                  f"流通/总市值 = {ratio:.3f}（{circ_mv:,.0f} / {total_mv:,.0f} 万元）；"
                  "circ_mv 独立来自集合竞价，total_mv 由利润表派生，"
                  "整条链任一处 元/万元 混淆会让比值差 1e4"
                  if ratio is not None else f"total_mv 缺失，circ_mv={circ_mv}")
        empty = ("turnover_rate", "turnover_rate_f", "volume_ratio", "dv_ratio",
                 "dv_ttm", "free_share", "float_share", "pe", "ps")
        unexpected = [c for c in empty if num(row.get(c)) is not None]
        p.add("无源列保持 NA", not unexpected,
              f"意外有值: {unexpected}" if unexpected else
              "换手率需自由流通股本、股息率需 TTM 分红序列，两者都无源")
        p.add("已刻意跳过 total_mv ≈ close × total_share", True,
              "该等式是 total_mv 的定义式，恒成立，测它等于没测")

    # -- 10. dividend ------------------------------------------------------

    def check_dividend(self) -> None:
        """分红历史 —— 沙箱最测不到、真机最该测的一节。

        fuyao 没有分红端点，这一节是从 ``corporate-actions/adjustment-factors``
        的除权事件流重建的：有除权日和每股派息，**没有报告期**，而 Tushare 的
        ``dividend`` 是按 ``end_date`` 索引的。报告期由 ``derive.dividend_period``
        用日历启发式补（1-8月→上年年报，9-12月→当年中报），每一行都打上
        ``_derived_end_date = True``。

        **一行 = 一次除权事件**，所以 ``end_date`` 允许重复，检查只能要求
        非递增而不能要求严格倒序。中期＋末期派息的公司一年出现两行，任何
        "后一行覆盖前一行"的消费写法都会把 0.35 元报成 0.20 元——所以这里显式
        报出同一报告期的事件数，让这个坑肉眼可见。
        """
        p, df = self.probe("dividend", "分红历史（除权事件流重建）",
                           ts_code=self.code)
        p.add("返回非空", p.rows > 0, f"{p.rows} 次除权事件")
        if not p.rows:
            self.emit(p)
            return

        dates = [text(v) for v in df["end_date"].tolist()]
        p.add("end_date 非递增（允许同期多次派息）",
              dates == sorted(dates, reverse=True),
              " / ".join(dates[:6]) + (" ..." if len(dates) > 6 else ""))
        p.add("end_date 与 ex_date 均为 YYYYMMDD",
              all_dates_ok(df["end_date"]) and all_dates_ok(df["ex_date"]))
        # ``flag`` not ``bool``: a missing marker must show up as a distinct
        # third state, and ``bool(pd.NA)`` raises outright.
        derived = {flag(v) for v in df["_derived_end_date"].tolist()}
        p.add("每行都标记 _derived_end_date", derived == {True},
              "报告期是启发式推断的，§6 据此加脚注；标记丢了就等于把猜测当事实"
              + ("" if derived == {True} else f"；实际取值 {sorted(map(repr, derived))}"))
        procs = {text(v) for v in df["div_proc"].tolist()}
        p.add("div_proc 恒为「实施」", procs == {"实施"},
              f"实际 {sorted(procs)}；事件流只含已除权的分红，预案不可见（§6 无前瞻视图）")
        cash = [num(v) for v in df["cash_div_tax"].tolist()]
        positive = [v for v in cash if v is not None and v > 0]
        p.add("至少一行税前每股派息 > 0", bool(positive),
              f"{len(positive)}/{p.rows} 行有派息，最新 {positive[0] if positive else '—'} 元/股")
        unexpected = all_na(df, ("record_date", "base_share", "cash_div", "ann_date",
                                "pay_date", "stk_bo_rate", "stk_co_rate"))
        p.add("7 个无源列保持 NA", not unexpected,
              f"意外有值: {unexpected}" if unexpected else
              "无 base_share → 派息率改走 DPS/EPS；无 record_date → §6 登记日恒为「—」")
        self._check_payout_plausibility(p, df)
        self.emit(p)

    def _check_payout_plausibility(self, p: Probe, df: pd.DataFrame) -> None:
        """Σ DPS(期) ÷ basic_eps × 100 must be a believable payout ratio.

        This is the single most valuable live assertion in the script. §17.1 and
        §17.10 法1/法3 all read this quotient, and the sandbox cannot check any of
        it: the report period is a heuristic, the DPS comes from an event feed, and
        the EPS comes from a different endpoint. If the join is wrong — wrong year,
        events overwritten instead of summed, EPS in 分 instead of 元 — the number
        leaves (0, 200%] and every valuation section downstream is quietly wrong.
        """
        income = self.frames.get("income", pd.DataFrame())
        annual = (income[income["end_date"].astype(str).str.endswith("1231")]
                  if not income.empty else pd.DataFrame())
        if annual.empty:
            p.add("派息率落在可信区间", None, "利润表无年报，无法join basic_eps")
            return
        period = str(annual.iloc[0]["end_date"])
        eps = num(annual.iloc[0]["basic_eps"])
        events = df[df["end_date"].astype(str) == period]
        dps = sum(v for v in (num(x) for x in events["cash_div_tax"].tolist())
                  if v is not None)
        p.add(f"{period} 归属到该期的事件数",
              True if len(events) else None,
              f"{len(events)} 次派息，Σ每股 {dps:.4f} 元"
              + ("（多次派息必须累加，覆盖会漏掉后一次）" if len(events) > 1 else "")
              if len(events) else "该期无事件（可能是启发式把它归到了相邻期）")
        ratio = derive.payout_ratio(dps, eps)
        p.add("派息率落在可信区间 (0, 200]",
              None if ratio is None else 0 < ratio <= 200,
              f"{ratio:.2f}% ＝ {dps:.4f} ÷ {eps} × 100"
              if ratio is not None else
              f"None（DPS={dps}，EPS={eps}；EPS ≤ 0.01 时按缺失处理，不是 0）")

    # -- 11. degradation paths (zero requests) ------------------------------

    def check_degradation(self) -> None:
        """六个不支持的 api、母公司报表、未知 api —— 都必须**零请求**返回空表。

        零请求这件事本身就是断言：这三条路径如果发了 HTTP，说明降级判断被放到了
        请求之后，全市场扫描时会变成几千次注定失败的请求。
        """
        print("\n[降级路径] 不支持的 api / 母公司报表 / 未知 api（应全部 0 请求）")
        p = Probe(api="_degradation", label="降级路径")
        self.probes.append(p)
        for api in sorted(UNSUPPORTED_APIS):
            before = self.provider.request_count
            df = self.provider.safe_call(api, ts_code=self.code)
            expected = list(mapping.EXPECTED_COLUMNS.get(api, ()))
            ok = (df.empty and self.provider.request_count == before
                  and list(df.columns) == expected)
            p.add(f"{api} 空表·0 请求·列名正确", ok,
                  f"{len(df)} 行 / {self.provider.request_count - before} 请求 / "
                  f"{len(df.columns)} 列")

        before = self.provider.request_count
        parent = self.provider.safe_call("income", ts_code=self.code, report_type="6")
        p.add("report_type=6（母公司单体）空表·0 请求",
              parent.empty and self.provider.request_count == before,
              f"{len(parent)} 行 / {self.provider.request_count - before} 请求；"
              "§3P/§4P 标记为数据源不支持")
        before = self.provider.request_count
        unknown = self.provider.safe_call("no_such_api", ts_code=self.code)
        p.add("未知 api 空表·0 请求",
              unknown.empty and self.provider.request_count == before,
              f"{len(unknown)} 行 / {self.provider.request_count - before} 请求")

        expected_keys = ({f"unsupported:{a}" for a in UNSUPPORTED_APIS}
                         | {"parent_company", "unknown_api:no_such_api"})
        missing = sorted(expected_keys - derive._WARNED)
        p.add("每条降级都留下了告警键", not missing,
              f"缺少 {missing}" if missing else
              f"{len(expected_keys)} 个键齐全 —— 空表是歧义的，"
              "告警键是进程内唯一能区分'没数据'和'降级了'的东西")
        self.emit(p)

    # -- 12. risk-free rate -------------------------------------------------

    def check_risk_free(self) -> None:
        """无风险利率 —— 唯一一个"配置项冒充数据源"的地方，必须显式报出来。

        ``yc_cb``（国债收益率曲线）在 fuyao 中没有对应接口，所以 Rf 变成了一个读
        环境变量的常数。它同时喂 §II 门槛、DDM/WACC 和筛选器因子2，没配的时候不会
        报错、只会静默地用 2.0%——那是**假设**而不是测量，所以这里判 WARN。

        配了值还不够：一个没来源没日期的 1.85 事后无法复核，而本项目对任何非接口
        数据都要求"三件套"（来源、日期、原值）。所以来源与数据日期缺失同样判 WARN。
        ``/turtle-analysis`` 的 Step A0 会把三个变量一起写进 ``.env``，走那条路径
        这两项都会绿。
        """
        print("\n[配置] 无风险利率（fuyao 无国债收益率曲线，Rf 为配置项）")
        p = Probe(api="_risk_free", label="无风险利率")
        self.probes.append(p)
        rate, configured = config.get_risk_free_rate()
        p.add("FUYAO_RISK_FREE_RATE 已配置", configured,
              f"Rf = {rate}%（来自环境变量）" if configured else
              f"未配置，回退到默认 {rate}% —— 这是假设不是测量，"
              "强烈建议按当期 10Y 中债到期收益率设置", soft=True)
        lo, hi = config.RISK_FREE_SANITY_BAND
        p.add("Rf 量级为百分数", lo <= rate <= hi,
              f"{rate}（如 1.85 表示 1.85%）；config 已拒绝 {lo}–{hi} 之外的配置值")
        source_note, as_of = config.get_risk_free_meta()
        if configured:
            p.add("Rf 来源与数据日期可复核", bool(source_note and as_of),
                  f"来源 {source_note} / 数据日期 {as_of}"
                  if source_note and as_of else
                  f"来源 {source_note or '未标注'} / 数据日期 {as_of or '未标注'}"
                  " —— 请补 FUYAO_RISK_FREE_SOURCE / FUYAO_RISK_FREE_ASOF，"
                  "否则报告里的 Rf 事后无法核对", soft=True)
        self.emit(p)

    # -- 13. industry reverse map (opt-in, ~90 requests) --------------------

    def check_industry(self) -> None:
        """行业反查（``--industry`` 才跑）—— 约 90 次请求，磁盘缓存 30 天。

        fuyao 的代码表单不返回行业，整个 API 里唯一的行业信号是同花顺行业指数的
        成分股，而它是反着暴露的（指数 → 成分）。所以这张表要把每个行业指数走一遍
        再倒排。因为贵，它默认不跑；跑一次之后 30 天内命中磁盘缓存，届时请求数为 0，
        这里两种情况都照实报。
        """
        print("\n[行业] 同花顺行业指数反查（约 90 次请求，或命中 30 天磁盘缓存）")
        p = Probe(api="_industry", label="行业反查")
        self.probes.append(p)
        before = self.provider.request_count
        started = time.monotonic()
        mapping_out = self.provider.industry_map()
        p.requests = self.provider.request_count - before
        p.seconds = round(time.monotonic() - started, 2)
        p.rows = len(mapping_out)
        print(f"  覆盖 {p.rows} 只 · 请求 {p.requests} 次 · {p.seconds}s"
              + ("（0 请求 = 命中磁盘缓存）" if p.requests == 0 else ""))
        p.add("反查表非空", p.rows > 0, f"{p.rows} 只股票有行业标签")
        p.add("覆盖度合理", 3000 <= p.rows <= 6000,
              f"{p.rows} 只；A 股约 5000 只，明显偏低说明部分行业指数取失败了",
              soft=True)
        industry = mapping_out.get(self.code)
        p.add(f"{self.code} 能查到行业", has_text(industry), text(industry))
        cache = os.path.join(self.provider.cache_dir, "industry_map.json")
        p.add("已落盘 30 天缓存", os.path.exists(cache), cache)
        partial = sorted(k for k in derive._WARNED
                         if k in ("industry_catalog", "industry_partial"))
        p.add("无行业目录降级", not partial, f"告警键 {partial}" if partial
              else "行业目录与成分股都完整取到", soft=True)
        self.emit(p)

    # -- orchestration ------------------------------------------------------

    def run_all(self) -> None:
        """Every probe, in dependency order. See the class docstring for why."""
        self.check_trade_cal()
        self.check_stock_basic()
        self.check_daily()
        self.check_weekly()
        self.check_income()
        self.check_balancesheet()
        self.check_cashflow()
        self.check_fina_indicator()
        self.check_daily_basic()
        self.check_dividend()
        self.check_degradation()
        self.check_risk_free()
        if self.with_industry:
            self.check_industry()

    @property
    def totals(self) -> Dict[str, int]:
        counts = {PASS: 0, FAIL: 0, WARN: 0, SKIP: 0}
        for probe in self.probes:
            for check in probe.checks:
                counts[check.status] += 1
        return counts

    def write_summary(self) -> str:
        """Write ``summary.json`` + ``report.md``, return the report path."""
        os.makedirs(self.out_dir, exist_ok=True)
        payload = {
            "code": self.code,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "base_url": getattr(self.provider.client, "base_url", "?"),
            "total_requests": self.provider.request_count,
            "totals": self.totals,
            "probes": [
                {
                    "api": probe.api, "label": probe.label,
                    "kwargs": _jsonable(probe.kwargs),
                    "rows": probe.rows, "cols": probe.cols,
                    "requests": probe.requests, "seconds": probe.seconds,
                    "warnings": probe.warnings,
                    "checks": [{"name": c.name, "status": c.status,
                                "detail": c.detail} for c in probe.checks],
                }
                for probe in self.probes
            ],
        }
        with open(os.path.join(self.out_dir, "summary.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
        return self._write_report(payload)

    def _write_report(self, payload: Dict[str, Any]) -> str:
        """Markdown mirror of the terminal output, plus the 已证/未证 note."""
        path = os.path.join(self.out_dir, "report.md")
        totals = payload["totals"]
        lines = [
            f"# fuyao 联调自检 — {self.code}",
            "",
            f"- 时间: {payload['generated_at']}",
            f"- 端点: {payload['base_url']}",
            f"- 总请求数: {payload['total_requests']}",
            f"- 结果: ✅ {totals[PASS]} · ❌ {totals[FAIL]} · "
            f"⚠️ {totals[WARN]} · ·· {totals[SKIP]}",
            "",
            "## 逐端点",
            "",
            "| 端点 | 行 | 列 | 请求 | 秒 | ✅ | ❌ | ⚠️ |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for probe in payload["probes"]:
            checks = probe["checks"]
            lines.append(
                f"| {probe['api']} | {probe['rows']} | {probe['cols']} | "
                f"{probe['requests']} | {probe['seconds']} | "
                f"{sum(1 for c in checks if c['status'] == PASS)} | "
                f"{sum(1 for c in checks if c['status'] == FAIL)} | "
                f"{sum(1 for c in checks if c['status'] == WARN)} |"
            )
        for probe in payload["probes"]:
            lines += ["", f"### {probe['api']} — {probe['label']}", ""]
            if probe["warnings"]:
                lines.append("降级/告警键: " + ", ".join(f"`{w}`"
                                                    for w in probe["warnings"]))
                lines.append("")
            for check in probe["checks"]:
                detail = f" — {check['detail']}" if check["detail"] else ""
                lines.append(f"- {_MARK[check['status']].strip()} "
                             f"{check['name']}{detail}")
        lines += ["", "## 已证 / 未证", "", _CLOSING_NOTE.strip(), ""]
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
        return path


# ---------------------------------------------------------------------------
# What a green run does and does not prove
# ---------------------------------------------------------------------------

_CLOSING_NOTE = """
**已证**（全绿意味着）：

1. 每个端点的**真实响应形状**与适配层的假设一致——列名、单位、日期格式、行序。
   这是 mock 测试永远证不到的那一半：文档可能写错，接口可能改版。
2. 会计恒等式在真实数据上成立（资产=负债+权益、流动+非流动=总资产、
   利润总额−所得税=净利润），说明单位没有在派生链上错位。
3. 股数三角验证吻合——``归母净利润÷EPS`` 与 ``pb×权益÷价格`` 两条不共享输入的路径
   互相印证，``total_share`` / ``total_mv`` / ``bps`` 可用。
4. ``circ_mv ≤ total_mv`` 成立，元/万元 没有混淆（这是整条派生链的单位锚：
   ``circ_mv`` 是全 API 唯一独立来源的市值）。
5. 六个不支持的 api、母公司报表、未知 api 三条降级路径都**零请求**返回正确形状的空表。

**未证**（全绿也不代表）：

1. **分红报告期归的是对的**。归属是日历启发式（1-8月→上年年报，9-12月→当年中报），
   特别分红和按季分红会被归错期。本脚本只能验证派息率落在可信区间，
   验证不了那个区间里的数归对了期。
2. **``INDEX_ID_MAP`` 是完整的**。只能证明"本期返回的 id 都认识"，
   证明不了接口没有别的 id——换一只股票、换一个报告期都可能冒出新的。
3. **可以外推到全市场**。单只股票走的是一条分支：ST股、次新股、亏损股
   （EPS≤0 → 股数派生失败 → 市值链整段为空）、刚做过大额增发的公司都会走到别的分支。
4. **时点性**。估值与行情快照只有最新值，历史回溯不可得，任何 as-of 语义都没被验证。
5. **端到端产物**。本脚本只验数据层。16 节报告能不能生成，要跑
   ``python scripts/tushare_collector.py --code <代码>`` 才知道。
6. **股票池无偏**。代码表单只返回在市代码，退市股不以 ``list_status=D`` 出现，
   历史回测的股票池仍然带存活偏差。
"""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="fuyao 数据源逐端点联调自检（需要真实 API Key 与外网）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "退出码: 0 全通过 / 1 有 ❌（--strict 下 ⚠️ 也算）/ 2 Key 未配置 或 代码非法\n"
            "--compare-key 的退出码: 0 两处是同一个 Key / 1 不是同一个 / 2 没有可比对的对象\n"
            "产物: <输出目录>/{端点}.raw.json、{端点}.frame.csv、summary.json、report.md"
        ),
    )
    parser.add_argument("--code", default=DEFAULT_CODE,
                        help=f"A 股代码，默认 {DEFAULT_CODE}")
    parser.add_argument("--output-dir", default=DEFAULT_OUT_DIR,
                        help=f"产物目录，默认 {DEFAULT_OUT_DIR}")
    parser.add_argument("--industry", action="store_true",
                        help="额外验证行业反查（首次 ~91 次请求，之后命中 30 天磁盘缓存）")
    parser.add_argument("--strict", action="store_true",
                        help="把 ⚠️ 也当失败（用于 CI；⚠️ 多半是数据缺字段而非 bug）")
    parser.add_argument("--api-key", default=None,
                        help="直接传 Key（不推荐：会进 shell 历史；优先用 "
                             "HITHINK_FINANCE_API_KEY 环境变量或 .env）")
    parser.add_argument("--verbose", action="store_true",
                        help="打印每次 GET 的路径与参数名（不打印 Key、不打印响应体）")
    parser.add_argument("--auth-probe", action="store_true",
                        help="只验 Key：跨 元信息/A股 两域各打一个最便宜的端点并逐个报 code，"
                             "元信息也被拒时追加 3 次凭据对照实验（你的 Key / 陌生 Key / "
                             "不带头），用来区分「Key 无效」「未开通该能力」「请求头没送到」。"
                             "不打印任何数据，Key 从环境变量读取，不进 shell 历史")
    parser.add_argument("--compare-key", action="store_true",
                        help="离线比对指纹：在提示符后粘贴「在别处能用」的那个 Key"
                             "（不回显、不进 shell 历史、不联网），只打印长度/形态/"
                             "sha256[:8] 并与当前生效值比对，用来判断本机发出去的是不是同一个值")
    return parser


#: 2xxx = 认证/授权族（``docs/api/README.md``）。全部不可重试。
AUTH_CODES = frozenset({2001, 2002, 2003, 2004})

#: Cheapest one-request-each probes, ordered from the least privileged domain to
#: the most. The first is the documented minimal request
#: (``docs/api/README.md`` 最小请求), so a 2003 on *that* indicts the key itself
#: rather than any A-share entitlement.
_AUTH_PROBES = (
    ("元信息", mapping.PATH_TICKER_SEARCH, {"q": "600519", "limit": 1}),
    ("A股·日历", mapping.PATH_CALENDAR, {}),
    ("A股·估值", mapping.PATH_VALUATIONS, {"thscodes": DEFAULT_CODE}),
)


#: A well-formed but deliberately meaningless credential. It is the *control* in
#: the calibration below: it shows what "the server got a key it does not know"
#: looks like, so the user's key can be compared against a known-bad one.
_CONTROL_KEY = "fuyaoprobe" + "0" * 33


def _raw_probe(url: str, params: Dict[str, Any], headers: Dict[str, str],
               timeout: float = 20.0):
    """One un-retried GET → ``(http_status, code, message, request_id)``.

    Deliberately bypasses ``FuyaoClient``: that layer retries 3× and rewrites an
    HTTP 401/403 into ``5002 transport failure`` *before* the envelope is read,
    and the HTTP status is precisely what this calibration needs to compare.
    """
    import requests  # local import: only the probe needs it at module scope

    try:
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}", None
    try:
        body = resp.json()
    except ValueError:
        return resp.status_code, None, "响应不是 JSON（可能被网关/代理拦截并替换了响应体）", None
    if not isinstance(body, dict):
        return resp.status_code, None, "响应不是 {code,message,request_id,data} 信封", None
    return (resp.status_code, body.get("code"),
            str(body.get("message") or ""), body.get("request_id"))


def _signature(result) -> tuple:
    """Comparable form of one probe answer: ``(http_status, code, message)``.

    The message has to be part of it. The live server answers a missing header with
    ``code=2003 Missing X-api-key`` — the *same* HTTP status and the *same* envelope
    code it uses for a rejected key — so comparing only ``(status, code)`` folds
    「没收到头」 and 「不认这个值」 into one bucket and the calibration loses the
    single distinction it exists to make. Normalised for case and whitespace so
    cosmetic formatting differences do not read as different answers.
    """
    status, code, message, _rid = result
    return status, code, " ".join(str(message or "").split()).casefold()


def _calibrate(client, api_key: Optional[str]):
    """Ask the server what「没带头」and「带了个不认识的 Key」look like.

    ``Financial-API-main/docs/mcp.md:70`` lists **four** causes for 2003 — Key
    缺失、无效、已撤销，或**客户端没有正确传递请求头** —— and the code alone
    separates none of them. But if the server answers differently for a missing
    header than for an unknown key, then whichever answer the user's key matches
    identifies its situation. Three requests, one endpoint, no data printed.

    Returns ``{"subject": tuple, "unknown": tuple, "none": tuple}``.
    """
    url = f"{client.base_url}{mapping.PATH_TICKER_SEARCH}"
    params = {"q": "600519", "limit": 1}
    real = getattr(client, "_api_key", None) or api_key or ""
    cases = (
        ("你的 Key", {"X-api-key": real, "Accept": "application/json"}, "subject"),
        ("陌生 Key", {"X-api-key": _CONTROL_KEY, "Accept": "application/json"}, "unknown"),
        ("不带头", {"Accept": "application/json"}, "none"),
    )
    out = {}
    print("\n对照实验（同一个端点，只换凭据；不打印 Key）:")
    gap = getattr(client, "min_interval_seconds", 0.2) or 0.0
    for i, (label, headers, slot) in enumerate(cases):
        # Keep the platform's own throttle: a 4001 in the middle of the control
        # experiment would make the three answers incomparable.
        if i:
            time.sleep(gap)
        result = _raw_probe(url, params, headers)
        out[slot] = result
        status, code, message, _rid = result
        print(f"  {label:<8} HTTP {status}  code={code}  {message}")
    return out


def auth_probe(api_key: Optional[str] = None, verbose: bool = False) -> int:
    """Verify the key alone: no data printed, no key on the command line.

    ``code=2003`` is documented as「无权限或 Key 无效」and ``docs/mcp.md`` adds
    「客户端没有正确传递请求头」—— several different problems with different fixes.
    Two cheap experiments separate them: probing one endpoint per **domain**
    (元信息 vs A 股) says whether it is an entitlement question, and probing one
    endpoint per **credential** (你的 Key / 陌生 Key / 不带头) says whether the
    server recognises the value at all.

    Deliberately does *not* take a key on the command line beyond the existing
    ``--api-key``: the point is to read the same environment the failing run
    read, and a pasted key would land in shell history.

    Returns the process exit code (0 healthy, 2 auth problem, 1 other failure).
    """
    print("Key 探针 · 只报 code，不打印任何数据")
    try:
        provider = FuyaoProvider(api_key=api_key, verbose=verbose)
    except FuyaoAuthError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        print(auth_failure_hint(api_key), file=sys.stderr)
        return 2

    # Print the fingerprint *before* the verdict: "我的 Key 是新添加的" and "发出去
    # 的是新 Key" are different claims, and the fingerprint is the only thing that
    # settles which one is true.
    print(describe_key_source(api_key))
    print(f"base_url {getattr(provider.client, 'base_url', '?')}")
    results = []
    for domain, path, params in _AUTH_PROBES:
        try:
            # missing_ok=False so a 3xxx surfaces as a code instead of {} — for a
            # probe, "no data" and "not allowed" must not look alike.
            provider.client.get(path, params, missing_ok=False)
            code, note = 0, "ok"
        except FuyaoApiError as exc:
            code = exc.code
            note = f"{exc.message}"
            if exc.request_id:
                note += f" (request_id {exc.request_id})"
        except Exception as exc:  # network/TLS/proxy — not an auth verdict
            code, note = None, f"{type(exc).__name__}: {exc}"
        results.append((domain, path, code, note))
        print(f"  {'✅' if code == 0 else '❌'} {domain:<10} code={code}  {path}")
        if code != 0:
            print(f"       {note}")

    codes = [c for _, _, c, _ in results]
    auth_codes = {c for c in codes if c in AUTH_CODES}
    meta_code = codes[0]
    ashare_codes = codes[1:]

    # Run the credential calibration *before* printing the verdict header, so the
    # evidence appears above the conclusion drawn from it.
    cal = _calibrate(provider.client, api_key) if meta_code in AUTH_CODES else None

    print("\n判读:")
    if all(c == 0 for c in codes):
        # Do not declare an earlier 2003 "not a configuration problem": the usual
        # reason this command is run at all is that something local was just changed,
        # and the fingerprint above is what says whether it was. Asserting 「服务端瞬时
        # 状态」 here once sent a real diagnosis in the wrong direction (2026-09-05: the
        # transmitted value had been the key wrapped in the placeholder's < >).
        print("  Key 与 A 股权限都正常，三个端点全部通过。")
        print("  若之前报过 2003：把上面的指纹 sha256:… 与那次失败时打印的比一下。"
              "变了 → 当时发出去的是另一个值，原因就是它，到此结束；"
              "没变 → 本地什么都没改却通了，那次才可能是服务端瞬时状态，留着 request_id。")
        return 0
    if None in codes and not auth_codes:
        print("  没拿到业务 code，全是网络层错误：先查代理/防火墙/TLS，"
              "这一轮不能对 Key 下结论。")
        return 1
    if meta_code in AUTH_CODES:
        # The documented minimal request was refused, so this is not about A-share
        # entitlement. Which of the remaining causes it is depends on how the
        # server's answer to our key compares with its answer to a key it has never
        # seen and to no key at all.
        subject, unknown, none = cal["subject"], cal["unknown"], cal["none"]
        if subject[0] is None:
            print("  对照实验连不上，无法定性；先查网络/代理，再重跑。")
            return 1
        if any(r[1] == 4001 for r in (subject, unknown, none)):
            print("  对照实验里有请求被限流（4001），三个回答不可比 —— 等几秒重跑，"
                  "或提高 FUYAO_MIN_INTERVAL 后再看。")
            return 1
        same = lambda a, b: _signature(a) == _signature(b)  # noqa: E731
        if not same(subject, none):
            # The server keeps a *distinct* answer for "no header at all", and our
            # request did not get it. That single fact retires the proxy theory:
            # a gateway that dropped X-api-key would have produced exactly that
            # answer. Note this holds however 陌生 Key behaves.
            print("  服务端对「完全不带 X-api-key」有专门的回答，而你的请求没有得到那个回答"
                  " → 请求头**确实送到了**，代理吞头这一项可以排除。")
            if same(subject, unknown):
                print("  你的 Key 与「随便编的陌生 Key」得到的回答一模一样 → 值本身"
                      "**服务端不认**。剩下两种可能：发出去的值不是你以为的那一个，"
                      "或那个 Key 确实无效/未激活/已吊销。")
                print("  若这个 Key「在别处能用」，先证明两处是同一个字符串——"
                      "python scripts\\fuyao_selfcheck.py --compare-key ，"
                      "在提示符后粘贴能用的那个 Key（终端不回显、不进 shell 历史、不联网），"
                      "它只打印长度/形态/指纹并与当前生效值比对：指纹不同 = 本机发的是别的值；"
                      "指纹相同 = 同一个值在这里被拒，那才是账号或来源侧的差异。")
            else:
                print("  你的 Key 得到的回答与「陌生 Key」也不同 → 服务端**认识**这个 Key，"
                      "只是不放行。这就不是「值写错了」，而是 Key 的状态或授权范围"
                      "（未激活/已过期/未开通数据权限），重新签发同范围的 Key 未必有用。")
        elif not same(none, unknown):
            print("  你的 Key 得到的回答和「完全不带 X-api-key」一模一样，而「陌生 Key」"
                  "得到的是另一种回答 → 服务端很可能**没收到**你的头。查代理/网关："
                  "HTTP_PROXY / HTTPS_PROXY / 抓包工具 / 公司出口是否改写请求头。")
            return 2
        else:
            print("  三种凭据（你的 / 陌生 / 不带头）得到的回答完全相同 → 这一轮分不出"
                  "「没收到头」和「不认这个值」。两件事一起做：用 --compare-key 核对指纹，"
                  "并检查 HTTP_PROXY / HTTPS_PROXY / 抓包工具等代理是否改写请求头。")
        print("  控制台：https://fuyao.aicubes.cn/admin ；不要重试（1xxx/2xxx 一律不重试），"
              "也不要改用模拟数据。")
        return 2
    if meta_code == 0 and any(c in AUTH_CODES for c in ashare_codes):
        print("  元信息通、A 股被拒 → Key 是**有效**的，但没开通 A 股接口能力。"
              "这是订阅/授权范围问题，重新签发同一范围的 Key 不会解决；"
              "去控制台确认 A 股数据权限。")
        return 2
    if auth_codes:
        print("  出现认证类错误，但形态不典型。把上面每行的 code 与 request_id "
              "一起提给数据方；不要重试（1xxx/2xxx 一律不重试）。")
        return 2
    print("  没有认证错误，但有非零 code——看上面的 message，属于参数或数据问题，"
          "不是 Key 问题。")
    return 1


#: Manglings that turn a good key into one the server refuses, each keyed by the label
#: to print. Applied to the *pasted* value and fingerprinted: when one of them matches
#: what this machine sends, the difference is named exactly instead of being left as
#: 「两者不是同一个字符串」, which leaves the user guessing which value is wrong.
_KEY_MANGLINGS = (
    ("外面套了一对尖括号 < > —— 安装说明里的占位符就是这种写法，替换时把括号留下了",
     "<{}>"),
    ('外面套了一对双引号 " " —— cmd 的 set 不去引号，引号会被一起发出去', '"{}"'),
    ("外面套了一对单引号 ' '", "'{}'"),
    ("外面套了一对反引号 ` ` —— 从 Markdown 代码块里连带复制的", "`{}`"),
    ("外面套了一对方括号 [ ]", "[{}]"),
    ("外面套了一对小括号 ( )", "({})"),
    ("外面套了一对全角括号 （ ）", "（{}）"),
)


def _explain_difference(pasted: str, target: str) -> Optional[str]:
    """Name the mangling that turns *pasted* into the value this machine sends.

    Seven hashes, and when one lands the verdict stops being "the two differ somehow"
    and becomes an instruction: the key is right, the wrapper around it is not. That is
    the case that actually happened (angle brackets kept from the ``<your-key>``
    placeholder), and it is invisible in the server's reply.

    Returns ``None`` when the difference is something else — a genuinely different key.
    """
    stripped = pasted.strip()
    for label, template in _KEY_MANGLINGS:
        if key_fingerprint(template.format(stripped)) == target:
            return label
    return None


def compare_key(api_key: Optional[str] = None) -> int:
    """Compare a key typed at the prompt against the one this project would send.

    After「同一个 Key 在别处能用」the decisive question is whether the two places are
    sending the *same string*, and nothing else can answer it: the server's reply is
    byte-identical for a mistyped key, a truncated key and a revoked one, so no
    amount of further probing separates them. Comparing fingerprints does.

    The value is read through :func:`getpass.getpass`, so it is not echoed to the
    terminal and — unlike ``--api-key`` — never lands in shell history. Only length,
    shape defects and ``sha256[:8]`` are printed, per
    ``Financial-API-main/AGENTS.md``: 「不得把 Key 写入代码、Prompt、日志、公开配置、
    产物或 Git」. No network request is made.

    Exit code: 0 the two are the same value, 1 they differ (that difference is the
    bug), 2 nothing to compare against.
    """
    print("Key 指纹比对 · 离线 · 只算哈希，不显示 Key、不联网")
    mine = resolved_key_fingerprint(api_key)
    if mine is None:
        print("本机没有可用的 Key（环境变量与 .env 都没有），没有可比对的对象。"
              f"先按 docs/FUYAO_MIGRATION.md §9.3 配好 {API_KEY_ENV}。",
              file=sys.stderr)
        return 2
    print(f"当前生效 Key 的指纹: sha256:{mine}")

    try:
        pasted = getpass.getpass("粘贴「在别处能用」的那个 Key（输入不回显，回车结束）: ")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。", file=sys.stderr)
        return 2
    if not pasted.strip():
        print("没有读到任何输入，无法比对。", file=sys.stderr)
        return 2

    other = key_fingerprint(pasted)
    print(f"粘贴的 Key: 长度 {len(pasted.strip())} 字符 · 指纹 sha256:{other}")
    problems = key_shape_problems(pasted)
    if problems:
        # Worth surfacing even though this value is only the reference: a paste that
        # picked up a quote or a full-width character would make the fingerprints
        # differ for a reason that has nothing to do with the stored key.
        print("粘贴的值本身有形态问题（可能是粘贴过程带进来的，不一定是原 Key 的问题）:")
        for problem in problems:
            print(f"  ✗ {problem}")

    print("\n判读:")
    if other == mine:
        print("  两者是**同一个字符串** → 本机发出去的就是在别处能用的那个值。"
              "所以问题不在「设错了」：要么这个来源/网络出口被区别对待，"
              "要么该 Key 的授权范围不含这里调的接口。带上 --auth-probe 里的 "
              "request_id 找数据方核对更快。")
        return 0
    reason = _explain_difference(pasted, mine)
    if reason:
        print(f"  两者**不是同一个字符串**，而且差异是已知的一种：本机发出去的值就是这个 Key，"
              f"只是{reason}。")
        print("  → Key 本身没问题，去掉包裹符即可；服务端对这种值的回答与「Key 无效」"
              "完全一样，所以只看报错查不出来。")
    else:
        print("  两者**不是同一个字符串** → 本机 Key 与在别处能用的那个不一致，"
              "这就是被拒的原因。")
    print("  修法：先删掉旧变量（PowerShell: [Environment]::SetEnvironmentVariable"
          f'("{API_KEY_ENV}", $null, "User")，三个变量名 '
          f"{API_KEY_ENV} > {' > '.join(API_KEY_ENV_ALIASES)} "
          "都要清，高优先级的旧值会一直生效），再设新值、**新开终端**，"
          f"重跑 --auth-probe 确认开头的指纹变成 sha256:{other}。")
    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.compare_key:
        return compare_key(args.api_key)

    if args.auth_probe:
        return auth_probe(args.api_key, verbose=args.verbose)

    try:
        code = config.validate_stock_code(args.code)
    except ValueError as exc:
        print(f"❌ 代码非法: {exc}", file=sys.stderr)
        return 2

    # ``FuyaoClient.__init__`` resolves the key eagerly, so construction — not the
    # first request — is where a missing key surfaces. Catching it here turns a
    # traceback into one actionable line.
    try:
        provider = FuyaoProvider(api_key=args.api_key, verbose=args.verbose)
    except FuyaoAuthError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        print(auth_failure_hint(args.api_key), file=sys.stderr)
        return 2

    print(f"fuyao 联调自检 · {code} · {getattr(provider.client, 'base_url', '?')}")
    print(f"产物目录 {args.output_dir}（原始响应与适配后 DataFrame 都写在这里，"
          f"终端只报计数）")

    checker = SelfCheck(code, provider, args.output_dir,
                        with_industry=args.industry)
    try:
        checker.run_all()
        report = checker.write_summary()
    except FuyaoAuthError as exc:
        # A key was found locally, so construction succeeded — the *server*
        # refused it on the first real request. That is still a key problem, so
        # honour the documented exit code 2 instead of letting a traceback out.
        print(f"\n❌ 服务端拒绝了 API Key: {exc}", file=sys.stderr)
        print(auth_failure_hint(args.api_key), file=sys.stderr)
        return 2
    finally:
        # Restore the unwrapped ``get`` even on Ctrl-C, so a caller that imported
        # this module and kept the provider is not left with a recording wrapper.
        checker.recorder.release()

    totals = checker.totals
    print("\n" + "=" * 60)
    print(f"总请求数 {provider.request_count} 次 · "
          f"✅ {totals[PASS]} · ❌ {totals[FAIL]} · "
          f"⚠️ {totals[WARN]} · 跳过 {totals[SKIP]}")
    print(f"报告 {report}")

    if totals[FAIL]:
        print(f"\n❌ {totals[FAIL]} 项失败 —— 契约被打破，先看 report.md 对应端点小节，"
              f"再对 {args.output_dir}/{{端点}}.raw.json 核对字段。", file=sys.stderr)
        return 1
    if totals[WARN] and args.strict:
        print(f"\n❌ --strict: {totals[WARN]} 项告警按失败处理。", file=sys.stderr)
        return 1
    if totals[WARN]:
        print(f"\n⚠️  {totals[WARN]} 项告警。多数是接口无此字段（如汇率变动影响、"
              f"未收录的 index_id），不是 bug，但值得读一遍。")
    print("\n✅ 数据层契约成立。下一步跑端到端产物："
          f"python scripts/tushare_collector.py --code {code}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
