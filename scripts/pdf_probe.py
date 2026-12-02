#!/usr/bin/env python3
"""Probe annual-report PDFs for the four fields the data source cannot supply.

``pdf_preprocessor.py`` locates its 11 target chapters by keyword, which works
when the TOC matches but silently returns the *first* page mentioning a keyword
— for several filings that is a bond section, not the audit report. This script
takes the opposite approach: it searches every page for the exact anchor string
(「审计意见类型」「关键审计事项」「前10名股东」「分行业」) and prints the text
around the hit, so the caller can judge whether the match is the real section.

Output is a per-stock markdown block; nothing is interpreted.

Usage:
    python3 scripts/pdf_probe.py --from-csv output/screener_results.csv --out output/pdf_probe.md
"""

from __future__ import annotations

import argparse
import glob
import os
import re
from typing import Iterable

import pandas as pd
import pdfplumber

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ANCHORS = {
    "审计意见": ("审计意见类型", 700),
    "关键审计事项": ("关键审计事项", 1100),
    "主要股东": ("前10名股东持股情况", 700),
    "主营分行业": ("分行业", 700),
}


def probe(pdf_path: str) -> dict[str, str]:
    found: dict[str, str] = {}
    with pdfplumber.open(pdf_path) as pdf:
        total = len(pdf.pages)
        for label, (anchor, limit) in ANCHORS.items():
            for i in range(total):
                text = pdf.pages[i].extract_text() or ""
                if anchor not in text:
                    continue
                idx = text.find(anchor)
                snippet = text[max(0, idx - 200): idx + limit]
                snippet = re.sub(r"[ \t]+", " ", snippet)
                snippet = re.sub(r"\n{2,}", "\n", snippet)
                found[label] = f"[p.{i + 1}] {snippet.strip()}"
                break
    return found


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from-csv", required=True)
    ap.add_argument("--out", default=os.path.join(ROOT, "output", "pdf_probe.md"))
    args = ap.parse_args(argv)

    df = pd.read_csv(args.from_csv)
    blocks = []
    for _, r in df.iterrows():
        code, name = r["ts_code"], r["name"]
        d = os.path.join(ROOT, "output", f"{code}_{name}")
        pdfs = sorted(glob.glob(os.path.join(d, "*.pdf")))
        if not pdfs:
            blocks.append(f"### {code} {name}\n无 PDF\n")
            continue
        try:
            got = probe(pdfs[0])
        except Exception as exc:  # noqa: BLE001 - keep the batch going
            blocks.append(f"### {code} {name}\n提取失败：{exc}\n")
            continue
        parts = [f"### {code} {name}"]
        for label in ANCHORS:
            parts.append(f"**{label}**：{got.get(label, '未找到')}")
        blocks.append("\n".join(parts) + "\n")
        print(f"{code} {name}: {len(got)}/4 anchors")

    with open(args.out, "w", encoding="utf-8") as f:
        f.write("# PDF 定向提取（审计/股东/主营）\n\n" + "\n".join(blocks))
    print(f"written -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
