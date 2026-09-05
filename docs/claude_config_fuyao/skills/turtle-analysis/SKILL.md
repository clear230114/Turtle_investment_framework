# Turtle Investment Framework — Skill Definition

## Skill Info
- **Name**: turtle-analysis
- **Description**: Run a full 龟龟投资策略 (Turtle Investment Framework) fundamental analysis on a Chinese A-share stock
- **Entry Point**: `strategies/turtle/coordinator.md`
- **Slash Command**: `/turtle-analysis <stock_code>`
- **Scope**: A-share only (`.SH` / `.SZ`). HK and US were dropped together with the
  Tushare data source; `scripts/config.py::validate_stock_code` rejects them up front
  rather than producing an empty report 13 sections later.

## Dependencies
- **/business-analysis (prerequisite)**: Produces `qualitative_report.md` + `data_pack_market.md` (and optional `data_pack_report.md`). PDF acquisition and qualitative analysis now live in `/business-analysis`, not in this skill.
- **Python venv**: `.venv/` with `requests`, `pandas`, `pdfplumber` — created by `bash init.sh` (macOS/Linux) or `init.bat` (Windows). Prefer `.venv/bin/python`, or `.venv\Scripts\python.exe` on Windows; fall back to `python3`.
- **同花顺金融数据 (fuyao) API**: requires `HITHINK_FINANCE_API_KEY`. There is **no**
  secondary quote source — a missing key is a hard stop, not a downgrade.

## Required Environment Variables
| Variable | Description | Required |
|----------|-------------|----------|
| `HITHINK_FINANCE_API_KEY` | 同花顺金融数据 (fuyao) API key — apply at https://fuyao.aicubes.cn/ | Yes |
| `FUYAO_RISK_FREE_RATE` | 10Y CGB yield in percent (e.g. `1.85`). The API exposes no bond curve. Unset ⇒ reports use a 2.0% **assumption**, labelled as such. Step A0 writes this automatically when a search succeeds. | Recommended |
| `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF` | Provenance for the above. Ignored unless the rate itself is set — an assumption must never wear a citation. | Optional |

Never echo the key value into the conversation, a log, or a report.

## Data gaps to expect (no fuyao endpoint exists)
Six capabilities have no endpoint. They are **not** equally recoverable, and the
difference is credibility, so do not describe them with one sentence:

| Gap | Route | What a reader can do with it |
|-----|-------|------------------------------|
| §14 无风险利率 | Coordinator **Step A0** searches once and writes `.env` (band-checked `0.5–6.0`) | Cited value with a date; falls back to a labelled 2.0% assumption |
| §7 审计意见 (AUD), §7 十大股东 (HLD), §9 主营构成 (SEG), §15 回购 (BUY) | Annual-report **PDF**, verbatim with page citations (`/business-analysis` Step 1C) | Traceable to a page. **Without the PDF these four are empty** — §17.2's `O_mm` records 未获取, not 0, and the audit判断 must never default to 标准无保留意见 |
| §16 股权质押 | Coordinator **Step A1** — a clue table with source URL + retrieval date | A prompt to go read the filing yourself. **Never a number**: it does not enter §17 and is not a screener veto input |

Treat an empty section as *unknown*, not as *clean*. 「数据缺失」≠ 0.
An unfilled §16 placeholder means "not searched"; 「未找到公开披露」 means "searched,
nothing there" — those are different facts.

Note the section numbers: 审计意见 is part of **§7 股东与治理**, not §8 (§8 is 行业与竞争).

## Pipeline Phases
1. **Prerequisite check**: Verify `output/{code}_{company}/qualitative_report.md` and `data_pack_market.md` exist (outputs of `/business-analysis`). If missing, tell the user to run `/business-analysis {stock_code}` first, then stop. `data_pack_report.md` is optional (Agent B degrades gracefully without PDF footnote data).
2. **Step A0 — risk-free rate (optional)**: WebSearch the 10Y CGB yield, validate `0.5 ≤ rate ≤ 6.0`, write the three `.env` variables. On failure write nothing; §14 then reads 「项目默认值」. Not writing beats writing a wrong Rf, which would silently tilt every discounted conclusion downstream.
3. **Step A — market data refresh**: `scripts/tushare_collector.py --refresh-market` refreshes §1/§2/§11/§14 (price/market cap, 52-week range, weekly prices, risk-free rate). If the data pack is >7 days old, it auto-falls back to full collection.
4. **Step A1 — pledge clues (optional)**: WebSearch controlling-shareholder pledge/liquidation filings and fill the §16 clue table. **Must run after Step A** — a >7-day-stale pack makes Step A do a full re-collect, which rewrites §16 back to the empty placeholder. Copy filing wording with its subject attached; do not convert 质押比例 between "of total equity" and "of that holder's stake".
5. **Phase 3.1 — Agent B (quantitative)**: Read `strategies/turtle/phase3_quantitative.md`. Runs Step 0 data validation + accounting anchoring, then the 11-step penetrating return rate calculation. Output: `phase3_quantitative.md`.
6. **Phase 3.2 — Agent C (valuation + report)**: Read `strategies/turtle/phase3_valuation.md`. Reads `qualitative_report.md` (from `/business-analysis`) and Agent B's output, then assembles the final report.

Steps A0 and A1 are optional; failing or skipping either does not block Phase 3,
because each has a degraded form that is itself a readable conclusion.

## Output
- `output/{code}_{company}/` — all intermediate and final files
- Final report: `{company}_{code}_分析报告.md`
