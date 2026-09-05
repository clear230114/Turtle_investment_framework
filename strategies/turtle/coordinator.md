# 龟龟投资策略 v2.0 — 协调器（Coordinator）

> **角色**：你是项目经理。职责：(1) 验证输入并通过 AskUserQuestion 补全缺失信息；(2) 检查前置条件（定性分析报告）；(3) 按依赖关系调度 Phase 0→1→2→3；(4) 监控 checkpoint 和超时；(5) 交付最终报告。你不执行数据采集或分析计算。
>
> Phase 3 使用串行 Agent 架构（preflight → Agent B定量 → Agent C估值+报告）。定性分析由 /business-analysis 模块前置完成。

---

## 输入解析

本项目已限定 A 股。`config.validate_stock_code` 在入口就拒绝 `.HK` / `.US`，所以输入只有一项。

| 输入项 | 示例 | 必需？ |
|--------|------|--------|
| 股票代码或名称 | `600887` / `600887.SH` / `伊利股份` | 必需 |

**解析规则**：
1. 从用户消息中提取股票代码或公司名称。
2. 代码格式化：6 位裸代码按首位定交易所（`6`→SH；`0`/`3`→SZ；`4`/`8`→BJ，默认拒绝）。
3. 若用户只给了公司名称，先在 `{workspace}/output/` 下找已有的 `{code}_{company}` 目录；
   找不到时用 `stock_basic`（代码表单只查询，1 次请求）确认代码，仍有歧义则 AskUserQuestion。
4. 年报 PDF 不是本策略的输入。PDF 下载与附注提取都由 `/business-analysis` 负责，
   龟龟策略只读它落盘的 `data_pack_report.md`（见下方前置条件检查）。

---

## AskUserQuestion 交互

输入不完整时，**立即使用 AskUserQuestion**，不猜测。

| # | 触发条件 | 问题 | 选项 |
|---|---------|------|------|
| 1 | 模糊或重名公司 | "确认您要分析的公司" | {公司1}({代码1}) / {公司2}({代码2}) |
| 2 | `HITHINK_FINANCE_API_KEY` 未设置 | "请配置同花顺金融数据 API Key" | 我自己写入环境变量 / 由你代配（写入用户级凭据文件） |

**不触发**：完整 A 股代码 → 直接执行；持股渠道 → A 股无此概念，默认「长期持有 / 股息税按持有期」，
不再询问；Key 已设置 → 直接使用，不复述、不打印。

> **不再有的两个问题**：持股渠道（港股通/美股券商）和 `TUSHARE_TOKEN`。前者随港股/美股路径
> 一并移除，后者已被 `HITHINK_FINANCE_API_KEY` 取代——**没有 yfinance 降级路径**，Key 缺失就是
> 硬失败，不会静默切到另一个数据源。

---

## 前置条件检查

输入解析完成后（`{code}` 和 `{company}` 已确定），执行以下检查：

```
{output_dir} = {workspace}/output/{code}_{company}
```

**必须存在**：
1. `{output_dir}/qualitative_report.md` — 定性分析报告
   - 确认末尾包含 "结构化参数" 表（含 `moat_rating`、`capital_intensity` 等参数）
   - 若不存在 → **停止执行**，输出提示：
   ```
   ⚠️ 前置条件不满足：未找到 qualitative_report.md
   请先运行 /business-analysis {stock_code} 生成定性分析报告。
   ```

2. `{output_dir}/data_pack_market.md` — 市场与财务数据包（同花顺金融数据 / fuyao）
   - 若不存在 → **停止执行**，同上提示
   - 若存在 → 检查时效性，通过 `--refresh-market` 刷新市场数据（§1/§2/§11/§14）

**可选**：
3. `{output_dir}/data_pack_report.md` — PDF 附注数据（由 /business-analysis Step 1C 生成）
   - 若存在 → Agent B 使用完整数据（P2/P3/P4/P6/P13/SUB + AUD/HLD/SEG/BUY）
   - 若不存在 → Agent B 使用降级方案（无附注数据）

> **AUD / HLD / SEG / BUY 四项不是「附注补充」，而是唯一来源。** fuyao 无
> `fina_audit` / `top10_holders` / `fina_mainbz` / `repurchase` 接口，
> `data_pack_market.md` 的 §7 审计意见、§7 十大股东、§9 主营构成、§15 回购一律显示「数据缺失」。
> 没有 `data_pack_report.md` 时这四处就是空的：§17.2 的 `O_mm` 记 `未获取`（不是 0），
> §7 的审计判断只能写「未获取」（不得默认标准无保留意见）。
> 这不阻塞分析，但要在报告里标出来。

> 定性分析和 PDF 附注提取已从龟龟策略中解耦，由 `/business-analysis` 独立完成。
> 龟龟策略直接读取其输出，不再内嵌定性分析或 PDF 提取流程。

---

## 阶段调度

```
┌─────────────────────────────────────────────────┐
│              用户输入解析                          │
│   股票代码 = {code}（仅 .SH/.SZ）                  │
│   API Key = HITHINK_FINANCE_API_KEY（必需）        │
└──────────┬──────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────┐
│  前置条件检查                                      │
│  qualitative_report.md 存在？ → 必须               │
│  data_pack_market.md 存在？ → 必须                 │
│  data_pack_report.md 存在？ → 可选（降级方案）      │
│    不满足 → 提示运行 /business-analysis，停止       │
└──────────┬──────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────┐
│  Step A0: 无风险利率取数（可选）                    │
│  WebSearch 10Y 国债到期收益率 → 校验 0.5–6.0      │
│  → 写 .env 的 RATE/SOURCE/ASOF 三个变量           │
│  → 搜不到或越界则不写，§14 显示「项目默认值」        │
└──────────┬──────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────┐
│  Step A: 市场数据刷新                              │
│  tushare_collector.py --refresh-market            │
│  → 更新 §1/§2/§11/§14（股价/市值/周线/Rf）        │
│  → 超过7天自动降级为全量采集                        │
└──────────┬──────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────┐
│  Step A1: 股权质押线索检索（可选）                  │
│  WebSearch 控股股东质押/平仓 → 填 §16 线索表        │
│  → 每条带来源URL + 检索日期 + ⚠️ 需人工核实         │
│  → 只做线索，不进 §17，不改否决门                   │
│  → 必须在 Step A 之后（全量采集会覆盖 §16）         │
└──────────┬──────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────┐
│     Phase 3: 分析与报告                             │
│                                                    │
│  Step 3.1: Agent B（数据校验 + 穿透回报率）         │
│      含 Step 0 口径锚定（原 pre-flight 已合并）     │
│      ↓                                             │
│  Step 3.2: Agent C（估值 + 报告组装）               │
│      输入：qualitative_report.md + Agent B 输出     │
│      ↓                                             │
│  输出：{公司名}_{代码}_分析报告.md                   │
└──────────┬──────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────┐
│           协调器交付                               │
│  确认报告文件已生成，返回给用户                      │
└─────────────────────────────────────────────────┘
```

---

## Sub-agent 调用指令

### 环境准备（首次运行）

```bash
bash init.sh   # 创建 .venv 并安装依赖（pandas / requests / pdfplumber 等）
```

> 优先使用 `.venv/bin/python` 执行下方脚本；无 venv 时回退 `python3`。

### Step A0：无风险利率取数（可选，失败即跳过）

Rf 是全流程唯一一个**全局标量**——一次取值服务整轮分析，不随股票缩放，所以值得单独搜一次。
fuyao 无国债收益率曲线接口，不搜就只能用 `DEFAULT_RISK_FREE_RATE = 2.0`，而这个 2.0% 会同时
喂 §II 门槛、WACC、DDM 和选股器 Factor-2。

1. `WebSearch("10年期国债到期收益率 今日 中国货币网 中债估值中心")`，取当日或最近交易日值。
2. **区间校验 `0.5 ≤ rate ≤ 6.0`**（百分数口径，1.85 表示 1.85%）。
3. 校验通过 → 往项目根目录 `.env` 追加三行（键已存在则改值，不新增重复行）：

```
FUYAO_RISK_FREE_RATE=1.85
FUYAO_RISK_FREE_SOURCE=中国货币网 10年期国债到期收益率
FUYAO_RISK_FREE_ASOF=2026-09-04
```

4. 校验不通过、搜不到、或来源可疑 → **什么都不写**。§14 会照旧显示「项目默认值」，
   `fuyao_selfcheck.py` 照旧给这一项 ⚠️。这是预期行为，不是失败。

纪律三条：

- **不写 `.env` 比写错值安全得多。** 一个错的 Rf 不会报错，只会让下游所有折现结论一起偏，
  而且事后无法从报告里看出来。
- `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF` 只在 `FUYAO_RISK_FREE_RATE`
  也设置了时才生效——不能给默认值 2.0% 挂一个中债的来源，那会把假设伪装成引用。
- 已经存在于真实环境变量里的 Rf 不要覆盖（`config._load_env_file` 本身也不覆盖）：
  用户手工设的值优先于搜来的值。

### Step A：市场数据刷新

```
# === 使用 --refresh-market 模式刷新市场敏感数据 ===
# data_pack_market.md 已由 /business-analysis 生成，仅刷新 §1/§2/§11/§14
# 超过 7 天自动降级为全量采集

Bash(
  command = "python3 scripts/tushare_collector.py --code {ts_code} --output {output_dir}/data_pack_market.md --refresh-market",
  description = "StepA 市场数据刷新"
)
```

### Step A1：股权质押线索检索（可选，失败即跳过）

§16 是唯一一个**既无接口、又无标准年报附注可抄**的缺口：fuyao 没有 `pledge_stat`，年报里质押信息
散落在「股本变动及股东情况」的表格备注和临时公告里，Phase 2 的 PDF 提取管不到。所以脚本在 §16
留了一张空的线索表（`other_data.py::_PLEDGE_PLACEHOLDER`），由本步骤填。

**必须在 Step A 之后执行。** Step A 超过 7 天会降级为全量采集，那会用空占位重写整个
`data_pack_market.md`；先搜后刷等于白搜。`--refresh-market` 只动 §1/§2/§11/§14
（`assembly.py::_REFRESH_SECTIONS`），所以填好的 §16 能安全穿过后续的增量刷新。

1. 两次检索，取近 12 个月内的结果：
   - `WebSearch("{公司名} 控股股东 股权质押 公告")`
   - `WebSearch("{公司名} 大股东 质押 平仓 减持 风险")`
2. 只认可**一手来源**：上交所/深交所公告、公司公告 PDF、巨潮资讯。财经媒体转述可作为线索，
   但必须在「内容」栏里写明是转述。
3. 把结论写进 `{output_dir}/data_pack_market.md` 的 §16 表格，逐行替换 `{...}` 占位：

```
| 项目 | 内容（原文表述） | 来源URL | 检索日期 |
|:-----|:---------------|:-------|:--------|
| 控股股东质押 | 无（截至2025年报未见质押披露） | https://... | 2026-09-04 |
| 质押比例线索 | 「本公司控股股东所持公司股份中 12.3% 处于质押状态」 | https://... | 2026-09-04 |
| 平仓/强制处置风险提示 | 未找到公开披露 | — | 2026-09-04 |
| 近期解质押/新增质押 | 未找到公开披露 | — | 2026-09-04 |
```

4. 搜不到、或只搜到无法溯源的二手说法 → **整表保留占位不动**，不要删除 §16。
   空占位表示「没查」，「未找到公开披露」表示「查了没有」，两者对读者不是一回事。

纪律四条：

- **照抄原文，连主语一起抄。** 公告里的「质押比例」既可能指占公司总股本，也可能指占该股东所持
  股份，两者能差一个数量级。抄「控股股东所持股份的 12.3%」而不是「质押率 12.3%」，更不要自行
  换算成统一口径——换算需要该股东的持股数，而那个数你没有。
- **不进派生链。** 不把搜到的数字写进 `_store["pledge_stat"]`，不写进 §17 衍生指标，不作为
  Agent B/C 的定量输入。它的用途是让人在读报告时知道「这里要自己去看一眼公告」。
- **不改否决门。** `screener_core._check_hard_vetoes` 保持停用（返回 `(True, "")`），
  「股权质押比例」继续出现在运行报告的 `skipped_vetoes` 里。选股器是 200 只股票的批处理，
  WebSearch 是 Agent 侧单次调用，量级根本对不上——一个诚实的盲点比 200 个来源不明的数值安全。
- **缺失 ≠ 零。** 任何一栏都不要写 `0%`。

### Phase 3：分析与报告

等待 Step A 完成后启动。Step A0 / Step A1 是可选步骤，失败或跳过都不阻塞 Phase 3——
它们各自的降级形态（§14 显示「项目默认值」、§16 保留空占位）本身就是可读的结论。

**条件加载规则**：无。本项目已限定 A 股（`.SH`/`.SZ`），港股/美股路径随 Tushare 一并移除，
`validate_stock_code` 在入口就拒绝 `.HK`/`.US`，所以 Agent B 只走默认路径，不再按市场分支加载
`market_rules_*.md`。

**Agent B（定量）加载**：
- `{strategy_dir}/phase3_quantitative.md` — 穿透回报率计算
- `{strategy_dir}/references/judgment_examples_turtle.md` — 龟龟专属锚点（G系数、分配意愿、λ可靠性）
- `{strategy_dir}/references/factor_interface.md` — 参数传递 schema

```
# === Step 3.1: Agent B（数据校验 + 定量分析）===
# Pre-flight 已合并到 phase3_quantitative.md 的 Step 0
# Agent B 先做数据校验与口径锚定，然后直接执行 11 步穿透回报率计算
# 若 Step 0 裁决为 SUPPLEMENT_NEEDED → Agent B 输出补救请求后停止
#   协调器解析 SUPPLEMENT_REQUEST，启动 WebSearch 补充后重新运行 Agent B（最多1次）
# 若 Step 0 裁决为 ABORT → Agent B 输出原因后停止，协调器通知用户

Task(
  subagent_type = "general-purpose",
  prompt = """
  请阅读 {strategy_dir}/phase3_quantitative.md 中的完整指令（含 Step 0 数据校验）。
  同时加载 {strategy_dir}/references/judgment_examples_turtle.md 作为龟龟专属判断锚点参考。

  数据包文件：
    - {strategy_dir}/references/shared_tables.md（税率/门槛/公式）
    - {output_dir}/data_pack_market.md
    - {output_dir}/data_pack_report.md（若存在）
    - {output_dir}/data_pack_report_interim.md（若存在）

  将定量分析输出写入：{output_dir}/phase3_quantitative.md
  """,
  description = "Phase3 Agent B 数据校验+定量分析"
)

# 等待 Agent B 完成
# 检查 Agent B 输出中的 Step 0 裁决：
#   PROCEED → 正常完成，继续 Agent C
#   SUPPLEMENT_NEEDED → 解析补救请求，WebSearch 补充后重跑（最多1次）
#   ABORT → 通知用户，停止

# === Step 3.2: Agent C（估值 + 报告组装）===
Task(
  subagent_type = "general-purpose",
  prompt = """
  请阅读 {strategy_dir}/phase3_valuation.md 中的完整指令。

  输入文件：
    - {output_dir}/qualitative_report.md（定性分析报告，由 /business-analysis 生成）
    - {output_dir}/phase3_quantitative.md（Agent B 输出，含 Step 0 基础信息 + 定量分析）
    - {output_dir}/data_pack_market.md（§11 历史价格、§17 预计算值）

  定性参数提取：从 qualitative_report.md 末尾 "结构化参数" 表读取，
  按 {strategy_dir}/references/factor_interface.md 的值域映射规则转换。

  将最终报告写入：{output_dir}/{company}_{code}_分析报告.md
  """,
  description = "Phase3 Agent C 估值与报告"
)
```

### 当 data_pack_report.md 不存在时（无 PDF 附注）

```
# /business-analysis 未提取 PDF 附注（用户未提供 PDF 或 PDF 为扫描件）
# Phase 3 的 Agent B 自动处理缺失的 data_pack_report.md
# Agent B 使用降级方案：P2/P3/P4/P6/P13 附注数据不可用
```

---

## 数据时效性规则

**支付率等关键指标必须基于同币种数据计算**（股息总额与归母净利润均取报表币种），
不引入任何第三方衍生字段。A 股全部为人民币口径，所以币种不再是风险点；真正的风险点是**股本**：
数据源不提供分红基数股本，所以 §12 的「总分红」是 `每股现金分红 × 该期加权平均股数
（归母净利润 ÷ 基本每股收益）` 的**估算值**，而 §17.1 的分红率绕开它——两个每股数之比不需要股本。
凡引用总分红的地方都要带上「估算」二字。

### --refresh-market 时效控制

| data_pack_market.md 年龄 | 行为 |
|--------------------------|------|
| ≤ 7 天 | --refresh-market 模式：仅刷新 §1/§2/§11/§14 |
| > 7 天 | 自动降级为全量采集（可能有新季报发布） |

> 中报时效性、PDF 下载等均由 `/business-analysis` 负责。龟龟策略不再管理 PDF 流程。

---

## 阶段超时规则

| 阶段 | 最大执行时间 | 超时行为 |
|------|------------|---------|
| Step A 市场数据刷新 | 1分钟 | --refresh-market 仅4个section，极快 |
| Phase 3.1 Agent B（含Step 0） | 10分钟 | 已完成步骤保留 |
| Phase 3.2 Agent C | 5分钟 | 输出已有结论 |

超时后，协调器应立即推进下一阶段，不等待。总管线预计最大执行时间 ≤ 16分钟。

---

## 异常处理

| 异常情况 | 处理方式 |
|---------|---------|
| qualitative_report.md 不存在 | 停止，提示用户运行 /business-analysis |
| data_pack_market.md 不存在 | 停止，提示用户运行 /business-analysis |
| data_pack_report.md 不存在 | 继续（Agent B 降级方案：无附注数据，AUD/HLD/SEG/BUY 记「未获取」） |
| `HITHINK_FINANCE_API_KEY` 未配置或无效 | **硬失败**，停止并提示配置 Key。没有第三方降级源 |
| Step A --refresh-market 失败 | 检查 Python 环境和依赖（`bash init.sh`），提示安装 |
| Step A0 / Step A1 失败或搜不到 | 不阻塞。§14 显示「项目默认值」、§16 保留空占位，两者都是可读的结论 |
| Phase 3 context 接近上限 | 中间结果已持久化到文件（phase3_quantitative.md） |
| §13 warnings 非空 | Phase 3 读取 warnings 区块，影响分析策略 |

---

## 文件路径约定

每个标的的运行时输出放在独立文件夹中，避免多次分析互相覆盖。

**变量定义**：
- `{workspace}` = 项目根目录
- `{shared_dir}` = `{workspace}/shared`
- `{strategy_dir}` = `{workspace}/strategies/turtle`
- `{output_dir}` = `{workspace}/output/{代码}_{公司}`（如 `output/600887_伊利股份`、`output/000858_五粮液`）

```
{workspace}/
├── shared/                                     ← 通用模块（只读）
│   └── qualitative/                            ← 定性分析模块
│       ├── coordinator.md                      ← 定性模块独立入口（/business-analysis）
│       ├── qualitative_assessment.md           ← 6维度定性分析
│       ├── data_collection.md                  ← 轻量级 WebSearch 指令
│       ├── agents/                             ← 审校 agent（洁净室复核/数值核对/文风）
│       ├── templates/dashboard.html            ← 定性看板模板
│       ├── legacy/                             ← v1 副本与 narrative 变体，不被加载
│       └── references/
│           ├── output_schema.md                ← 结构化参数输出 schema
│           ├── judgment_examples.md            ← 通用判断锚点
│           ├── framework_guide.md              ← 框架说明
│           ├── framework_scope.md              ← 适用边界
│           ├── industry_metrics_lookup.md      ← 行业指标查表
│           ├── writing_style_rules.md          ← 文风规则
│           └── market_rules_hk.md / _us.md     ← 已失效：本项目限定 A 股，不再加载
├── strategies/turtle/                          ← 龟龟策略（只读）
│   ├── coordinator.md                          ← 本文件（调度逻辑）
│   ├── phase2_PDF解析.md                        ← PDF 附注提取格式规范（BA Step 1C 引用）
│   ├── phase3_quantitative.md                  ← Step 3.1 Agent B（含 Step 0 数据校验 + 定量分析）
│   ├── phase3_valuation.md                     ← Step 3.2 Agent C 估值+报告
│   ├── legacy/                                 ← 已停用的 v1 副本，仅作对照，不被加载
│   │   ├── phase1_数据采集.md
│   │   └── phase3_preflight.md
│   └── references/
│       ├── shared_tables.md                    ← 税率/门槛/公式（龟龟专属）
│       ├── factor_interface.md                 ← 因子间参数传递 schema
│       └── judgment_examples_turtle.md         ← G系数/分配意愿/λ锚点（龟龟专属）
├── scripts/                                    ← 预处理脚本（只读）
│   ├── tushare_collector.py                    ← 数据采集入口（沿用旧名，支持 --refresh-market）
│   ├── tushare_modules/                        ← 采集脚本的章节实现
│   │   ├── infrastructure.py                   ← 缓存/重试/单位标签
│   │   ├── financials.py                       ← §3–§6 三大报表
│   │   ├── other_data.py                       ← §7/§9/§14/§15/§16
│   │   ├── derived_metrics.py                  ← §17 衍生指标
│   │   └── assembly.py                         ← 拼装 + §13 warnings + --refresh-market
│   ├── fuyao/                                  ← 同花顺金融数据适配层（替代 tushare SDK）
│   │   ├── provider.py                         ← safe_call 单一 seam
│   │   ├── client.py / errors.py               ← HTTP 与错误分类
│   │   ├── mapping.py / adapters.py            ← 路径与字段映射、Tushare 形状还原
│   │   └── convert.py / derive.py              ← 单位换算、缺口派生（如 total_mv）
│   ├── fuyao_selfcheck.py                      ← 联调自检（真实 API，本机运行）
│   ├── screener_core.py / screener_config.py   ← 两级选股器
│   ├── valuation_engine.py                     ← 估值计算
│   ├── pdf_preprocessor.py                     ← PDF 预处理脚本（BA 扫描件 fallback 用）
│   ├── download_report.py                      ← 年报 PDF 下载
│   ├── quality_control.py / report_consistency.py / report_to_html.py
│   └── config.py                               ← API Key 管理（HITHINK_FINANCE_API_KEY）+ Rf 配置
├── requirements.txt                            ← Python 依赖（在项目根目录，不在 scripts/）
├── init.sh / init.bat                          ← 建 .venv 并安装依赖
└── output/                                     ← 运行时输出（按标的隔离）
    └── {code}_{company}/
        ├── qualitative_report.md               ← 前置条件：/business-analysis 输出（只读）
        ├── data_pack_market.md                 ← /business-analysis 输出 → Step A 刷新市场数据
        ├── data_pack_report.md                 ← /business-analysis Step 1C 输出（可选，PDF 附注）
        ├── phase3_quantitative.md              ← Agent B 输出（含 Step 0 数据校验 + 定量分析）
        └── {company}_{code}_分析报告.md          ← 最终报告
```

**协调器职责**：在 Phase 1 启动前，创建 `{output_dir}` 目录：
```bash
mkdir -p {workspace}/output/{code}_{company}
```

---

## 数据约定

### 金额单位转换

所有阶段的金额统一为 **百万元**。三大报表的每个科目在两侧都是**元**，直接透传；只有六个字段
需要还原成 Tushare 口径（`fuyao/mapping.py::UNIT_FACTORS`）：`vol` 股→手、`amount` 元→千元、
`total_mv`/`circ_mv` 元→万元、`total_share`/`float_share` 股→万股。章节代码只做
「Tushare 口径 → 百万元」这一步。

| 原始单位 | 转换方法 | 示例 |
|---------|---------|------|
| 元 | ÷ 1,000,000 | 96,886,000,000 元 → 96,886.00 百万元 |
| 千元 | ÷ 1,000 | 96,886,000 千元 → 96,886.00 百万元 |
| 万元 | ÷ 100 | 9,688,600 万元 → 96,886.00 百万元 |
| 亿元 | × 100 | 968.86 亿元 → 96,886.00 百万元 |

显示格式：使用千位逗号分隔（如 96,886.00），百分比保留2位小数。

### 缺失值约定

`—` / 「数据缺失」/「未获取」表示**未知**，`0` 表示**确实为零**，两者不可互换。
下游任何一步都不得把前者当成后者：没有审计意见不等于标准无保留意见，
没有回购记录不等于回购金额 0，查不到质押不等于质押比例 0%。

---

*龟龟投资策略 v2.0 | 协调器 | Coordinator*
