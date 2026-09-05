# 缺口补数方案：WebSearch 能补什么、不能补什么

> **状态（2026-09-05 更新）：方案 A / B / C 均已落地**——A（Rf 三件套 +
> 协调器 Step A0 自动检索）、B（pdf_preprocessor 新增 AUD/HLD/SEG/BUY 四章节，
> 已在真实年报上验证 Python 层）、C（§16 质押线索表 + 否决门保持停用）。落地
> 与验证记录见 [PROJECT_STATUS.md](PROJECT_STATUS.md) §2.2 / §4.2 / §4.3。
> 本文保留为设计依据、取舍理由与 §9 验收标准的原始记录；实现细节与文中
> 「建议改法」如有出入，以代码为准。

## 0. 结论速览

| 缺口 | 该走哪条路 | 理由 | 工作量 |
|------|-----------|------|--------|
| 无风险利率 §14 | **WebSearch** | 单个标量、每日公布、有 sanity 区间 | 小 |
| 审计意见（§7 下三级标题） | **年报 PDF** | 原文就在已下载的 PDF 里，逐字、带页码、可复核 | 中 |
| 十大股东 §7 | **年报 PDF** | 同上，且股东表自带质押/标记/冻结列 | 中 |
| 主营构成 §9 | **年报 PDF** | 同上，分行业/分产品/分地区三张表 | 中 |
| 股票回购 §15 | **年报 PDF** | PDF 能读出**用途**（注销/员工持股/市值管理），接口从来读不出 | 中 |
| 股权质押 §16 | WebSearch 只做**线索** | 喂硬否决的数不能来自搜索 | 小 |

六项里只有 Rf 真正适合 WebSearch。四项走 PDF 既更可靠又更便宜——PDF 已经下载、已经
在解析管线里，只是**目标章节没配**。质押两条路都不该当数值用。

## 1. 一个决定性的约束：WebSearch 不在 Python 进程里

WebSearch 是 Agent 工具，不是 Python 库。`tushare_collector.py` 和 `screener_core.py`
是独立 CLI 进程，进程内没有这个能力，也不应该为它引入一个 HTML 抓取器（见 §6）。

所以任何搜来的值只有两条入口：写进 Agent 侧的提示词产物（`data_pack_market.md` 的
§8/§10 占位段、`data_pack_report.md`），或者由 Agent 设成环境变量再启动脚本。

这条约束直接判定了**选股器补不了**。Tier 2 一次跑 200 只，每只搜一遍在延迟、配额和
可复现性上都不成立。所以 `screener_core._check_hard_vetoes` 的两个「未执行」否决项
（股权质押比例、审计意见）在本方案下**保持未执行**，不假装补上。WebSearch 只能救
单股深度分析（`/turtle-analysis`、`/business-analysis`）。

## 2. 分项理由

### 2.1 无风险利率：唯一真正合适的一项

它是全流程唯一一个**全局标量**——一次取值服务整轮分析，不随股票缩放。中债估值中心
与中国货币网每个交易日公布 10 年期国债到期收益率，有权威来源、有明确日期、有可校验
区间。搜错了也容易发现：数值不在 0.5%–6.0% 之间基本就是搜串了。

而它现在的状态是最差的一种：`config.get_risk_free_rate()`（`scripts/config.py:64`）
读 `FUYAO_RISK_FREE_RATE`，没配就静默回退 `DEFAULT_RISK_FREE_RATE = 2.0`
（`config.py:61`）。这个 2.0% 是**假设不是测量**，却同时喂门槛 II、WACC、DDM 和选股器
Factor-2（消费点：`derived_metrics.py:275/561/667/1217`、`valuation_engine.py:253`、
`screener_core.py:606`）。`fuyao_selfcheck.py:999` 因此对未配置判 WARN 而非 PASS。

### 2.2 审计意见 / 十大股东 / 主营构成 / 回购：WebSearch 是严格更差的选择

这四项的权威原文在年报里，逐字、带页码、可复核；搜索得到的是财经媒体的转述。用转述
去喂一个会影响评级的字段，等于把可核查的一手材料换成不可核查的二手材料。

而这里有个实际发现：README 说这四项「需从年报 PDF 补」，但
`pdf_preprocessor.SECTION_KEYWORDS`（`scripts/pdf_preprocessor.py:40-143`）当前的七个
章节是 **P2 受限资产 / P3 应收账款账龄 / P4 关联方交易 / P6 或有事项 / P13 非经常性
损益 / MDA / SUB**——里面没有审计报告、股东情况、分部构成、回购中的任何一个。
Phase 2B 的提取清单（`strategies/turtle/phase2_PDF解析.md:58-164`）也只有这 5+1 项。

也就是说「PDF 补」这条路今天**还没有接通**。最便宜的修法是给这三张配置表加四个章节、
给 Phase 2B 加四块提取清单，而不是另建一套 WebSearch 取数。

回购这一项还有个正面理由：`phase3_quantitative.md:325` 与
`references/factor_interface.md:114` 都写着 `O_mm = 0`，原因是「接口无法区分注销型」。
年报的回购章节会写明用途，所以 PDF 补的不只是金额，是**用途**——这是接口从来给不了
的信息，补上之后 §17.2 的 O 才第一次有真实输入。

### 2.3 股权质押：唯一两难的一项，所以只做线索

年报「前十名股东持股情况」表自带「质押、标记或冻结情况」列，但那是**资产负债表日的
快照**，到你分析时可能已经陈旧八个月。而质押喂的是硬否决——`> 70%` 直接毙掉一只股票。

硬否决的输入不能是搜索结果，原因不是"搜不到"，是**口径本身有歧义**：质押比例可以是
占总股本，也可以是占该股东持股。一个错的数会静默毙掉一只好股票，或放过一只坏的，而
两种错误都不会报错。

所以本方案只把 WebSearch 用作**线索**：搜到质押/冻结/被动减持的公告线索，就在 §13 或
§16 标一条「需人工核实」并附来源 URL，否决门继续显式列为「未执行」。要权威数值只能
去巨潮资讯或交易所公告的定期披露，那是定向抓取而不是搜索，不在本方案范围内。

## 3. 方案 A：Rf 自动查询（改动最小，建议先做这个）

**设计原则：Python 侧签名不动。** `get_risk_free_rate()` 有五个消费点，改返回值会波及
一片。改成新增两个只读的可选环境变量，只被 §14 的展示代码读。

| # | 文件 | 改动 |
|---|------|------|
| 1 | `scripts/tushare_modules/other_data.py:146-175` | `get_risk_free_rate` 额外读 `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF`，填进 §14 表格已有的「来源」列并新增「数据日期」列；两个变量都缺时行为与今天完全一致 |
| 2 | `strategies/turtle/coordinator.md` Phase 1 之前 | 加一步「Rf 取数」：WebSearch 当日 10Y 中债到期收益率 → 校验 `0.5 ≤ rate ≤ 6.0` → 写 `.env` 三个变量 → 再跑 collector。搜不到或越界就**不写**，让它走默认值并在报告里显示「项目默认值」 |
| 3 | `.env.sample` | 加 `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF` 两行注释 |
| 4 | `docs/FUYAO_MIGRATION.md` §9.4 | 补一段「让 Agent 自动查」的可选路径，保留手工设置为主路径 |
| 5 | `tests/test_config.py` + `tests/test_output_format.py` | 两个新变量的存在/缺失两种情况各一个用例 |

**已设的 env 永不被覆盖**，与 `config._load_env_file` 现有的「`.env` 不覆盖真实环境
变量」纪律一致。

**为什么不让 Python 直接抓中债网页**：项目的 `requests` 依赖目前只服务 fuyao 一个
base_url。多一个 HTML 抓取目标就多一个会静默腐烂的解析器——页面改版时它不会报错，
只会开始返回错的数。Agent 搜索至少会把来源 URL 落进报告，让人有机会复核。

## 4. 方案 B：接通年报 PDF 的四个章节

### 4.1 `scripts/pdf_preprocessor.py`

新增四个 section id。关键词按**特异性从高到低**排列（`_center_truncate` 按命中的关键词
居中截断，特异性高的排前面才不会截到目录页）：

| id | 目标章节 | 建议关键词（简体，繁体按现有惯例各加一组） |
|----|---------|--------------------------------|
| `AUD` | 审计报告 | `关键审计事项`、`审计意见`、`标准无保留意见`、`带强调事项段的无保留意见`、`保留意见`、`无法表示意见`、`审计报告` |
| `HLD` | 股东情况 | `前十名股东持股情况`、`前 10 名股东持股情况`、`普通股股东总数`、`控股股东情况`、`实际控制人情况` |
| `SEG` | 主营构成 | `主营业务分行业情况`、`主营业务分产品情况`、`主营业务分地区情况`、`分部报告`、`营业收入构成` |
| `BUY` | 回购 | `回购股份的实施情况`、`已回购股份`、`股份回购`、`回购进展` |

配套三处：

1. **`ZONE_MARKERS`（:157-169）要加一条。** 「股份变动及股东情况」是独立一节，现有九条
   marker 里没有它，`HLD` 和 `BUY` 都落在这一节。建议加
   `(r"第[一二三四五六七八九十百]+节\s*股份变动及股东情况", "HOLDER_ZONE")`。
2. **`SECTION_ZONE_PREFERENCES`（:171-179）** 加四项：`AUD` prefer `FIN_ZONE` / avoid
   `INTRO_ZONE`（目录页和「重要提示」里都会出现"审计报告"字样）；`HLD` prefer
   `HOLDER_ZONE`；`SEG` prefer `MDA_ZONE` + `NOTES_ZONE`（分部报告在附注）；`BUY`
   prefer `HOLDER_ZONE` + `MDA_ZONE`。
3. **`SECTION_EXTRACT_CONFIG`（:146-149）** 给长表放宽：`HLD` 与 `SEG` 用
   `{"buffer_pages": 2, "max_chars": 6000}`；`AUD`、`BUY` 用默认（1 页 / 4000 字）。

实现时需要先读一遍 `_score_match`（:376）和 `find_section_pages`（:449-505）的打分规则，
再决定关键词顺序是否真的生效——命中优先级由打分决定，不是由列表顺序决定。

### 4.2 `strategies/turtle/phase2_PDF解析.md`

提取清单从「5+1 项」扩到「9+1 项」，输出格式（:184-201）相应加四个 `##` 段。每块的
目标字段：

- **AUD**：审计意见类型（标准无保留 / 带强调事项段 / 保留 / 无法表示意见 / 否定）、
  会计师事务所名称、签字会计师、审计费用、关键审计事项条目。**意见类型必须原文照抄**，
  不做归类改写。
- **HLD**：前十名股东表（名称 / 性质 / 持股数 / 持股比例 / 质押或冻结数量）、股东总数、
  控股股东与实际控制人、是否存在一致行动人。质押列**必须标注截止日期**。
- **SEG**：分行业 / 分产品 / 分地区三张表（营业收入、营业成本、毛利率、同比），
  以及各自占总营收比例。
- **BUY**：回购金额、股数、价格区间、进度，**以及用途**（注销 / 员工持股计划 /
  股权激励 / 市值管理）。用途读不出来时标 `⚠️ 未披露用途`，不要猜。

沿用现有纪律：金额统一百万元、每项末尾标 `（年报 p.XX-XX）`、章节为 null 时标
`⚠️ PDF 未找到相关章节`。

### 4.3 Phase 3 侧的合并规则

`data_pack_market.md` 由 Python 先生成，PDF 数据在 `data_pack_report.md` 里，两者的
合并发生在提示词层而不是 Python 层。需要两处补充：

1. `strategies/turtle/phase3_quantitative.md` 的 Pre-flight Step 0：加一条——§7 / §9 /
   §15 / §16 显示「数据缺失」时，改从 `data_pack_report.md` 的 AUD / HLD / SEG / BUY
   段读，并在报告中把来源标成「年报 p.XX」而不是接口。
2. `strategies/turtle/references/factor_interface.md:114` 的 `O_mm` 默认值说明：从
   「§15 无回购记录 → 0」改成「先读年报回购章节的用途；确认为注销型才计入，读不到
   用途才 0」。同时 `phase3_quantitative.md:325` 那句「Tushare 无法区分注销型，默认 0」
   要改写——它现在既提了已移除的数据源，又与新路径矛盾。

### 4.4 测试

`tests/test_pdf_preprocessor.py` 按现有 fixture 模式给四个新 id 各加一个定位用例，
另加一个「四个 id 全部 null 时 Phase 2B 输出仍然合法」的降级用例。

## 5. 方案 C：质押做成风险线索

不用从零设计——`strategies/turtle/legacy/phase1_数据采集.md` 里已经有这个模式。那份
提示词原本是为港美股缺口写的（当年 Tushare 没有港美股的审计/质押/回购/分部数据），
表格自带**来源 URL 列**，正好是现在需要的形状：

```
| 项目 | 内容 | 来源 |
| 大股东质押/减持 | {无 / 有：描述} | {来源URL} |
```

它已经把审计师、审计意见、审计师变更、违规处罚、质押减持、回购计划全列在同一张表里
（`legacy/phase1_数据采集.md:112-126`），搬到 A 股缺口场景只需三步：把对应段落提取成
一小节，接到 `strategies/turtle/coordinator.md` 的 Phase 1B；输出写进 §16 段落而不是
新建章节；每条结论强制带 URL 与检索日期，并标 `⚠️ 需人工核实`。

**明确不做**：不把搜到的比例数字写进 `_store["pledge_stat"]`，不改
`screener_core._check_hard_vetoes`。否决门继续返回 `(True, "")`，`skipped_vetoes` 继续
在运行报告里显示这个盲点。一个诚实的盲点比一个来源不明的数值安全。

## 6. 明确不做的事

- **不给选股器接 WebSearch**（§1 已述：200 只 × 每只若干次搜索，延迟与配额都不成立，
  而且结果不可复现）。
- **不给 Python 加 HTML 抓取器**（§3 已述：多一个会静默腐烂的解析器）。
- **不把搜来的数值写进 §17 衍生指标**。§17 的输入必须是接口数或年报原文。搜来的值只能
  以带来源标注的形式出现在展示段落里，不能混进派生链——一旦进了 §17，下游就无法区分
  它和接口数。
- **不补 §3P / §4P 母公司报表**。fuyao 没有单体报表接口，年报里虽有母公司报表，但那是
  四张完整报表，提取成本远超收益，且当前流程没有消费方。

## 7. 可复现性护栏

项目的设计分工是 Python 确定性取数、LLM 定性判断。把一个进打分公式的**数值**放到
WebSearch 后面就越了这条线：同一只股票今天和明天跑出来的评级可能不同，而回溯「当时
为什么给了买入」的链条就断了。

所以任何非接口来源的数值落盘时必须带**三件套**：来源（URL 或年报页码）、日期、原值。
§14 表格已有的「来源」列（`other_data.py:163-168`）是现成模板，四个 PDF 章节和质押线索
都照这个形状办。

另外两条沿用现有纪律：数值落盘前先做区间校验（越界就拒绝采用而不是照抄）；`None`
（数据缺失）与 `0`（确实为零）不可混——`derive.payout_ratio` 已经这么做了。

## 8. 顺带发现的文档错误（与本方案无关，但该改）

核对改动点时发现 `README.md` 有三处与代码不符：

1. **§8 标成了「审计意见」**（README 数据段表格）。实际 §8 是「行业与竞争」的 Agent
   WebSearch 占位段（`assembly.py:261-269`），审计意见是 §7 下的一个三级标题
   （`assembly.py:243-249`）。
2. **7 个 PDF 章节名全是旧的**。README 写「P2 公司治理 / P3 会计政策 / P4 应收账款 /
   P6 合并报表 / P13 风险」，代码里是「P2 受限资产 / P3 应收账款账龄 / P4 关联方交易 /
   P6 或有事项 / P13 非经常性损益」（`pdf_preprocessor.py:40-143`）。
3. **项目结构树与实际目录不符**。v1 文件已移入 `shared/qualitative/legacy/` 与
   `strategies/turtle/legacy/`；`coordinator_v2.md` / `qualitative_assessment_v2.md`
   已改名为不带 `_v2` 的形式；新增了 `agents/numeric_audit.md`、
   `agents/cleanroom_audit.md`、`references/framework_scope.md`、
   `references/industry_metrics_lookup.md`、`references/writing_style_rules.md`；
   `split_data_pack.py` 在 `shared/qualitative/legacy/scripts/` 而不是 `scripts/`；
   命令文件实际叫 `.claude/commands/download-annual-report.md`。

## 9. 验收标准

| 方案 | 通过标志 |
|------|---------|
| A（Rf） | `python scripts/fuyao_selfcheck.py --code 600519.SH` 的「无风险利率」项从 ⚠️ 变 ✅（`fuyao_selfcheck.py:999` 的 `soft=True` 断言），`--strict` 下能全绿；§14 表格显示来源与数据日期 |
| B（PDF） | `python scripts/pdf_preprocessor.py --pdf <年报> --verbose` 输出里 AUD/HLD/SEG/BUY 四个 id 非 null；`pytest tests/test_pdf_preprocessor.py` 绿；`data_pack_report.md` 出现四个新段且每段带页码 |
| B 端到端 | Phase 3 报告的 §7 / §9 / §15 不再是「数据缺失」，而是带年报页码的数值；§17.2 的 O 不再恒为 0 |
| C（质押） | §16 出现带 URL 与检索日期的线索条目；运行报告里 `skipped_vetoes` 仍然列出「股权质押比例」「审计意见」两项 |

全套做完之后，`docs/FUYAO_MIGRATION.md` §7 的代价清单和 README 的缺口表都要跟着改——
六个缺口会变成「一个自动查、四个走 PDF、一个仅线索」，而不是六个空缺。



