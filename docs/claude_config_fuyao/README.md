# `.claude/` 配置的 fuyao 迁移补丁

`.claude/` 目录在本次会话中受工具保护，无法由我直接改写，所以改好的文件放在这里，
由你手动覆盖过去。内容已按「A 股 only + fuyao 数据源」改写完成。

## 一条命令覆盖（PowerShell，在项目根目录执行）

```powershell
Copy-Item docs\claude_config_fuyao\skills\turtle-analysis\SKILL.md `
          .claude\skills\turtle-analysis\SKILL.md -Force
Copy-Item docs\claude_config_fuyao\commands\turtle-analysis.md `
          .claude\commands\turtle-analysis.md -Force
Copy-Item docs\claude_config_fuyao\commands\valuation.md `
          .claude\commands\valuation.md -Force
```

覆盖前想先看差异：

```powershell
git diff --no-index .claude\commands\turtle-analysis.md docs\claude_config_fuyao\commands\turtle-analysis.md
```

## `.claude/commands/business-analysis.md`（212 行，只需 7 处行内替换）

这个文件绝大部分内容与数据源无关，整体替换反而容易引入无关改动，所以列出逐行改法：

| 行 | 原文 | 改为 |
|---|---|---|
| 6 | `...valid A-share (e.g., 600887, 000858.SZ), HK stock (00700.HK), or US stock (AAPL)` | `...valid A-share code (e.g., 600887, 000858.SZ, 688111.SH). HK/US are out of scope — the fuyao data source has no such endpoints; if given one, say so and stop.` |
| 16 | `**1A: Tushare structured data**` | `**1A: 同花顺金融数据 (fuyao) structured data**` |
| 80–81 | `    [HK stocks] + shared/qualitative/references/market_rules_hk.md`<br>`    [US stocks] + shared/qualitative/references/market_rules_us.md` | 整两行删除（A 股 only，条件加载分支已无触发路径） |
| 86 | `    - Tushare data: output/{code}_{company}/data_pack_market.md` | `    - Market data (fuyao): output/{code}_{company}/data_pack_market.md` |
| 185 | `...Annual report PDF is the primary data source; Tushare provides supplementary historical series` | `...Annual report PDF is the primary data source; the fuyao API provides supplementary historical series` |
| 194 | `- If Tushare fails → use yfinance fallback` | `- If the fuyao API fails → retry once, then proceed on PDF + WebSearch only and state which sections are missing. There is no secondary quote source.` |
| 195 | `- If PDF and Tushare data conflict → trust PDF, note discrepancy` | `- If PDF and API data conflict → trust PDF, note discrepancy` |
| 212 | `Usage: /business-analysis 600887 or /business-analysis 00700.HK or /business-analysis AAPL` | `Usage: /business-analysis 600887 or /business-analysis 000858.SZ` |

建议同时在 §Error Recovery 追加一条（注意分节编号：**审计意见属于 §7，不是 §8**，
§8 是行业与竞争；另外 §16 与其他四项**不是同一类缺口**）：

```
- 数据源为 fuyao，六项能力无对应接口，补法分三类，可信度不同：
  · §14 无风险利率 → 协调器 Step A0 检索一次并写入 .env；搜不到就显示「项目默认值」
  · §7 十大股东 / §7 审计意见 / §9 主营构成 / §15 回购 → **只能从年报 PDF 取**，
    照抄原文并给页码。没有 PDF 时这四项就是空的：§17.2 的 O_mm 记「未获取」不是 0，
    审计判断写「未获取」，不得默认标准无保留意见。
  · §16 股权质押 → 只做带来源URL与检索日期的**检索线索**，永不产生数值，
    不进 §17 衍生指标，不作选股器否决门输入。
  缺失即「未知」，不得当作「无问题」；「空占位」表示没查，「未找到公开披露」表示查了没有。
```

## 已随「补数方案 A/B/C」更新的文件

本目录下的三个文件已在方案 A（Rf 自动检索）/ B（PDF 四章节）/ C（质押线索）落地后重写：

- `skills/turtle-analysis/SKILL.md` — 六个缺口改为**三条路线**表格，新增
  `FUYAO_RISK_FREE_SOURCE` / `_ASOF` 两个可选变量，管线补上 Step A0 / Step A1，
  并写明「审计意见属 §7 而非 §8」。
- `commands/turtle-analysis.md` — 新增 Step A0 与 Step A1 两节，含 **A1 必须在 A 之后**
  的原因（>7 天会降级为全量采集，重写 §16）与「照抄原文连主语一起抄」的口径纪律。
- `commands/valuation.md` — 无需再改（Rf 默认 2.0% 的说明与 `config.py` 一致）。

## 顺带一提：`shared/qualitative/references/market_rules_hk.md` / `market_rules_us.md`

保留无害（是定性规则文本，不含代码），但删掉第 80–81 行后已无加载路径。不建议删文件，
免得将来重新支持港股时要重写。
