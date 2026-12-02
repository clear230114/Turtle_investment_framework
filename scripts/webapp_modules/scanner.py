"""Scan output/ and index analysis artifacts for the web report library.

Read-only: this module never writes anything under output/.

扫描范围是 output/ 根目录与一级子目录（如 000543.SZ_皖能电力/）里的 .md/.html。
selfcheck、index_data、reports（PDF 库）、.screener_cache 是工作数据，不进报告库。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# 只存放工作数据的目录，不出现在报告库里
SKIP_DIRS = {"selfcheck", "index_data", "reports", ".screener_cache"}

# 文件名里属于报告类型词、不是公司名的 CJK 段
_NAME_WORDS = {
    "深度分析报告",
    "龟龟策略分析报告",
    "龟龟分析报告",
    "烟蒂分析报告",
    "烟蒂股量化分析报告",
    "定性分析报告",
    "量化分析报告",
    "分析报告",
    "年报",
    "报告",
}

_CODE_RE = re.compile(r"(\d{6})(?:\.(SH|SZ|BJ))?", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

# 策略类型判定关键词（按文件名/标题匹配，依序取第一个命中的）
_STRATEGY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("烟蒂分析", ("烟蒂", "cigarbutt")),
    ("龟龟策略", ("龟龟",)),
    ("商业分析", ("定性分析", "qualitative")),
    ("估值分析", ("估值", "valuation")),
    ("操作纪律", ("纪律",)),
    ("数据包", ("data_pack", "computed_metrics", "phase2b_extract")),
    ("研究笔记", ("research", "shape_")),
    ("专项核查", ("专项核查",)),
]

_RATING_PATTERNS = [
    # 「宝丰能源（600989.SH）— 观察（暂不建仓）」
    re.compile(r"[—–]\s*\**\s*(买入|观察|规避|持有|卖出)"),
    # 「| **仓位建议** | **观察（0–30%…」/「操作结论：排除（仅入观察池）」
    re.compile(r"(?:操作结论|仓位建议|投资评级)[：:\s|*]*\**\s*(买入|观察|规避|排除|持有|卖出)"),
    # 「Fact Check 最终评级 B 级」
    re.compile(r"最终评级[：:\s|*]*\**\s*([A-D][+]?)\s*级?"),
]

_DATE_PATTERNS = [
    # 「分析日期：2026-09-08」/「| 分析日期 | 2026-09-05 |」
    re.compile(r"分析日期[：|\s*]*\**\s*(20\d{2}-\d{2}-\d{2})"),
    # 「数据时点 20260904」
    re.compile(r"数据时点[：|\s*]*\**\s*(20\d{6})"),
]

_GREEN = {"买入", "低估", "A", "A+"}
_AMBER = {"观察", "持有", "B"}
_RED = {"规避", "卖出", "排除", "高估", "C", "D"}


@dataclass
class ReportEntry:
    """One reportable artifact in output/ (md and its html export are one entry)."""

    id: str  # output/ 内相对路径去后缀（posix 风格），用作 URL id
    title: str
    code: str | None
    name: str | None
    strategy: str
    rating: str | None
    rating_kind: str | None  # green / amber / red / None
    date: str | None
    mtime: float
    md_rel: str | None
    html_rel: str | None


def _read_head(path: Path, limit: int = 8192) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def _extract_title(text: str, stem: str) -> str:
    m = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    if m:
        return m.group(1).strip()
    return stem


def _extract_rating(text: str) -> str | None:
    for pat in _RATING_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


def rating_kind(rating: str | None) -> str | None:
    if rating is None:
        return None
    if rating in _GREEN:
        return "green"
    if rating in _AMBER:
        return "amber"
    if rating in _RED:
        return "red"
    return None


def _extract_date(text: str, mtime: float) -> str | None:
    for pat in _DATE_PATTERNS:
        m = pat.search(text)
        if m:
            raw = m.group(1)
            if "-" not in raw:
                raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
            return raw
    return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")


def _extract_name(source: str) -> str | None:
    for run in _CJK_RE.findall(source):
        if run not in _NAME_WORDS:
            return run
    return None


def _extract_code_name(stem: str, parent_dir: str | None) -> tuple[str | None, str | None]:
    # 子目录名（如 000543.SZ_皖能电力）比文件名更规范，优先
    for source in (parent_dir, stem):
        if not source:
            continue
        m = _CODE_RE.search(source)
        if m:
            code = m.group(1) + (f".{m.group(2).upper()}" if m.group(2) else "")
            return code, _extract_name(source)
    return None, None


def _detect_strategy(stem: str, text: str) -> str:
    if "深度分析报告" in stem:
        # 同名产物可能来自龟龟完整流程（穿透回报率）或商业分析，看内容
        return "龟龟策略" if "穿透回报率" in text else "商业分析"
    for strategy, keywords in _STRATEGY_KEYWORDS:
        if any(k in stem or k in stem.lower() for k in keywords):
            return strategy
    return "其他"


def _iter_md_files(output_dir: Path):
    """output/ 根目录 + 一级子目录里的 .md（以及孤立的报告 .html）。"""
    for f in sorted(output_dir.iterdir()):
        if f.is_file() and f.suffix.lower() == ".md":
            yield f, None
        elif f.is_dir() and not f.name.startswith(".") and f.name not in SKIP_DIRS:
            for sub in sorted(f.iterdir()):
                if sub.is_file() and sub.suffix.lower() == ".md":
                    yield sub, f.name
                # 子目录里的孤立 html 同样收录（如导出的报告 html）
                elif sub.is_file() and sub.suffix.lower() == ".html" and "报告" in sub.stem:
                    yield sub, f.name
    for f in sorted(output_dir.iterdir()):
        if f.is_file() and f.suffix.lower() == ".html" and "报告" in f.stem:
            yield f, None


def scan_reports(output_dir: Path) -> list[ReportEntry]:
    """Index every report-like artifact under output/. Newest first."""
    output_dir = Path(output_dir)
    if not output_dir.is_dir():
        return []

    entries: list[ReportEntry] = []
    for path, parent_dir in _iter_md_files(output_dir):
        rel = path.relative_to(output_dir).as_posix()
        suffix = path.suffix.lower()
        md_rel = rel if suffix == ".md" else None
        html_rel = rel if suffix == ".html" else None
        if suffix == ".md":
            html_sibling = path.with_suffix(".html")
            if html_sibling.is_file():
                html_rel = html_sibling.relative_to(output_dir).as_posix()
        else:
            md_sibling = path.with_suffix(".md")
            if md_sibling.is_file():
                # md 存在时以 md 为主条目，html 只是导出物——跳过避免重复
                continue

        text = _read_head(path)
        stem = path.stem
        code, name = _extract_code_name(stem, parent_dir)
        title = _extract_title(text, stem)
        rating = _extract_rating(text)
        mtime = path.stat().st_mtime
        entries.append(
            ReportEntry(
                id=rel[: -len(suffix)],
                title=title,
                code=code,
                name=name,
                strategy=_detect_strategy(stem, text),
                rating=rating,
                rating_kind=rating_kind(rating),
                date=_extract_date(text, mtime),
                mtime=mtime,
                md_rel=md_rel,
                html_rel=html_rel,
            )
        )

    entries.sort(key=lambda e: e.mtime, reverse=True)
    return entries
