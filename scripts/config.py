"""Configuration and utility functions for Turtle Investment Framework."""

from __future__ import annotations

import os
import re
import sys
import glob
from typing import Optional


def _load_env_file() -> None:
    """Load .env file from project root if it exists."""
    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    env_path = os.path.normpath(env_path)
    if not os.path.isfile(env_path):
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value


def get_api_key() -> str:
    """Return the fuyao (同花顺金融数据) API key.

    Resolution order is ``.env`` (project root, never overriding a real env var)
    then the process environment, checking ``HITHINK_FINANCE_API_KEY`` first and
    the two legacy spellings after it.

    The key is never printed, logged, or included in an exception message — only
    its absence is reported.

    Raises:
        RuntimeError: if no key is configured.
    """
    _load_env_file()
    for name in ("HITHINK_FINANCE_API_KEY", "FUYAO_API_KEY", "API_KEY"):
        value = (os.environ.get(name) or "").strip()
        if value and value != "replace-me":
            return value
    raise RuntimeError(
        "HITHINK_FINANCE_API_KEY 未设置。\n"
        "方式 1: 复制 .env.sample 为 .env，填入 HITHINK_FINANCE_API_KEY\n"
        "方式 2: set HITHINK_FINANCE_API_KEY=your_key   (Windows)\n"
        "        export HITHINK_FINANCE_API_KEY='your_key'   (macOS/Linux)\n"
        "申请入口: https://fuyao.aicubes.cn/"
    )


#: Fallback 10-year CGB yield (%) when ``FUYAO_RISK_FREE_RATE`` is unset.
#: Roughly the 2024-2025 range for 中债 10Y. It is an *assumption*, not a
#: measurement, and every consumer labels it as such.
DEFAULT_RISK_FREE_RATE = 2.0

#: Plausible range (percent) for a 10-year CGB yield. A configured value outside
#: this band is certainly a mistake — most often a ratio (``0.0185``) typed where
#: a percent (``1.85``) belongs, or a decimal-point slip (``18.5``). Rf feeds the
#: §II threshold, WACC and the DDM, so a wrong number silently poisons several
#: results, whereas a labelled assumption stays visible.
RISK_FREE_SANITY_BAND = (0.5, 6.0)


def get_risk_free_rate() -> "tuple[float, bool]":
    """Return (rate_percent, configured).

    The fuyao API exposes no government-bond curve, so the risk-free rate is a
    configured constant read from ``FUYAO_RISK_FREE_RATE`` (e.g. ``1.85`` for
    1.85%). ``configured`` is False when the default was used, which lets callers
    label the number honestly instead of presenting it as fetched data.

    Returning a value rather than None matters: Rf feeds the §II threshold, the
    DDM/WACC inputs and the screener's Factor-2 gate, so a missing rate silently
    disables several metrics, whereas a labelled assumption stays visible and is
    one env var away from being correct.

    A malformed value, or one outside :data:`RISK_FREE_SANITY_BAND`, is reported
    on stderr and treated as unset.
    """
    _load_env_file()
    raw = (os.environ.get("FUYAO_RISK_FREE_RATE") or "").strip()
    if not raw:
        return DEFAULT_RISK_FREE_RATE, False
    try:
        rate = float(raw)
    except ValueError:
        print(f"[fuyao] FUYAO_RISK_FREE_RATE={raw!r} 无法解析为数字，"
              f"已回退到默认 {DEFAULT_RISK_FREE_RATE}%", file=sys.stderr)
        return DEFAULT_RISK_FREE_RATE, False

    lo, hi = RISK_FREE_SANITY_BAND
    if not (lo <= rate <= hi):
        print(f"[fuyao] FUYAO_RISK_FREE_RATE={raw!r} 不在 {lo}%–{hi}% 之间，"
              f"已回退到默认 {DEFAULT_RISK_FREE_RATE}%。本项目的口径是百分数"
              f"（1.85 表示 1.85%），不是小数（0.0185）。", file=sys.stderr)
        return DEFAULT_RISK_FREE_RATE, False

    return rate, True


def get_risk_free_meta() -> "tuple[Optional[str], Optional[str]]":
    """Return ``(source, as_of)`` describing where the configured Rf came from.

    Reads ``FUYAO_RISK_FREE_SOURCE`` (free text: an institution name or a URL)
    and ``FUYAO_RISK_FREE_ASOF`` (``YYYY-MM-DD`` or ``YYYYMMDD``, normalised to
    the former). Either may be absent; both are ``None`` when unusable.

    Both are ignored unless ``FUYAO_RISK_FREE_RATE`` itself is configured. That
    guard is the point of this function: attributing the 2.0% *default* to 中债
    估值中心 would turn an assumption into a false citation, which is worse than
    an unlabelled assumption because it survives review.

    A malformed ``ASOF`` is reported on stderr and treated as unset — a wrong
    date on a cited number is a reproducibility hazard, so it is dropped rather
    than printed.
    """
    _load_env_file()
    _rate, configured = get_risk_free_rate()
    if not configured:
        return None, None

    source = (os.environ.get("FUYAO_RISK_FREE_SOURCE") or "").strip() or None

    raw_asof = (os.environ.get("FUYAO_RISK_FREE_ASOF") or "").strip()
    as_of = None
    if raw_asof:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_asof):
            as_of = raw_asof
        elif re.fullmatch(r"\d{8}", raw_asof):
            as_of = f"{raw_asof[:4]}-{raw_asof[4:6]}-{raw_asof[6:]}"
        else:
            print(f"[fuyao] FUYAO_RISK_FREE_ASOF={raw_asof!r} 不是 YYYY-MM-DD "
                  f"或 YYYYMMDD，已忽略。", file=sys.stderr)

    return source, as_of


def validate_stock_code(code: str) -> str:
    """Validate and normalize an A-share code.

    Supports ``600887.SH``, ``000858.SZ``, ``300750.SZ``, ``688111.SH`` and bare
    6-digit codes, which are routed to an exchange by their leading digit
    (``6``→SH; ``0``/``3``→SZ; ``4``/``8``→BJ, which is rejected by default).

    带显式后缀的代码会做**后缀 × 首位数字交叉校验**：0/3 开头必须是 .SZ、6 开头
    必须是 .SH（2026-09-05 加固——``000910.SH`` 曾穿透校验，fuyao 对其返回
    ``Unknown thscode``，全端点静默降级为空表）。注意：上证指数代码恰为
    ``000001.SH``，属指数而非个股，fuyao 不提供指数行情，经本校验拒绝属预期。

    A-share only: the project's HK and US paths were removed with the Tushare
    dependency, so a ``.HK``/``.US`` code is rejected here rather than 13 sections
    later with an empty report.

    Raises:
        ValueError: if the code is not a recognised A-share code.
    """
    code = code.strip().upper()

    if re.match(r"^\d{6}\.(SH|SZ)$", code):
        suffix = code[-2:]
        first = code[0]
        expected = {"6": "SH", "0": "SZ", "3": "SZ"}.get(first)
        if expected and suffix != expected:
            exchange = "上交所" if expected == "SH" else "深交所"
            raise ValueError(
                f"{code}: 以 {first} 开头的 A 股代码属于{exchange}，"
                f".{suffix} 后缀与之矛盾，应为 .{expected}。"
            )
        if expected is None and first in ("4", "8"):
            raise ValueError(
                f"{code}: 以 {first} 开头为北交所代码段，.SH/.SZ 后缀与之矛盾；"
                "北交所需显式开启（FUYAO_ENABLE_BJ=1）并使用 xxxxxx.BJ 形式。"
            )
        if expected is None:
            raise ValueError(
                f"{code}: 以 {first} 开头不是沪深 A 股代码段"
                "（6=沪主板/科创，0/3=深主板/创业板）。"
            )
        return code

    if re.match(r"^\d{6}$", code):
        if code.startswith("6"):
            return f"{code}.SH"
        if code.startswith(("0", "3")):
            return f"{code}.SZ"
        if code.startswith(("4", "8")):
            raise ValueError(
                f"{code} 看起来是北交所代码。本项目默认只覆盖沪深两市；"
                "如需尝试北交所，请设置 FUYAO_ENABLE_BJ=1 并使用 xxxxxx.BJ 形式，"
                "但数据覆盖度未经验证。"
            )
        raise ValueError(
            f"Unrecognized A-share code prefix: {code}. "
            "Expected 6xxxxx (SH), 0xxxxx or 3xxxxx (SZ)."
        )

    if re.match(r"^\d{6}\.BJ$", code):
        if os.environ.get("FUYAO_ENABLE_BJ", "").strip() in {"1", "true", "yes"}:
            return code
        raise ValueError(
            f"{code}: 北交所需要显式开启（FUYAO_ENABLE_BJ=1），且覆盖度未经验证。"
        )

    if re.search(r"\.(HK|US)$", code):
        raise ValueError(
            f"{code}: 本项目已限定 A 股（.SH/.SZ）。港股/美股支持随 Tushare "
            "一并移除，数据源 fuyao 的 A 股接口无对应能力。"
        )

    raise ValueError(
        f"Unrecognized stock code format: '{code}'. "
        "Expected: 600887.SH, 000858.SZ, or a plain 6-digit code."
    )


def check_local_pdf(stock_code: str, year: int, search_dir: str = ".",
                    report_type: str = "年报") -> Optional[str]:
    """Check if a report PDF exists locally.

    Args:
        stock_code: Stock code (e.g., '600887' or '600887.SH').
        year: Fiscal year to look for.
        search_dir: Directory to search in.
        report_type: Type of report to search for ('年报' or '中报').

    Returns:
        Path to the PDF if found, None otherwise.
    """
    # Extract numeric part of code
    numeric_code = stock_code.split(".")[0]

    if report_type == "中报":
        patterns = [
            f"*{numeric_code}*{year}*中报*.pdf",
            f"*{numeric_code}*{year}*半年*.pdf",
            f"*{numeric_code}*{year}*interim*.pdf",
            f"*{numeric_code}*{year}*H1*.pdf",
            f"{numeric_code}_{year}_中报.pdf",
        ]
    else:
        patterns = [
            f"*{numeric_code}*{year}*.pdf",
            f"*{numeric_code}*{year}*年报*.pdf",
            f"{numeric_code}_{year}_*.pdf",
        ]

    for pattern in patterns:
        matches = glob.glob(os.path.join(search_dir, pattern))
        if matches:
            return matches[0]

    return None


def validate_pdf(filepath: str) -> "tuple[bool, str]":
    """Validate that a file is a real PDF.

    Args:
        filepath: Path to the file.

    Returns:
        Tuple of (is_valid, reason).
    """
    if not os.path.exists(filepath):
        return False, f"File not found: {filepath}"

    size = os.path.getsize(filepath)
    if size < 100 * 1024:  # 100KB minimum
        return False, f"File too small ({size} bytes), likely not a real annual report"

    with open(filepath, "rb") as f:
        magic = f.read(20)
        if b"%PDF-" not in magic:
            return False, "File does not start with %PDF- magic bytes"

    return True, "Valid PDF"
