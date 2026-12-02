# 龟龟投资框架 (Turtle Investment Framework)

AI 辅助的 **A 股** 基本面分析系统。混合架构：Python 脚本完成确定性数据采集，LLM 提示词驱动定性分析与多因子评估。

> **当前版本：v2.0-beta** — PDF-first 单 Agent 架构 + 独立估值模块 + Pre-flight 合并 + 实战验证。详见 [CHANGELOG_V2.md](CHANGELOG_V2.md)。
>
> **数据源已从 Tushare 换为[同花顺金融数据 (fuyao)](https://fuyao.aicubes.cn/)**，
> tushare / yfinance 依赖已彻底移除，覆盖范围随之收窄为沪深 A 股。
> 字段映射、缺口清单与联调步骤见 [docs/FUYAO_MIGRATION.md](docs/FUYAO_MIGRATION.md)。
>
> **架构 / 进展 / 当前问题 / 后续安排的整体快照见
> [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md)**（含「哪些结论已被证明、哪些还没有」）。

## 核心功能

| 模块 | 名称 | 实现方式 | 说明 |
|------|------|----------|------|
| 龟龟策略 | 穿透回报率 + 估值 | 共享定性 + 专属定量 | 完整四因子分析 → 买入/观察/规避 |
| 商业分析 | 6 维度定性评估 | PDF-first 单 Agent | 年报 PDF 作主数据源 + Greenwald 护城河 |
| 估值分析 | 多方法估值 | Python 引擎 + LLM | DCF/DDM/PE Band/PEG/PS 自动分类 |
| 数据采集 | fuyao + WebSearch | Python + Agent | 沪深 A 股，5 年财务数据 |
| 年报解析 | PDF 章节提取 | Python / pdfplumber | 11 个目标章节 + 附注精提取 |
| 选股器 | 龟龟选股器 | Python / 两级筛选 | Tier 1 批量过滤 + Tier 2 深度分析 |
| 报告输出 | MD + HTML 双输出 | Jinja2 模板 | 暗色模式、KPI 卡片、语义色彩标签 |

## 数据源现状与已知缺口

`scripts/fuyao/` 是一层适配器：对外仍然是 Tushare 的列名、单位、`YYYYMMDD`
字符串日期与倒序排列，对内走同花顺 REST 接口。因此 §1–§17 的取数与打分代码
无需改动，但**有 6 类数据在新数据源里没有对应接口**。这 6 项走三条不同的补数路线，
路线本身决定了数据的可信度，不可互换：

| 缺口 | 影响 | 补数路线 |
|------|------|----------|
| 国债收益率曲线 (`yc_cb`) | Rf 无法取数，连带 §II 门槛 / WACC / DDM / 选股器 Factor-2 | **① 协调器自动检索**：Step A0 用 WebSearch 取 10Y 国债到期收益率，校验 0.5–6.0 后写 `.env` 的 `FUYAO_RISK_FREE_RATE` / `_SOURCE` / `_ASOF`；搜不到就什么都不写，§14 显示「项目默认值」2.0% 并标注为假设值 |
| 审计意见 (`fina_audit`) | §7 审计意见空缺；选股器审计否决失效 | **② 年报 PDF**（`pdf_sections.json["AUD"]`）：意见类型/事务所/签字会计师/KAM 逐项照抄。缺失时写「未获取」，**不得默认标准无保留意见** |
| 十大股东 (`top10_holders`) | §7 明细空缺 | **② 年报 PDF**（`HLD`）：含质押栏；空白抄成「未披露」而不是 0 |
| 主营构成 (`fina_mainbz`) | §9 空缺 | **② 年报 PDF**（`SEG`）：分行业/分产品/分地区三张表 + 口径说明 |
| 股票回购 (`repurchase`) | §15 空缺；§17.2 的 O（注销型回购）无输入 | **② 年报 PDF**（`BUY`）：PDF 是唯一能给出**回购用途**的来源，而 O 只计入注销型。用途未披露 → O 记 `未获取`（≠ 0） |
| 股权质押 (`pledge_stat`) | §16 空缺；质押比例否决失效 | **③ 仅检索线索**：协调器 Step A1 把公告原文填进 §16 的四行线索表（带来源URL + 检索日期 + `⚠️ 需人工核实`）。**不换算口径、不写入 §17、不作为否决门输入** |

三条路线的差别就是可信度的差别：① 是一个全局标量，搜一次服务整轮分析，值得自动化；② 是年报原文，
可页码溯源，是这四项唯一的引用级来源；③ 只是提醒人去看一眼公告，一旦被当成数值使用就是伪精确。

选股器不吃 ②③ 两类补数——Tier 2 一轮 200 只股票，WebSearch 是 Agent 侧单次调用，量级对不上。
所以 `screener_core._check_hard_vetoes` 保持停用，`skipped_vetoes = ("股权质押比例", "审计意见")`
在运行报告里显式列出。一个诚实的盲点比 200 个来源不明的数值安全。

选股器另有两处行为变化：Tier 1 的市值门槛改用**流通市值**（全市场快照没有股本数，
算不出总市值），换手率门槛被移除，股息率门槛从 Tier 1 下移到 Tier 2 逐股重算。
详见 `scripts/screener_core.py` 中 `_tier1_filter` / `_check_dividend` 的 docstring。

## 系统架构 (v2.0)

v2.0 采用 **共享模块 + 策略专属模块** 的分层架构，定性分析可独立运行或被不同策略复用。

### 龟龟策略完整流程

```
用户输入 (股票代码 + 年报PDF)
         │
    ┌────▼────┐
    │ Phase 0 │  自动下载年报 (/download-report)
    └────┬────┘
         │
    ┌────▼────┬──────────────┐
    │Phase 1A │  Phase 2A    │  ← 并行运行
    │ fuyao   │  PDF预处理    │
    │数据采集  │  (pdfplumber) │
    └────┬────┴──────┬───────┘
         │           │
    ┌────▼────┐      │
    │Phase 1B │      │
    │WebSearch│      │
    └────┬────┘      │
         │      ┌────▼────┐
         │      │Phase 2B │
         │      │精提取    │
         └──┬───┴────┬────┘
            │        │
       ┌────▼────────▼────┐
       │     Phase 3      │
       │  定性(共享) +     │
       │  定量 + 估值(龟龟) │
       └──────┬───────────┘
              │
     output/{code}_分析报告.md + .html
```

### 独立商业分析流程（PDF-first 单 Agent）

```
/business-analysis {code}
         │
    ┌────▼────────────────┐
    │ 年报 PDF 下载/缓存   │  glob 检查 → 按需下载
    └────┬────────────────┘
         │
    ┌────▼────────────────┐
    │ fuyao 数据采集       │  历史序列补充（§1–§17）
    └────┬────────────────┘
         │
    ┌────▼────────────────┐
    │ 单 Agent 定性分析    │  PDF 直接载入 1M context
    │ D1–D6 全维度        │  交叉验证优于多 Agent 拆分
    └────┬────────────────┘
         │
    report.md + report.html
```

### 各阶段角色

- **Phase 0** — 调用 `/download-report` 命令自动搜索并下载最新年报 PDF
- **Phase 1A** — `tushare_collector.py` 通过同花顺金融数据 (fuyao) API 采集结构化数据，输出 `data_pack_market.md`（含 §1–§17 共 17 个数据段）。文件名保留 `tushare_` 前缀：它现在指的是「Tushare 形状的列契约」，不是数据源。
- **Phase 1B** — Agent 执行 WebSearch 补充治理/行业/子公司等非结构化信息，并填 §16 股权质押线索表（带来源URL + 检索日期）
- **Phase 2A** — `pdf_preprocessor.py` 使用关键词匹配定位年报 11 个目标章节，输出 `pdf_sections.json`
- **Phase 2B** — Agent 从 PDF 章节中精确提取附注数据（含 AUD/HLD/SEG/BUY 四个接口缺口章节，它们没有其他来源）
- **Phase 3** — 定性分析（PDF-first 单 Agent）+ 定量分析（含 Pre-flight Step 0）+ 估值（龟龟专属），输出 MD + HTML 双格式报告

## 快速开始

### 环境要求

- Python >= 3.10
- [同花顺金融数据 (fuyao)](https://fuyao.aicubes.cn/) 账号及 API Key
- （可选）pdfplumber 用于 PDF 解析
- （内置）`/download-report` 命令用于自动下载年报

### 安装

**首次安装（Windows）：**

```bat
git clone https://github.com/terancejiang/Turtle_investment_framework.git
cd Turtle_investment_framework

REM 一键初始化（创建 venv、安装依赖、验证环境）
init.bat
```

**首次安装（macOS / Linux）：**

```bash
git clone https://github.com/terancejiang/Turtle_investment_framework.git
cd Turtle_investment_framework

# 一键初始化（创建 venv、安装依赖、验证环境）
bash init.sh
```

**更新已有项目：**

```bash
cd Turtle_investment_framework
git pull

# 重新安装依赖（tushare/yfinance 已移除，requests 已加入，必须重装一次）
bash init.sh --force-install     # Windows: init.bat --force-install
```

初始化脚本会自动完成：
1. 查找系统中 Python >= 3.10，创建 `.venv`
2. 安装 `requirements.txt` 中的依赖
3. 检查 `HITHINK_FINANCE_API_KEY`，并提示 `FUYAO_RISK_FREE_RATE` 是否已设置
4. 运行测试验证环境

### 配置 API Key

```bash
cp .env.sample .env        # Windows: copy .env.sample .env
# 编辑 .env，填入你的 Key
# HITHINK_FINANCE_API_KEY=your_key_here
```

或者直接设置环境变量：

```bash
export HITHINK_FINANCE_API_KEY='your_key_here'        # macOS / Linux
```

```powershell
# Windows，写入用户级环境变量（持久）
[Environment]::SetEnvironmentVariable("HITHINK_FINANCE_API_KEY", "your_key_here", "User")
```

`.env` 已在 `.gitignore` 中；Key 不要写进代码、提示词、日志或报告。

**强烈建议同时设置无风险利率**——fuyao 没有国债收益率接口，不设置就会用 2.0%
的项目默认假设值（报告里会标注来源，但数值不对会同时影响 §II 门槛、WACC、
DDM 与选股器 Factor-2）：

```bash
# 到中债估值中心查当日 10 年期国债收益率，例如 1.85%
export FUYAO_RISK_FREE_RATE=1.85
```

### 联调自检

真实接口第一次跑通前，先做一次逐接口体检（会写 `output/selfcheck/`，只在终端
汇报条数与检查结论，不打印明细）：

```bash
.venv/bin/python scripts/fuyao_selfcheck.py --code 600519.SH
```

```bat
REM Windows
.venv\Scripts\python scripts\fuyao_selfcheck.py --code 600519.SH
```

约 30 次请求 / 20 秒。退出码 `0` 全通过 / `1` 有失败项 / `2` Key 未配置或代码非法。
`--strict` 把告警也当失败，`--industry` 额外验行业反查。
`output/selfcheck/{端点}.frame.csv` 是真正该看的东西——量级错误在一列数字里显而
易见，在一行 PASS/FAIL 里完全看不见。产物末尾的 `report.md` 附一份「已证 / 未证」
清单。完整部署步骤与故障排查见 [docs/FUYAO_MIGRATION.md](docs/FUYAO_MIGRATION.md) §9。

## 使用方法

### 单股分析

在 [Claude Code](https://claude.com/claude-code) 中使用 slash command：

```
/turtle-analysis 600887          # 完整龟龟策略（定性 + 定量 + 估值）
/business-analysis 600887        # 独立商业分析（PDF-first 6维度定性评估）
/valuation 600887                # 独立估值分析（自动分类 + 多方法估值）
/cigarbutt-analysis 601186       # 静态价值型烟蒂股分析（v2.0-rc，A股 only）
```

`/turtle-analysis` 自动执行 Phase 0 → 1A → 1B → 2A → 2B → 3 完整流程。
`/business-analysis` PDF-first 单 Agent 定性分析（年报 PDF + fuyao 数据）。
`/valuation` 独立估值分析，需先运行 `/business-analysis`（依赖定性报告 + 市场数据）。
`/cigarbutt-analysis` 静态价值型烟蒂策略（自 ciguttprepare v1.7 移植）：Python 指标引擎
（`scripts/cigarbutt_metrics.py` → T0/T1/T2 资产垫、FCF/烧损率、高股息预筛与评分）+
WebSearch 线索 + 年报 PDF 缺口章节 + shared/qualitative 定性模块，Phase 3 做
子类型判定、Fact Check 21 项与评级。数据自动化仅覆盖 A 股；T1 因 fuyao 无有息负债
明细退化为数学界（T0 通过必蕴含 T1 通过）。

### 烟蒂初筛（全市场）

```bash
.venv/bin/python scripts/cigarbutt_screener.py              # PB≤0.5 快筛 + 逐股 T0/T2
.venv/bin/python scripts/cigarbutt_screener.py --pb-max 0.4 # 更严的 Stage 1 门槛
```

两段式：Stage 1 快照快筛（零请求）→ Stage 2 逐股资产负债表（2 请求/只，走缓存）。
T2 双口径夹逼（分项下界 / 流动资产口径），输出 `output/cigarbutt_screen.md`。
北交所默认排除；入围 ≠ 可投资，下一步是单股 `/cigarbutt-analysis`。

> 三个 slash command 与 skill 定义中仍残留 Tushare / 港股 / 美股字样的部分，
> 改好的替换文件在 `docs/claude_config_fuyao/`，按其中 README 覆盖到 `.claude/` 即可。

### 本地 Web 控制台（报告库 + 选股看板）

```bash
.venv/Scripts/python scripts/webapp.py             # Windows，默认 http://127.0.0.1:8000
.venv/bin/python scripts/webapp.py --port 8080     # macOS / Linux
```

浏览器打开 `http://127.0.0.1:8000`：

- **报告库 `/`** — 索引 `output/` 下全部报告与数据包（代码 / 名称 / 策略类型 / 评级 / 日期），
  支持类型筛选与关键词搜索。点开报告：已有导出 HTML 的直接跳转该 HTML，纯 MD 的在线渲染，
  同股票的其他产物列在页面底部。
- **选股看板 `/screener`** — 龟龟选股器（`screener_results.csv`）与烟蒂初筛
  （`cigarbutt_screen.md`）的交互表格：点表头排序、通道/行业/资产垫等级筛选、列开关，
  配综合分 / 底价溢价 / 资产垫等级分布图。页面标注数据文件的更新时间，避免把旧快照当最新。

只读约定：Web 控制台不写 `output/`，不触发分析流程——LLM 分析阶段仍在 Claude Code 中运行，
Python 脚本（选股器 / 初筛）跑完后刷新页面即可看到新数据。

### 数据采集（仅 Phase 1A）

```bash
# 基本用法
.venv/bin/python scripts/tushare_collector.py --code 600887.SH

# 指定输出路径
.venv/bin/python scripts/tushare_collector.py --code 600887.SH --output output/data_pack_market.md

# 附加额外字段
.venv/bin/python scripts/tushare_collector.py --code 600519.SH --extra-fields balancesheet.defer_tax_assets

# 试运行（不调用 API）
.venv/bin/python scripts/tushare_collector.py --code 600887 --dry-run
```

输出 Markdown 包含以下数据段：

| 段号 | 内容 | 来源（Tushare 口径名） | fuyao 状态 |
|------|------|------|------|
| §1 | 基本信息 | stock_basic + daily_basic | ✅ |
| §2 | 行情数据（52 周范围） | weekly | ✅ |
| §3 | 合并利润表（5 年） | income | ✅ |
| §3P | 母公司利润表 | income (report_type=6) | ❌ 无单体报表接口 |
| §4 | 合并资产负债表（5 年） | balancesheet | ✅ |
| §4P | 母公司资产负债表 | balancesheet (report_type=6) | ❌ 同上 |
| §5 | 合并现金流量表 + FCF | cashflow | ✅ |
| §6 | 分红历史 | dividend | ✅ |
| §7 | 股东与治理（十大股东 + 审计意见） | top10_holders / fina_audit | ❌ 需年报 PDF（HLD / AUD） |
| §8 | 行业与竞争 | 占位符（Agent WebSearch 补充） | — |
| §9 | 主营构成 | fina_mainbz | ❌ 需年报 PDF（SEG） |
| §10 | 管理层讨论与分析 | 占位符（Agent 从 PDF MDA 章节读取） | — |
| §11 | 周线数据（10 年） | weekly | ✅ |
| §12 | 财务指标（ROE/毛利率等） | fina_indicator | ✅ 逐报告期请求 |
| §13 | 风险警告 | 自动检测 + Agent | ✅ |
| §14 | 无风险利率 | yc_cb | ⚠️ 协调器 Step A0 检索后写 `FUYAO_RISK_FREE_RATE`；未设则用默认 2.0% 假设值 |
| §15 | 股份回购 | repurchase | ❌ 需年报 PDF（BUY，含回购用途） |
| §16 | 股权质押 | pledge_stat | ⚠️ 仅 WebSearch 线索表，不产生数值 |
| §17 | 衍生指标预计算 | compute_derived_metrics | ⚠️ 依赖上面缺口的项会留空 |

### 年报解析（仅 Phase 2A）

```bash
# 基本用法
.venv/bin/python scripts/pdf_preprocessor.py --pdf 伊利股份_2024_年报.pdf

# 指定输出 + 详细日志
.venv/bin/python scripts/pdf_preprocessor.py --pdf report.pdf --output output/pdf_sections.json --verbose

# 使用 TOC hints 覆盖关键词匹配
.venv/bin/python scripts/pdf_preprocessor.py --pdf report.pdf --hints toc_hints.json
```

提取的 11 个目标章节（关键词定义见 `scripts/pdf_preprocessor.py::SECTION_KEYWORDS`）：

**附注类（7 项）——补充接口已有数据的细节：**

| 缩写 | 章节 | 首要关键词 | 下游用途 |
|------|------|-----------|---------|
| P2 | 受限资产 | 所有权或使用权受限资产 | 步骤9 受限资金 CC → 可自由支配现金 FF |
| P3 | 应收账款账龄 | 应收账款账龄 | 步骤3 收款比率 < 1 时的账龄/坏账核查 |
| P4 | 关联方交易 | 关联方交易 | 步骤3 关联方应收占比 |
| P6 | 或有负债 | 或有负债 | 步骤7 会计准则调整 |
| P13 | 非经常性损益 | 非经常性损益项目及金额 | 步骤4 非经常性现金流入分类 |
| MDA | 管理层讨论与分析 | 管理层讨论与分析 | §10（由 Phase 1 直接读取，不走 Phase 2B） |
| SUB | 主要控股参股公司 | 主要控股参股公司分析 | 条件触发；控股结构 SOTP |

**接口缺口类（4 项）——PDF 是唯一来源，不是补充：**

| 缩写 | 章节 | 首要关键词 | 顶替的接口 |
|------|------|-----------|-----------|
| AUD | 审计意见 | 关键审计事项 | `fina_audit` → §7 审计意见 |
| HLD | 前十名股东 | 前十名无限售条件股东持股情况 | `top10_holders` → §7 股东与治理 |
| SEG | 主营业务构成 | 主营业务分行业、分产品、分地区情况 | `fina_mainbz` → §9 主营业务构成 |
| BUY | 股票回购 | 已回购股份的用途 | `repurchase` → §15 + §17.2 的 `O_mm` |

后四项没提到就是真的没有：`pdf_sections.json` 里 `null` 表示「找了没找到」，键缺失表示
「版本不匹配、根本没找」，两者不可混淆。`metadata.sections_total` 应等于 11。

### 批量选股（龟龟选股器）

```bash
# 完整流程（Tier 1 + Tier 2）
.venv/bin/python scripts/screener_core.py

# 仅 Tier 1 快速筛选
.venv/bin/python scripts/screener_core.py --tier1-only

# 限制 Tier 2 分析数量
.venv/bin/python scripts/screener_core.py --tier2-limit 50

# 自定义阈值
.venv/bin/python scripts/screener_core.py --min-roe 10 --max-pe 30 --min-gross-margin 20

# 自定义排除行业（逗号分隔，行业名取自 stock_basic.industry）
.venv/bin/python scripts/screener_core.py --exclude-industries "银行,保险,证券,多元金融"
.venv/bin/python scripts/screener_core.py --exclude-industries ""    # 不排除任何行业
.venv/bin/python scripts/screener_core.py --include-bank             # 只放开银行

# 导出结果
.venv/bin/python scripts/screener_core.py --csv output/screener.csv --html output/screener.html

# 刷新缓存
.venv/bin/python scripts/screener_core.py --cache-refresh          # 全部刷新
.venv/bin/python scripts/screener_core.py --cache-tier2-refresh    # 仅刷新 Tier 2
```

### Jupyter Notebook

```bash
cd notebooks
jupyter notebook screener.ipynb
```

Notebook 包含 7 个 Cell：初始化 → Tier 1 过滤 → 排名 → Tier 2 分析 → 评分 → 导出 → 个股详情，附 matplotlib 可视化图表。

## 项目结构

```
Turtle_investment_framework/
├── shared/                        # 共享模块（v2.0）
│   └── qualitative/               # 通用定性分析模块
│       ├── coordinator.md          #   v1 入口（Agent Team）
│       ├── coordinator_v2.md       #   v2 入口（PDF-first 单 Agent）
│       ├── qualitative_assessment.md #   v1 6维度分析 prompt
│       ├── qualitative_assessment_v2.md # v2 PDF-first prompt
│       ├── data_collection.md      #   轻量级 WebSearch 指令
│       ├── agents/                 #   Agent Team prompts（v1 保留）
│       │   ├── agent_a_d1d2.md     #     D1(商业模式)+D2(护城河)
│       │   ├── agent_b_d3d4d5.md   #     D3(外部)+D4(管理层)+D5(MD&A)
│       │   ├── agent_summary.md    #     总结 Agent
│       │   └── writing_style.md    #     共享写作风格
│       ├── references/             #   参考文档
│       │   ├── output_schema.md    #     结构化参数输出 schema
│       │   ├── judgment_examples.md #    护城河/MD&A/管理层锚点
│       │   ├── framework_guide.md  #     Greenwald 框架说明
│       │   └── market_rules_*.md   #     港/美股规则（A股 only 后已无加载路径）
│       └── templates/
│           └── dashboard.html      #   HTML 仪表盘模板
├── strategies/                    # 策略专属模块（v2.0）
│   ├── turtle/                    # 龟龟策略
│   │   ├── coordinator.md          #   入口（/turtle-analysis）
│   │   ├── phase2_PDF解析.md        #   PDF 解析指令（11 章节，含 AUD/HLD/SEG/BUY）
│   │   ├── phase3_quantitative.md  #   Pre-flight Step 0 + 穿透回报率（11步）
│   │   ├── phase3_valuation.md     #   估值 + 报告组装
│   │   ├── legacy/                 #   已停用的 v1 副本，仅作对照，不被加载
│   │   │   ├── phase1_数据采集.md   #     采集已由 /business-analysis 接管
│   │   │   └── phase3_preflight.md  #     已合并进 phase3_quantitative.md Step 0
│   │   └── references/             #   策略专属参考
│   │       ├── shared_tables.md    #     税表/阈值/分配公式
│   │       ├── factor_interface.md #     Agent 间参数传递 schema
│   │       └── judgment_examples_turtle.md # G系数/分配/λ锚点
│   ├── valuation/                 # 独立估值模块
│       ├── coordinator.md          #   入口（/valuation）
│       ├── phase2_valuation.md     #   估值方法 + 报告组装
│       └── references/
│           ├── classification_rules.md #  公司类型分类阈值
│           ├── valuation_methods.md #    DCF/DDM/PE Band/PEG/PS 公式
│           ├── valuation_examples.md #   计算示例
│           └── report_template.md  #     报告模板
│   └── cigarbutt/                 # 烟蒂策略（v2.0-rc，自 ciguttprepare v1.7 移植）
│       ├── coordinator.md          #   入口（/cigarbutt-analysis）
│       ├── phase3_assessment.md    #   支柱三判定 + Fact Check 21项 + 评级 + 报告
│       └── references/
│           ├── strategy_rules.md   #     三支柱/子类型ABC/操作方案 + fuyao 覆盖边界
│           └── case_studies.md     #     四案例 + 失败模式
├── scripts/                       # Python 脚本
│   ├── config.py                  #   配置工具（API Key、Rf、股票代码验证）
│   ├── format_utils.py            #   格式化工具（数字、表格、标题）
│   ├── fuyao/                     #   同花顺 REST → Tushare 形状适配层
│   │   ├── client.py              #     限速/重试/错误分类的 GET 客户端
│   │   ├── mapping.py             #     路径与字段映射、单位换算表
│   │   ├── adapters.py            #     每个接口一个 adapt_* 函数
│   │   └── provider.py            #     safe_call(api_name, **kwargs) 门面
│   ├── tushare_collector.py       #   数据采集门面（名称保留，走 fuyao）
│   ├── tushare_modules/           #   §1–§17 取数与格式化
│   │   ├── infrastructure.py      #     期间选择、格式化、分红支付率
│   │   ├── financials.py          #     财务报表 get_* 方法
│   │   ├── other_data.py          #     分部/持股/审计/质押/回购/Rf
│   │   ├── derived_metrics.py     #     §17 衍生指标计算
│   │   └── assembly.py            #     数据包组装
│   ├── fuyao_selfcheck.py         #   联调自检（逐接口单元/顺序/量级断言）
│   ├── pdf_preprocessor.py        #   PDF 年报章节提取
│   ├── split_data_pack.py         #   Agent Team 数据预分发
│   ├── valuation_engine.py        #   估值引擎（DCF/DDM/PEG/PE Band/PS）
│   ├── report_to_html.py          #   MD → HTML 转换（支持 --standalone）
│   ├── screener_config.py         #   选股器配置
│   ├── screener_core.py           #   选股器核心（两级筛选）
│   ├── cigarbutt_metrics.py       #   烟蒂指标引擎（T0/T1/T2、FCF/烧损率、A型预筛）
│   ├── download_report.py         #   年报PDF下载
│   ├── webapp.py                  #   本地 Web 控制台入口（报告库 + 选股看板，只读）
│   └── webapp_modules/            #   Web 控制台模块
│       ├── scanner.py             #     output/ 报告扫描与索引（类型/评级/日期）
│       └── screeners.py           #     选股器 CSV / 烟蒂初筛 MD → 看板数据
├── webapp/                        # Web 控制台前端（无构建，Jinja2 + 原生 JS）
│   ├── templates/                 #   base / index / report / screener
│   └── static/                    #   style.css（沿用报告设计语言）/ reports.js / table.js
├── prompts/                       # v1 提示词（只读遗留）
├── ciguttprepare/                 # 烟蒂策略 v1.7 源提示词（移植基线，只读）
├── notebooks/                     # Jupyter Notebooks
│   └── screener.ipynb             #   选股器交互式 Notebook
├── tests/                         # 测试套件
│   ├── conftest.py
│   ├── fixtures/mock_tushare_responses/   # 名称保留：mock 的是列契约
│   ├── test_cache_utils.py
│   ├── test_collector_cache.py
│   ├── test_config.py
│   ├── test_coordinator.py
│   ├── test_derived_metrics.py
│   ├── test_derived_metrics_grids.py
│   ├── test_download_report.py
│   ├── test_format_utils.py
│   ├── test_fuyao_provider.py      #   适配层单测（形状/单位/顺序/降级）
│   ├── test_integration.py
│   ├── test_output_format.py
│   ├── test_pdf_preprocessor.py
│   ├── test_phase1b_prompt.py
│   ├── test_phase2b_prompt.py
│   ├── test_phase3_prompt.py
│   ├── test_phase3_prompt_grids.py
│   ├── test_qualitative_prompts.py
│   ├── test_quality_control.py
│   ├── test_refresh_market.py
│   ├── test_report_consistency.py
│   ├── test_row_order_defense.py
│   ├── test_screener.py
│   └── test_tushare_client.py
├── output/                        # 输出目录（gitignored）
├── init.sh                        # 环境初始化脚本（macOS/Linux）
├── init.bat                       # 环境初始化脚本（Windows）
├── requirements.txt               # Python 依赖
├── docs/FUYAO_MIGRATION.md        # 数据源迁移：映射表 + 缺口 + 联调
├── CHANGELOG_V2.md                # v1→v2 变更日志
├── feature_list.json              # 功能清单
└── claude-progress.txt            # 开发进度日志
```

## 分析框架详解

### 定性分析（共享模块，6 维度）

v2.0-beta 的定性分析采用 **PDF-first 单 Agent** 架构：年报 PDF 直接载入 1M context 作为主数据源，接口数据仅作历史序列补充。单 Agent 模式在交叉验证上优于多 Agent 拆分，所有维度共享同一 context 消除信息孤岛。

| 维度 | 内容 | 说明 |
|------|------|------|
| D1 商业模式 | 轻/重资产判别、利润结构、资产质量 | 核心维度 |
| D2 护城河 | Greenwald 三维框架（供给侧/需求侧/规模经济）+ 竞对对比 | 6步结构化分析 |
| D3 外部环境 | 行业周期、政策、竞争格局 | — |
| D4 管理层 | 治理结构、激励机制、历史诚信 | — |
| D5 MD&A | 管理层讨论分析、战略一致性 | — |
| D6 控股结构 | 母/子公司关系、关联交易 | 条件触发 |

**D2 护城河分析（v2.0 重大升级）**：6 步结构化分析 — 行业地图 → 量化验证（ROE 门槛 8/15/25%）→ 双框架分析（非技术+技术 × 供给/需求/规模）→ 虚假优势辨析 → 竞对对比表 → 可持续性监控锚点

### 四因子模型（龟龟策略专属）

在定性分析基础上，龟龟策略增加穿透回报率计算和估值：

**因子 2：穿透回报率粗算**
- 从 §17.2 读取 C/B/M/N/OE 等参数 + OE 纠偏
- 否决门（ROE < 8% 或负值 → 直接否决）
- 计算穿透回报率 R% = M × (1 − 分红税率) × OE
- 否决判定（R% < Rf → 否决）

**因子 3：穿透回报率精算**
- 真实现金收入（S/T/U、保守基础、收款比率）
- 经营性流出（W1–W4：供应商/员工/税/利息）
- 基础盈余、AA（含/不含资本化）、CV、λ 系数
- 分配意愿（M）、可预测性
- 输出：精算后 R% + 可靠性标签

**因子 4：估值与安全边际**
- 相对估值（PE/PB 分位数、历史对比）
- 绝对估值指标（EV/EBITDA、现金调整 PE、FCF 收益率等 11 项）
- 基准价（5 种方法取算术平均）+ 溢价分析
- 输出：买入/观察/规避 评级

### 龟龟选股器

两级筛选系统，从全 A 股 5000+ 只中筛选优质标的：

**Tier 1 — 批量过滤（仅市场数据，~5 秒）**

| 过滤条件 | 默认阈值 |
|----------|----------|
| 排除 ST/PT/退市 | 按 `name` 匹配 `*ST` / `ST` / `PT` / `退市` |
| 排除金融三业 | 默认排除 `银行` / `保险` / `证券`（`exclude_industries`，行业名精确匹配） |
| 上市年限 | ≥ 3 年 |
| **流通**市值 | ≥ 5 亿元 |
| PB | 0 < PB ≤ 10 |
| PE（主通道） | 0 < PE_TTM ≤ 50 |
| PE（观察通道） | PE_TTM 缺失（亏损股），按流通市值取前 50 |

排名公式（仅主通道）：`Score = 0.5 × (1/PE)/max(1/PE) + 0.5 × (1/PB)/max(1/PB)`

`dv_weight = 0.4` 仍在配置里但是**惰性的**：全市场快照没有 `dv_ttm`，所以这一项的权重被
按 `pe_weight : pb_weight = 3:3` 重新归一化到另两项上（各 0.5），而不是乘 0——乘 0 会把每只股票
的分数一起压低并改变谁进前 150。同理，换手率门槛（缺自由流通股本）已移除，股息率门槛
**下移到 Tier 2**，由 `_check_dividend` 用「最近12个月每股现金分红 ÷ 现价」逐股重算。
观察通道不参与打分（`tier1_score = 0.0`），它的名额已在过滤阶段按流通市值截断。

主通道取前 150 名 + 观察通道 50 名 → 共 200 只进入 Tier 2。

**Tier 2 — 深度分析（逐只调用 API）**

- 硬否决：**已停用**。质押比 / 非标审计意见两项在 fuyao 无接口，`_check_hard_vetoes`
  恒返回通过，`skipped_vetoes = ("股权质押比例", "审计意见")` 在运行报告里显式列出。
  静默放行会被读成「没有一只股票有质押问题」，所以保留为具名 seam 而不是删掉。
- 股息门槛：`dv_ttm > 0`（从 Tier 1 下移，逐股用原始分红序列重算）
- 财务质量：ROE ≥ 8%、毛利率 ≥ 15%、资产负债率 ≤ 70%（观察通道 ROE 门槛放宽至 0%）
- 因子 2 指标：分配意愿 M、穿透率 R、Threshold II
- 因子 4 指标：EV/EBITDA、现金调整 PE、FCF 收益率、商誉占比
- 基准价：5 种方法（净流动资产/BVPS/10 年低点/股息隐含/悲观 FCF）取算术平均
- 总市值：全市场快照只有流通市值，而因子 2 的 `R = AA×M/市值`、因子 4 的 EV 和各项每股基准价
  都要总市值。Tier 2 逐只重取 `daily_basic` 拿 `total_mv`（成功时 `total_mv_derived=True`）；
  取不到则回退用流通市值并置 `total_mv_derived=False`，让该行可被识别为口径不一致

**底价（Floor Price）— 5 种方法取算术平均**

底价是多维度安全边际锚点，综合物理资产、历史价格、分红能力和现金流生成能力：

| # | 方法 | 公式 | 说明 |
|---|------|------|------|
| 1 | 净流动资产/股 | (现金 + 交易资产 − 有息负债) / 总股数 | 清算视角的底线价值 |
| 2 | 每股净资产 (BVPS) | 归属股东权益(不含少数) / 总股数 | 账面价值锚点 |
| 3 | 10 年历史最低价 | 过去 10 年周收盘价最小值 | 历史极端情绪底部 |
| 4 | 分红折现价 | 近 3 年平均每股分红 / max(Rf, 3%) | 股息率等于折现率时的价格 |
| 5 | 悲观 FCF 资本化价 | 近 5 年最小 FCF / Rf% / 总股数 | 仅当 5 年 FCF 全为正时有效 |

复合基准取有效方法值的 **算术平均**。底价溢价率 = (当前价 / 基准价 − 1) × 100%。

| 溢价率 | 区间含义 |
|--------|----------|
| ≤ 0% | "买入就是胜利"区间 — 当前价低于底价 |
| 0–30% | 安全边际充足 |
| 30–80% | 合理溢价，需成长验证 |
| > 80% | 高溢价，需强成长预期支撑 |

**综合评分权重**

| 维度 | 权重 |
|------|------|
| ROE | 20% |
| FCF 收益率 | 20% |
| 穿透率 R | 25% |
| EV/EBITDA（逆序） | 15% |
| 基准价溢价（逆序） | 20% |

## 测试

```bash
# 运行全部测试（1184 passed, 3 skipped）
.venv/bin/python -m pytest tests/ -v

# 运行单个测试文件
.venv/bin/python -m pytest tests/test_screener.py -v

# 快速模式（遇到失败即停止）
.venv/bin/python -m pytest tests/ -x -q

# 查看覆盖率
.venv/bin/python -m pytest tests/ --cov=scripts --cov-report=term-missing
```

测试覆盖范围（31 个测试文件）：
- 配置与工具函数（`test_config.py`, `test_format_utils.py`, `test_cache_utils.py`）
- 数据采集 + 衍生指标（`test_tushare_client.py`, `test_derived_metrics.py`, `test_derived_metrics_grids.py`）
- fuyao 适配层：形状/单位/排序/缺口降级（`test_fuyao_provider.py`）
- 行序防御与产物一致性（`test_row_order_defense.py`, `test_report_consistency.py`, `test_quality_control.py`）
- PDF 预处理（`test_pdf_preprocessor.py`）
- LLM 提示词验证（`test_phase1b_prompt.py`, `test_phase2b_prompt.py`, `test_phase3_prompt.py`, `test_phase3_prompt_grids.py`, `test_qualitative_prompts.py`）
- 协调器与集成测试（`test_coordinator.py`, `test_integration.py`）
- 输出格式验证（`test_output_format.py`）
- 年报下载（`test_download_report.py`）
- 选股器全流程（`test_screener.py`）
- 缓存与增量刷新（`test_collector_cache.py`, `test_refresh_market.py`）
- Web 控制台：报告扫描 / 看板解析 / 路由（`test_webapp_scanner.py`, `test_webapp_screeners.py`, `test_webapp_routes.py`）

17 个 skip 是刻意的（依赖可选组件或已移除的数据源路径），不是环境问题。

所有测试使用 Mock 数据，不需要 API Key、不联网即可运行。这也意味着它们证明的是「适配层按约定的形状工作」，不是「真实接口返回的就是这个形状」——后者要靠 `scripts/fuyao_selfcheck.py` 在你本机跑一次真实请求来验，见 [docs/FUYAO_MIGRATION.md](docs/FUYAO_MIGRATION.md) §9。

## 技术细节

### 数据单位约定

所有金额统一为 **百万元（RMB）**。适配层先把同花顺返回值折算成 Tushare 口径（元；市值/股本类为万元、成交量为手），采集时再除以 1,000,000，并使用千分位格式化显示。

### 缓存策略

选股器使用 Parquet 格式的分层缓存：

| 数据类型 | 缓存 TTL |
|----------|----------|
| stock_basic（全量股票列表） | 7 天 |
| daily_basic（每日行情） | 当日有效 |
| Tier 2 财务数据（年报类） | 168 小时（7 天） |
| Tier 2 行情数据（周线） | 24 小时 |
| 全局数据（无风险利率） | 24 小时 |

缓存目录：`output/.screener_cache/`

### 速率限制

fuyao API 调用自动限速：默认每次请求间隔 ≥ 0.2 秒（≈5 QPS，可用 `FUYAO_MIN_INTERVAL` 调整），失败自动重试（指数退避 + 抖动，遵守 `Retry-After`）。

## 开发指南

### 功能开发流程

1. 查看 `feature_list.json` 中下一个待实现的 feature
2. 按 feature 的 `steps` 数组顺序实现
3. 同步编写测试（不允许跳过测试）
4. 完成后在 `feature_list.json` 中标记 `passes: true`
5. 按规范提交 commit

### 提交规范

```
feat(category): description [feature #N]
fix(category): description [feature #N]
test(category): description [feature #N]
```

Category 对应 `feature_list.json` 中的分类：`infrastructure`, `phase1a_collect`, `phase1b_websearch`, `phase2a_pdf_preprocess`, `phase3_analysis`, `screener` 等。

### 里程碑

| 标签 | 范围 | 状态 |
|------|------|------|
| v1.0-alpha | 基础设施 (#1–#8) | 已完成 |
| v1.0-beta | 全部脚本 (#1–#47) | 已完成 |
| v1.0 | 完整 pipeline + 提示词 v1 | 已完成 |
| v1.1 | 17 improvements, HK/US support, shared_tables | 已完成 |
| v2.0-alpha | 模块化拆分 + Greenwald 护城河 + Agent Team + HTML 仪表盘 | 已完成 |
| v2.0-beta | PDF-first 单 Agent + 估值模块 + Pre-flight 合并 + 实战验证 | 当前 |
| **v2.0-rc** | **烟蒂策略接入 shared 模块 + 端到端调优** | **核心已完成（2026-09-05，Python 引擎 + 提示词模块 + 真实股票端到端验证；选股器烟蒂初筛与实战调优待做）** |

## 依赖

```
requests>=2.28.0      # HTTP 请求（fuyao REST 客户端的唯一网络依赖）
pandas>=1.5.0         # 数据处理
pdfplumber>=0.9.0     # PDF 文本提取
pytest>=7.0.0         # 测试框架
pyarrow>=10.0.0       # Parquet 缓存
matplotlib>=3.5.0     # 可视化（Notebook）
tqdm>=4.60.0          # 进度条
jupyter>=1.0.0        # Notebook 运行环境
jinja2>=3.0.0         # HTML 模板（报告 + 选股器导出）
```

## License

MIT
