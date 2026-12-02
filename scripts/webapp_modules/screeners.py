"""Turn screener artifacts into JSON-friendly dashboard data. Read-only.

- screener_results.csv — 龟龟选股器两段筛选结果（36 列，Tushare 形状列名）
- cigarbutt_screen.md  — 烟蒂初筛输出（MD 表格 + 分级统计）

每个单元格输出 {v: 数值|None, s: 显示串}，v 给 JS 排序用，s 给渲染用，
单位换算（万元→亿、小数→百分比）在这一层做完。
"""

from __future__ import annotations

import ast
import csv
import re
from datetime import datetime
from pathlib import Path

# key → 列定义；scale 是数值缩放，pct 表示小数→百分比
TURTLE_COLUMNS: dict[str, dict] = {
    "ts_code": {"label": "代码"},
    "name": {"label": "名称"},
    "industry": {"label": "行业"},
    "channel": {"label": "通道"},
    "close": {"label": "现价", "fmt": "num2"},
    "composite_score": {"label": "综合分", "fmt": "num2"},
    "roe_waa": {"label": "ROE%", "fmt": "num1"},
    "fcf_yield": {"label": "FCF收益率%", "fmt": "num1"},
    "R": {"label": "穿透率R", "fmt": "num1"},
    "floor_premium": {"label": "底价溢价%", "fmt": "num1"},
    "pe_ttm": {"label": "PE(TTM)", "fmt": "num1"},
    "pb": {"label": "PB", "fmt": "num2"},
    "dv_ttm": {"label": "股息率%", "fmt": "num1"},
    "ev_ebitda": {"label": "EV/EBITDA", "fmt": "num1"},
    "circ_mv": {"label": "流通市值(亿)", "scale": 1e-4, "fmt": "int"},
    "total_mv": {"label": "总市值(亿)", "scale": 1e-4, "fmt": "int"},
    "gross_margin": {"label": "毛利率%", "fmt": "num1"},
    "debt_to_assets": {"label": "负债率%", "fmt": "num1"},
    "profit_dedt": {"label": "扣非净利(亿)", "scale": 1e-8, "fmt": "num1"},
    "M": {"label": "分配意愿M", "fmt": "num1"},
    "II": {"label": "门槛II", "fmt": "num1"},
    "R_vs_II": {"label": "R vs II"},
    "cash_adj_pe": {"label": "现金调整PE", "fmt": "num1"},
    "net_debt_ebitda": {"label": "净债务/EBITDA", "fmt": "num1"},
    # floor_premium / fcf_margin / goodwill_ratio 在 screener_core.py 里已 *100，是百分数
    "goodwill_ratio": {"label": "商誉占比%", "fmt": "num1"},
    "fcf_consistency": {"label": "FCF一致性%", "pct": True, "fmt": "int"},
    "fcf_margin": {"label": "FCF利润率%", "fmt": "num1"},
    "floor_baseline": {"label": "底价", "fmt": "num2"},
    "fcf_positive_years": {"label": "FCF正年数", "fmt": "int"},
    "roe_waa_pctile": {"label": "ROE分位", "pct": True, "fmt": "int"},
    "fcf_yield_pctile": {"label": "FCF分位", "pct": True, "fmt": "int"},
    "R_pctile": {"label": "R分位", "pct": True, "fmt": "int"},
    "ev_ebitda_pctile": {"label": "EV分位", "pct": True, "fmt": "int"},
    "floor_premium_pctile": {"label": "溢价分位", "pct": True, "fmt": "int"},
}

DEFAULT_COLUMNS = [
    "ts_code", "name", "industry", "channel", "close", "composite_score",
    "roe_waa", "fcf_yield", "R", "floor_premium", "pe_ttm", "pb", "dv_ttm",
    "ev_ebitda",
]

TURTLE_FILTERS = ["channel", "industry"]

_CIGAR_COLUMNS = [
    ("code", "代码", None),
    ("name", "名称", None),
    ("industry", "行业", None),
    ("pb", "PB", "num2"),
    ("price", "股价", "num2"),
    ("cash_pool", "现金池(亿)", "num1"),
    ("total_liab", "总负债(亿)", "num1"),
    ("t0_nav", "T0_NAV", "num2"),
    ("t2_lower", "T2下界", "num2"),
    ("t2_liquid", "T2流动", "num2"),
    ("grade", "资产垫等级", None),
    ("net_cash_proxy", "净现金代理(亿)", "num1"),
    ("period", "期次", None),
]


def _fmt_num(value: float, fmt: str | None) -> str:
    if fmt == "int":
        return f"{value:,.0f}"
    if fmt == "num1":
        return f"{value:,.1f}"
    if fmt == "num2":
        return f"{value:,.2f}"
    return f"{value:g}"


def _cell(raw: str, spec: dict) -> dict:
    raw = (raw or "").strip()
    if raw == "":
        return {"v": None, "s": "—"}
    if not spec.get("fmt"):  # 无格式化配置 → 字符串列（期次/等级等不做数字解析）
        return {"v": None, "s": raw}
    try:
        value = float(raw.replace(",", ""))
    except ValueError:
        return {"v": None, "s": raw}
    if spec.get("pct"):
        value = value * 100
    if "scale" in spec:
        value = value * spec["scale"]
    return {"v": value, "s": _fmt_num(value, spec["fmt"])}


def _mtime_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")


def load_turtle_screener(csv_path: Path) -> dict:
    """Parse screener_results.csv into dashboard data (ranked rows kept as-is)."""
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        raw_rows = list(reader)

    columns = [key for key in TURTLE_COLUMNS if reader.fieldnames and key in reader.fieldnames]
    rows = []
    for raw in raw_rows:
        cells = {}
        for key in columns:
            cells[key] = _cell(raw.get(key, ""), TURTLE_COLUMNS[key])
        rows.append({"cells": cells})

    return {
        "mtime": _mtime_iso(csv_path),
        "columns": [{"key": k, "label": TURTLE_COLUMNS[k]["label"]} for k in columns],
        "default_columns": [k for k in DEFAULT_COLUMNS if k in columns],
        "filters": TURTLE_FILTERS,
        "rows": rows,
        "charts": _turtle_charts(rows),
    }


def _turtle_charts(rows: list[dict]) -> list[dict]:
    """综合分直方图 + 底价溢价分布（阈值沿用 README 的四段口径）。"""
    score_buckets = [{"label": f"{i / 10:.1f}", "count": 0} for i in range(10)]
    premium_buckets = [
        {"label": "低于底价", "count": 0},
        {"label": "安全边际充足 0–30%", "count": 0},
        {"label": "合理溢价 30–80%", "count": 0},
        {"label": "高溢价 >80%", "count": 0},
    ]
    for row in rows:
        score = row["cells"].get("composite_score", {}).get("v")
        if score is not None and 0 <= score < 1:
            score_buckets[min(int(score * 10), 9)]["count"] += 1
        premium = row["cells"].get("floor_premium", {}).get("v")
        if premium is not None:
            idx = 0 if premium <= 0 else 1 if premium <= 30 else 2 if premium <= 80 else 3
            premium_buckets[idx]["count"] += 1
    return [
        {"title": "综合分分布", "buckets": score_buckets},
        {"title": "底价溢价分布", "buckets": premium_buckets},
    ]


def parse_cigarbutt_screen(md_path: Path) -> dict:
    """Parse cigarbutt_screen.md: header stats + the 13-column result table."""
    text = Path(md_path).read_text(encoding="utf-8", errors="replace")

    asof = None
    m = re.search(r"烟蒂初筛（A 股）[：:]\s*(20\d{6})", text)
    if m:
        raw = m.group(1)
        asof = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"

    stage1_pb = stage1_count = None
    m = re.search(r"Stage 1：PB\s*≤\s*([\d.]+)\s*快筛，\s*(\d+)\s*只入围", text)
    if m:
        stage1_pb, stage1_count = float(m.group(1)), int(m.group(2))

    grade_stats: dict[str, int] = {}
    m = re.search(r"分级结果：(\{[^}]*\})", text)
    if m:
        try:
            grade_stats = {str(k): int(v) for k, v in ast.literal_eval(m.group(1)).items()}
        except (ValueError, TypeError):
            grade_stats = {}

    rows = []
    header_seen = False
    for line in text.splitlines():
        line = line.strip()
        if not header_seen:
            if line.startswith("|") and "代码" in line:
                header_seen = True
            continue
        if line.startswith("|:"):
            continue
        if not line.startswith("|"):
            if rows:  # 表格结束
                break
            continue
        cells_raw = [c.strip() for c in line.strip("|").split("|")]
        if len(cells_raw) != len(_CIGAR_COLUMNS):
            continue
        cells = {}
        for (key, _label, fmt), raw in zip(_CIGAR_COLUMNS, cells_raw):
            spec = {"fmt": fmt}
            cells[key] = _cell(raw, spec)
        rows.append({"cells": cells})

    pb_buckets = [
        {"label": "PB ≤ 0.3", "count": 0},
        {"label": "0.3 < PB ≤ 0.4", "count": 0},
        {"label": "0.4 < PB ≤ 0.5", "count": 0},
    ]
    for row in rows:
        pb = row["cells"].get("pb", {}).get("v")
        if pb is not None:
            idx = 0 if pb <= 0.3 else 1 if pb <= 0.4 else 2
            pb_buckets[idx]["count"] += 1

    return {
        "mtime": _mtime_iso(md_path),
        "asof": asof,
        "stage1_pb": stage1_pb,
        "stage1_count": stage1_count,
        "grade_stats": grade_stats,
        "columns": [{"key": k, "label": label} for k, label, _f in _CIGAR_COLUMNS],
        "default_columns": [k for k, _l, _f in _CIGAR_COLUMNS],
        "filters": ["grade"],
        "rows": rows,
        "charts": [{"title": "资产垫等级分布", "buckets": [
            {"label": k, "count": v} for k, v in grade_stats.items()
        ]}] + [{"title": "PB 分布", "buckets": pb_buckets}],
    }
