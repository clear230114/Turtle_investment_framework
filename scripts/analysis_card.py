#!/usr/bin/env python3
"""Build a compact per-stock analysis card from a prepared data pack + PDF sections.

The full ``data_pack_market.md`` is ~20 KB per stock; reading 23 of them verbatim
burns context that is better spent on judgment. This script keeps only the
sections the Phase 3 analysis actually argues from, plus trimmed PDF extracts
(audit opinion / top-10 holders / segment table / buyback), and writes one card
per stock under ``output/analysis_cards/``.

Nothing here interprets: every line is copied from the artifacts, so a number in
the card is traceable back to §N of the data pack or to the PDF page.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from typing import Iterable

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CARD_DIR = os.path.join(ROOT, "output", "analysis_cards")

# Sections copied verbatim (heading number -> how many lines to keep, 0 = all)
WANTED = {
    "1": 18, "2": 10, "6": 16, "7": 10, "9": 12, "12": 26,
    "13": 22, "15": 10, "16": 14,
}
DERIVED = {"17.1": 12, "17.2": 30, "17.5": 14, "17.6": 12, "17.8": 40, "17.9": 22}


def split_sections(text: str) -> dict[str, str]:
    """Map heading key ('3', '17.8', '审计意见') -> body text."""
    out: dict[str, str] = {}
    current = None
    buf: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^#{2,3}\s+(.+)$", line)
        if m:
            if current is not None:
                out[current] = "\n".join(buf).strip()
            head = m.group(1)
            mm = re.match(r"^(\d+(?:\.\d+)?)[\.\s、]", head) or re.match(r"^(\d+(?:\.\d+)?)$", head)
            current = mm.group(1) if mm else head.strip()
            buf = [line]
        elif current is not None:
            buf.append(line)
    if current is not None:
        out[current] = "\n".join(buf).strip()
    return out


def trim(body: str, max_lines: int) -> str:
    lines = [ln for ln in body.splitlines()]
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines] + ["…（截断）"]
    return "\n".join(lines)


def pdf_excerpts(sections_path: str) -> str:
    if not os.path.exists(sections_path):
        return "_（无 pdf_sections.json，PDF 侧信息缺失）_"
    with open(sections_path, encoding="utf-8") as f:
        data = json.load(f)
    parts = []
    for key, label, limit in (
        ("AUD", "审计意见", 900),
        ("HLD", "前十名股东", 1200),
        ("SEG", "主营业务构成", 1200),
        ("BUY", "股票回购", 500),
    ):
        val = data.get(key)
        if not val:
            parts.append(f"**{label}**：未获取")
            continue
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        text = re.sub(r"\s+", " ", text)
        parts.append(f"**{label}**：{text[:limit]}")
    return "\n\n".join(parts)


def build(code: str, name: str, out_dir: str, row: dict | None) -> str:
    pack = os.path.join(out_dir, "data_pack_market.md")
    with open(pack, encoding="utf-8") as f:
        text = f.read()
    sec = split_sections(text)

    lines = [f"# {name}（{code}）分析卡", ""]
    if row:
        lines += ["## 选股器记分卡（Tier 2 通过）", ""]
        keys = ["industry", "channel", "close", "circ_mv", "pe_ttm", "pb", "dv_ttm",
                "roe_waa", "gross_margin", "debt_to_assets", "fcf_yield", "R",
                "R_vs_II", "ev_ebitda", "floor_premium", "composite_score"]
        vals = []
        for k in keys:
            v = row.get(k)
            if isinstance(v, float):
                v = f"{v:.3f}"
            vals.append(f"{k}={v}")
        lines += ["　".join(vals), ""]

    for key, limit in WANTED.items():
        if key in sec:
            lines += [trim(sec[key], limit), ""]
    for key, limit in DERIVED.items():
        if key in sec:
            lines += [trim(sec[key], limit), ""]
    if "审计意见" in sec:
        lines += ["## 数据包审计意见段", trim(sec["审计意见"], 10), ""]

    lines += ["## PDF 提取（年报原文）", "", pdf_excerpts(os.path.join(out_dir, "pdf_sections.json")), ""]
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from-csv", required=True, help="screener CSV with ts_code/name")
    args = ap.parse_args(argv)

    os.makedirs(CARD_DIR, exist_ok=True)
    df = pd.read_csv(args.from_csv)
    for _, r in df.iterrows():
        code, name = r["ts_code"], r["name"]
        out_dir = os.path.join(ROOT, "output", f"{code}_{name}")
        if not os.path.exists(os.path.join(out_dir, "data_pack_market.md")):
            print(f"skip {code} {name}: no data pack")
            continue
        card = build(code, name, out_dir, r.to_dict())
        path = os.path.join(CARD_DIR, f"{code}_{name}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(card)
        print(f"{code} {name}: {len(card)} chars -> {os.path.relpath(path, ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
