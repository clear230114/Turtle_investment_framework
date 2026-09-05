Run a full Turtle Investment Framework (龟龟投资策略) analysis on stock: $ARGUMENTS

## Input Validation
- Stock code must be a valid **A-share** code (e.g., 600887, 000858.SZ, 300750.SZ, 688111.SH)
- HK (`.HK`) and US codes are **out of scope** — the fuyao data source has no such
  endpoints. If given one, say so and stop; do not attempt a partial run.
- If $ARGUMENTS is empty or invalid, ask the user for a valid stock code before proceeding
- If only digits are given, the code will be normalized by scripts/config.py

## Execution Instructions

Read strategies/turtle/coordinator.md for the full pipeline specification, then execute each phase:

### Prerequisite: Check BA outputs
- **qualitative_report.md** — required. If missing, inform user to run `/business-analysis {stock_code}` first, then stop.
- **data_pack_market.md** — required. If missing, same as above.
- **data_pack_report.md** — optional. If missing, Agent B uses degraded mode (no PDF footnote data).

### Step A0: Risk-Free Rate (optional, skip on failure)
- `WebSearch("10年期国债到期收益率 今日 中国货币网 中债估值中心")`
- Validate `0.5 ≤ rate ≤ 6.0` (percent scale: `1.85` means 1.85%)
- Passing → append/update three lines in the project-root `.env`:
  `FUYAO_RISK_FREE_RATE` / `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF`
- Failing, out of band, or no trustworthy source → **write nothing**. §14 then reads
  「项目默认值」, which is the expected degraded form, not an error. A wrong Rf does not
  raise — it silently tilts §II, WACC, DDM and screener Factor-2 all in one direction.
- Never overwrite an Rf already present in the real environment; a hand-set value wins.

### Step A: Market Data Refresh
```bash
python3 scripts/tushare_collector.py --code $ARGUMENTS --output output/{code}_{company}/data_pack_market.md --refresh-market
```
- Refreshes §1 (price/market cap), §2 (52-week range), §11 (weekly prices), §14 (risk-free rate)
- If data pack is >7 days old, auto-falls back to full collection
- §14 is a configured constant (`FUYAO_RISK_FREE_RATE`), not a fetched series — if it
  reads "项目默认值", the Rf used downstream is an assumption, and §II / WACC inherit it

### Step A1: Pledge Clues (optional, skip on failure)
- **Must run after Step A**, never before: a >7-day-stale pack makes Step A do a full
  re-collect, which rewrites §16 back to the empty placeholder and discards the search.
  `--refresh-market` only touches §1/§2/§11/§14, so a filled §16 survives later refreshes.
- `WebSearch("{company} 控股股东 股权质押 公告")` and
  `WebSearch("{company} 大股东 质押 平仓 减持 风险")`, last 12 months
- First-hand sources only (SSE/SZSE filings, company PDFs, 巨潮资讯). Media restatements
  may be listed as clues but must be labelled as restatements.
- Fill the §16 table in `data_pack_market.md`, one source URL + retrieval date per row
- Copy filing wording **with its subject attached** — 「质押比例」 can mean "of total
  equity" or "of that holder's stake", which differ by an order of magnitude, and the
  conversion needs a share count you do not have
- Found nothing → keep the placeholder table intact and write 「未找到公开披露」, never `0%`.
  An untouched placeholder means "not searched"; 「未找到公开披露」 means "searched, nothing there"
- Clues only: do **not** write `_store["pledge_stat"]`, do not feed §17, do not re-enable
  the screener veto

### Phase 3: Analysis and Report
- **Step 3.1 Agent B**: Read strategies/turtle/phase3_quantitative.md for penetrating return rate calculation
- **Step 3.2 Agent C**: Read strategies/turtle/phase3_valuation.md for valuation + report assembly
  - Reads qualitative_report.md (from /business-analysis) for qualitative parameters
  - Reads phase3_quantitative.md (from Agent B) for quantitative parameters
- Output: output/{code}_{company}/{company}_{code}_分析报告.md

Steps A0 and A1 are optional and never block Phase 3.

## Error Recovery
- Missing BA outputs → stop and prompt user to run /business-analysis first
- Step A refresh failure → proceed with the existing data pack and state, in the report,
  which sections are stale and as of when. There is no secondary price source.
- Auth failure (`HITHINK_FINANCE_API_KEY` unset / rejected) → stop and tell the user how
  to set it. Never print the key.
- Missing data_pack_report.md → Agent B uses degraded mode. **AUD/HLD/SEG/BUY are not
  "extra detail" — the PDF is their only source**, so §7 十大股东, §7 审计意见, §9 主营构成
  and §15 回购 are simply empty. §17.2's `O_mm` records 未获取 (not 0) and the audit
  judgment must not default to 标准无保留意见.
- Step A0 / Step A1 failure → not an error. §14 shows 「项目默认值」 and §16 keeps its empty
  placeholder; both are readable conclusions.
- Sections showing 「数据缺失」 → carry the gap into the report as unknown; do not infer a
  benign value. Note the numbering: 审计意见 is part of **§7 股东与治理**, not §8
  (§8 is 行业与竞争, a WebSearch placeholder).
- Always produce a final report even if partial data

## Output
Final report: output/{code}_{company}/{company}_{code}_分析报告.md

Usage: /turtle-analysis 600887 or /turtle-analysis 000858.SZ
