Run a static-value cigar-butt (烟蒂股) analysis on A-share stock: $ARGUMENTS

## Input Validation
- Stock code must be a valid A-share (e.g., 600887, 000858.SZ). This strategy's
  data automation covers A-shares only — HK/US codes are rejected by
  scripts/config.py::validate_stock_code.
- If $ARGUMENTS is empty or invalid, ask the user for a valid stock code before proceeding.

## Execution Instructions

Read strategies/cigarbutt/coordinator.md for the full pipeline specification, then execute:

### Phase 1: Python data layer
```bash
python scripts/tushare_collector.py --code $ARGUMENTS
python scripts/cigarbutt_metrics.py --code $ARGUMENTS
```
- 1A produces `output/data_pack_market.md` (§1-§17)
- 1A2 produces `output/cigarbutt_metrics.md` (§CB.1-§CB.5: T0/T1/T2 资产垫、FCF、
  烧损率、A 型预筛与股息评分、B/C 可算前置) — hits 1A's TTL cache, zero extra requests
- **cigarbutt_metrics.md is mandatory**: if it fails to produce, stop and show the error.

### Phase 1B: WebSearch clues (fuyao 无源项)
- 实际控制人身份与国企层级（加分项 #21）
- 上市子公司名单/持股比例/最新市值（加分项 #20 / B 型 SOTP）
- 近12个月回购记录（C1b）、管理层增减持、大股东质押比例（口径歧义只记录）
- 每条线索必须带来源 URL + 检索日期 + 「⚠️ 需人工核实」

### Phase 2: Annual report PDF (optional, user-provided)
- If a PDF path is available: `python scripts/pdf_preprocessor.py --pdf {pdf}` then
  extract per strategies/turtle/phase2_PDF解析.md → data_pack_report.md
- Consumed by Fact Check #1 (受限现金), #8/#9/#10 (或有/承诺/担保), #14 (关联交易),
  #17 (审计意见 — 非标 = 一票否决), #19 (政府补贴)
- No PDF → those items become WARNING-Data. **不得默认标准无保留意见**。

### Phase 2Q: Qualitative module (shared)
- Run shared/qualitative/ per its coordinator.md → qualitative_report.md
- Reuse an existing qualitative_report.md for the same stock instead of re-running.

### Phase 3: Assessment and report
- Read strategies/cigarbutt/phase3_assessment.md and execute all 6 steps:
  支柱三判定 → 子类型专项 → Fact Check 21 项 → 评级 → 操作方案 → 报告组装
- Output: output/{company}_{code}_烟蒂分析报告.md

## Error Recovery
- Missing cigarbutt_metrics.md → stop, show the Python error, do not proceed with LLM-computed numbers
- Missing PDF / qualitative_report.md → degraded mode (WARNING-Data), never fabricate
- WebSearch unavailable → record clues as 未检索到, never fill from memory

Usage: /cigarbutt-analysis 600887
