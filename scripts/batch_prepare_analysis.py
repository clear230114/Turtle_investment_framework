#!/usr/bin/env python3
"""Batch-prepare analysis inputs (annual report PDF + fuyao data pack) for a list of stocks.

This is the deterministic front half of ``/turtle-analysis`` — Phase 0 (PDF) and
Phase 1A (data pack) — run for many codes at once. The LLM-driven half
(qualitative / quantitative / valuation) still has to read the artifacts this
script produces.

Usage:
    python3 scripts/batch_prepare_analysis.py --from-csv output/screener_results.csv
    python3 scripts/batch_prepare_analysis.py --codes 002478.SZ 688330.SH --year 2025
    python3 scripts/batch_prepare_analysis.py --from-csv ... --only-missing

What it does per stock, skipping anything already present unless --force:
  1. locate the annual report on eastmoney (announcement list -> art_code ->
     attach_url) — ``download_report.py`` needs a URL, and finding that URL is
     the step that used to require a web search per stock
  2. download the PDF into ``output/{code}_{name}/``
  3. run ``pdf_preprocessor.py`` -> ``pdf_sections.json``
  4. run ``tushare_collector.py`` -> ``data_pack_market.md`` (``--refresh-market``
     when the pack already exists)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from typing import Iterable

import pandas as pd
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

ANN_LIST = "https://np-anotice-stock.eastmoney.com/api/security/ann"
ANN_CONTENT = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
CNINFO_QUERY = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_STATIC = "https://static.cninfo.com.cn/"
UA = {"User-Agent": "Mozilla/5.0"}


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(UA)
    return s


def _find_cninfo(session: requests.Session, code6: str, year: int,
                 name: str | None = None) -> tuple[str, str] | None:
    """cninfo (巨潮) is the primary source: its static PDF host serves the file
    directly, while pdf.dfcfw.com answers with a JS challenge page.

    ``searchkey`` matches either a code or a company name, and the two are not
    interchangeable — 000528 returns only 2004-era 「桂柳工」 filings, while
    「柳工」 does not resolve at all, and 600720 is still filed under the former
    name 祁连山. So both spellings are tried before giving up.
    """
    column = "sse" if code6.startswith("6") else "szse"
    keys = [code6] + ([name] if name and name != code6 else [])
    want = f"{year}年年度报告"
    for key in keys:
        try:
            r = session.post(
                CNINFO_QUERY,
                data={
                    "pageNum": 1, "pageSize": 50, "column": column,
                    "tabName": "fulltext", "plate": "", "stock": "",
                    "searchkey": key, "secDate": "", "tdate": "", "type": "",
                    "isHLtitle": "true", "category": "category_ndbg_szsh",
                },
                headers={"Referer": "https://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice",
                         "X-Requested-With": "XMLHttpRequest"},
                timeout=30,
            )
            anns = (r.json() or {}).get("announcements") or []
        except Exception:  # noqa: BLE001 - try the next key
            continue
        cands = [
            a for a in anns
            if want in (a.get("announcementTitle") or "")
            and "摘要" not in a["announcementTitle"]
            and "英文" not in a["announcementTitle"]
            and "取消" not in a["announcementTitle"]
            and "更正" not in a["announcementTitle"]
        ]
        if not cands:
            continue
        cands.sort(key=lambda a: a["announcementTime"], reverse=True)
        adj = cands[0]["adjunctUrl"]
        return cands[0]["announcementTitle"], CNINFO_STATIC + adj.lstrip("/")
    return None


def _find_szse(session: requests.Session, code6: str, year: int) -> tuple[str, str] | None:
    """SZSE official disclosure API — covers SZ listings cninfo's search misses."""
    if code6.startswith("6"):
        return None
    items: list[dict] = []
    for page in range(1, 6):  # the API caps pageSize at 50; annual reports sit 2-3 pages deep
        r = session.post(
            "https://www.szse.cn/api/disc/announcement/annList",
            json={"seDate": [f"{year + 1}-01-01", f"{year + 1}-12-31"], "stock": [code6],
                  "channelCode": ["listedNotice_disc"], "pageSize": 50, "pageNum": page},
            headers={"Referer": "https://www.szse.cn/disclosure/listed/fixed/index.html"},
            timeout=30,
        )
        batch = (r.json() or {}).get("data") or []
        if not batch:
            break
        items.extend(batch)
        if any(f"{year}年年度报告" in i.get("title", "") for i in batch):
            break
    want = f"{year}年年度报告"
    cands = [i for i in items if want in i.get("title", "")
             and "摘要" not in i["title"] and "英文" not in i["title"]]
    if not cands:
        return None
    cands.sort(key=lambda i: i["publishTime"], reverse=True)
    return cands[0]["title"], "https://disc.static.szse.cn/download" + cands[0]["attachPath"]


def _find_eastmoney(session: requests.Session, code6: str, year: int) -> tuple[str, str] | None:
    """Fallback: eastmoney announcement list -> content API -> attach_url."""
    hits: list[dict] = []
    for page in range(1, 7):
        r = session.get(
            ANN_LIST,
            params={
                "sr": -1, "page_size": 100, "page_index": page,
                "ann_type": "A", "client_source": "web",
                "stock_list": code6, "f_node": 0, "s_node": 0,
            },
            timeout=20,
        )
        items = (r.json().get("data") or {}).get("list") or []
        if not items:
            break
        hits.extend(items)
        if items[-1]["notice_date"][:4] < str(year - 1):
            break

    want = f"{year}年年度报告"
    cands = [
        h for h in hits
        if want in h["title"]
        and "摘要" not in h["title"]
        and "英文" not in h["title"]
        and "取消" not in h["title"]
        and "更正" not in h["title"]
    ]
    if not cands:
        return None
    cands.sort(key=lambda h: h["notice_date"], reverse=True)
    art = cands[0]
    r = session.get(
        ANN_CONTENT,
        params={"art_code": art["art_code"], "client_source": "web", "page_index": 1},
        timeout=20,
    )
    url = (r.json().get("data") or {}).get("attach_url")
    if not url:
        return None
    return art["title"], url


def find_annual_report(session: requests.Session, code6: str, year: int,
                       name: str | None = None) -> tuple[str, str] | None:
    """Return (title, pdf_url) of the ``year`` annual report, or None."""
    finders = [
        lambda: _find_cninfo(session, code6, year, name),
        lambda: _find_szse(session, code6, year),
        lambda: _find_eastmoney(session, code6, year),
    ]
    for finder in finders:
        try:
            found = finder()
        except Exception as exc:  # noqa: BLE001 - try the next source
            print(f"    ! source failed: {exc}")
            continue
        if found:
            return found
    return None


def download_pdf(session: requests.Session, url: str, dest: str) -> bool:
    try:
        with session.get(url, timeout=120, stream=True) as r:
            r.raise_for_status()
            tmp = dest + ".part"
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
            size = os.path.getsize(tmp)
            with open(tmp, "rb") as f:
                magic = f.read(5)
            if size < 100 * 1024 or b"%PDF-" not in magic:
                os.remove(tmp)
                return False
            os.replace(tmp, dest)
            return True
    except Exception as exc:  # noqa: BLE001 - batch job, report and move on
        print(f"    ! download failed: {exc}")
        return False


def run(cmd: list[str]) -> int:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True).returncode


def prepare(code: str, name: str, year: int, force: bool, refresh_only: bool) -> dict:
    """Prepare one stock. Returns a status dict for the summary table."""
    code6 = code.split(".")[0]
    out_dir = os.path.join(ROOT, "output", f"{code}_{name}")
    os.makedirs(out_dir, exist_ok=True)
    status = {"code": code, "name": name, "pdf": "-", "sections": "-", "pack": "-"}

    if refresh_only:
        pack = os.path.join(out_dir, "data_pack_market.md")
        if os.path.exists(pack):
            rc = run([PY, "scripts/tushare_collector.py", "--code", code,
                      "--output", pack, "--refresh-market"])
            status["pack"] = "refreshed" if rc == 0 else "refresh-failed"
        return status

    session = _session()

    # 1) annual report PDF
    pdf_path = os.path.join(out_dir, f"{code}_{year}_年报.pdf")
    if force or not os.path.exists(pdf_path):
        found = find_annual_report(session, code6, year, name)
        if not found:
            status["pdf"] = "not-found"
        else:
            title, url = found
            ok = download_pdf(session, url, pdf_path)
            status["pdf"] = "ok" if ok else "download-failed"
            print(f"    PDF: {title} -> {'ok' if ok else 'FAILED'}")
    else:
        status["pdf"] = "exists"

    # 2) pdf sections
    sections = os.path.join(out_dir, "pdf_sections.json")
    if (force or not os.path.exists(sections)) and os.path.exists(pdf_path):
        rc = run([PY, "scripts/pdf_preprocessor.py", "--pdf", pdf_path, "--output", sections])
        status["sections"] = "ok" if rc == 0 else "failed"
    elif os.path.exists(sections):
        status["sections"] = "exists"

    # 3) data pack
    pack = os.path.join(out_dir, "data_pack_market.md")
    if force or not os.path.exists(pack):
        rc = run([PY, "scripts/tushare_collector.py", "--code", code, "--output", pack])
        status["pack"] = "ok" if rc == 0 else "failed"
    else:
        rc = run([PY, "scripts/tushare_collector.py", "--code", code,
                  "--output", pack, "--refresh-market"])
        status["pack"] = "refreshed" if rc == 0 else "refresh-failed"

    return status


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--codes", nargs="*", default=None, help="ts_code list, e.g. 002478.SZ")
    ap.add_argument("--from-csv", default=None, help="read ts_code/name from a screener CSV")
    ap.add_argument("--year", type=int, default=2025, help="annual report year (default 2025)")
    ap.add_argument("--force", action="store_true", help="re-download / re-extract everything")
    ap.add_argument("--refresh-only", action="store_true",
                    help="only refresh market sections of existing data packs")
    args = ap.parse_args(argv)

    targets: list[tuple[str, str]] = []
    if args.from_csv:
        df = pd.read_csv(args.from_csv)
        targets = list(zip(df["ts_code"], df["name"]))
    elif args.codes:
        targets = [(c, c.split(".")[0]) for c in args.codes]
    else:
        ap.error("need --codes or --from-csv")

    print(f"Preparing {len(targets)} stocks (year={args.year}, force={args.force})")
    results = []
    for i, (code, name) in enumerate(targets, 1):
        print(f"[{i}/{len(targets)}] {code} {name}")
        t0 = time.time()
        st = prepare(code, name, args.year, args.force, args.refresh_only)
        st["secs"] = round(time.time() - t0, 1)
        results.append(st)
        print(f"    -> pdf={st['pdf']} sections={st['sections']} pack={st['pack']} ({st['secs']}s)")

    out = pd.DataFrame(results)
    path = os.path.join(ROOT, "output", "batch_prepare_status.csv")
    out.to_csv(path, index=False, encoding="utf-8-sig")
    print(f"\nSummary written to {path}")
    print(out.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
