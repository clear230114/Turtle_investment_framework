# Tushare → fuyao（同花顺金融数据 API）数据源替换方案

> 依据：`Financial-API-main/docs/api/*.md`（该目录是唯一上游 REST 契约来源）。
> 结论建立在文档明文字段之上，凡属推导的都标注「派生」，凡属缺失的都标注「降级」。
> 本项目替换后**只支持 A 股**（沪深，京市见 §7）。

## 0. 结论先说

可以替换，但**不是 1:1**。三处事实决定了方案形态：

1. **接入点极窄。** 全项目 11k 行脚本对 Tushare 的依赖只穿过两个同签名方法：
   `tushare_collector.TushareClient._safe_call` 与 `screener_core.TushareScreener._safe_call`，
   签名同为 `(api_name: str, **kwargs) -> pd.DataFrame`。因此只要新写一个 provider 返回
   **Tushare 形状（列名/单位/`YYYYMMDD` 字符串日期/end_date 降序）** 的 DataFrame，
   `valuation_engine.py`、`assembly.py`、`derived_metrics.py` 一行都不用改。

2. **财务字段大幅缩编。** 现在项目向 Tushare 请求三表共 **95** 个字段，fuyao 三表合计只有
   **27** 个（含 8 个元信息列），真正的报表行项目只有 **24** 个，且资产负债表只有 **7** 项。

3. **有 6 类能力 fuyao 完全没有**：审计意见、股权质押、回购、十大股东、主营构成、国债收益率曲线；
   外加母公司报表（`report_type=6`）与「有息负债」相关的全部资产负债表明细。
   这些不是接法问题，是数据面没有 —— 必须降级为显式缺失，不能补零、不能编造。
   **但这 6 项的可补性并不相同**，方案按可信度分成三条路（详见 §7）：
   国债收益率是一个全局标量，由协调器 Step A0 检索后经 `.env` 注入；
   审计意见 / 十大股东 / 主营构成 / 回购四项走年报 PDF，有页码可溯源；
   股权质押既无接口也无标准附注，只能给出带来源URL的**检索线索**，永远不产生数值。

4. **母公司报表与有息负债明细无替代路径。** 前者 fuyao 只有合并口径，后者所需的
   短期借款/长期借款/应付债券等科目不在那 24 个行项目里。这两项不在上述三条路里——
   它们既不是全局标量、年报正文里也没有可机器提取的固定位置，属于**接受损失**。

**替换已落地。** `tushare` / `yfinance` 依赖已移除，港股/美股路径已删除，
测试基线 **1054 通过 / 17 跳过**（24+ 个测试文件）。要在本机跑起来直接看 **§9 本机部署**（6 步，
每步一个通过标志），字段级细节在 §4，代价清单与三条补数路线在 §7。

## 1. 协议层

| 项 | 值 |
| --- | --- |
| Base URL | `https://fuyao.aicubes.cn` |
| 方法 | 全部 `GET` |
| 认证 | 请求头 `X-api-key: <API_KEY>` |
| 凭据来源 | 用户级环境变量 `HITHINK_FINANCE_API_KEY`（统一凭据，禁止入库/入日志/入产物） |
| 成功判据 | HTTP 200 **且** `body.code == 0` |
| 包裹 | `{code, message, request_id, data}` |
| 代码格式 | `thscode` 必带后缀：`600519.SH` / `000001.SZ` / `430139.BJ` / `.TI`（板块） |
| 时间参数 | `start`/`end`/`date_ms` 为**毫秒** Unix 时间戳；`from`/`to`/`date` 为 `YYYY-MM-DD` 字符串。二者不可互换 |
| 空值 | `null` = 该期未披露，**禁止补零** |

错误码与重试策略（`docs/api/README.md`）：

| code | 含义 | 重试 |
| --- | --- | --- |
| 0 | 成功 | — |
| 1001/1002/1003/1004 | 缺参/格式错/越界/参数冲突 | **禁止重试**，是调用方 bug |
| 2001/2003 | 未认证 / 无权限或 key 无效 | **禁止重试** |
| 3001/3002/3004 | 未知标的 / 数据未就绪 / 该类型不支持 | 禁止重试，按缺失处理 |
| 4001 | 限流 | 指数退避，≤3 次 |
| 5001/5002/5003 | 服务端/上游错误 | 指数退避，≤3 次 |
| 网络异常 | — | 指数退避，≤3 次 |

客户端限流：官方参考实现（`python/marketdb/providers/rest.py`）用
`min_interval_seconds = 0.2`（≈5 QPS）+ `backoff 1.5s × attempt` + ±20% jitter + 读 `Retry-After`。
本项目沿用同一组参数。

## 2. A 股可用端点清单

fuyao 共 59 个端点，其中基金 28 个、指数 4 个、特色数据 11 个。与本项目相关的 A 股端点：

| 端点 | 能力 | 本项目用途 |
| --- | --- | --- |
| `GET /api/meta/tickers/search` | 名称/代码消歧 | 校验代码、取中文名 |
| `GET /api/meta/tickers/list` | 代码表（分页 ≤10000） | 筛选器全市场股票池 |
| `GET /api/a-share/prices/snapshot` | 最新行情（批量或全市场分页） | 当前价、昨收 |
| `GET /api/a-share/prices/historical` | 单只历史日 K，**仅 `1d`**，窗口 ≤10 年，支持 `adjust=none/forward/backward` | 日线、周线（本地重采样） |
| `GET /api/a-share/corporate-actions/adjustment-factors` | 分红/送股事件流 | 分红序列 |
| `GET /api/a-share/financials/income-statements` | 利润表多期 | §利润表 |
| `GET /api/a-share/financials/balance-sheets` | 资产负债表多期 | §资产负债表 |
| `GET /api/a-share/financials/cash-flow-statements` | 现金流量表多期 | §现金流 |
| `GET /api/a-share/financials/indicators` | 五类财务指标，**单报告期** | §财务指标 |
| `GET /api/a-share/valuations/snapshot` | PE_TTM/PE_MRQ/PB_MRQ/PS_TTM/PCF_TTM，批量 ≤100 | 估值倍数 |
| `GET /api/a-share/calendar/trading-days` | 交易日历，**窗口固定近一年，无入参** | 最新交易日 |
| `GET /api/a-share/auction/snapshot` | 集合竞价快照，含 `float_market_cap`（流通市值） | 市值交叉校验（见 §6） |
| `GET /api/a-share-index/catalog/ths-index-list` | 同花顺行业/概念指数目录 | 行业分类（反向映射） |
| `GET /api/a-share-index/constituents/ths-stock-list` | 指数/板块成分股 | 行业分类（反向映射） |
| `GET /api/dump/market-dumps/daily-k/download-url` | 全市场 10 年日 K Parquet（~945 万行，S3 预签名 URL，5 分钟有效） | 筛选器批量行情 |
| `GET /api/dump/market-dumps/adjustment-factors/download-url` | 全市场复权事件 Parquet（~5.2 万行） | 批量分红 |

**能力边界（文档明文）**：覆盖 A 股（沪深京）、A 股指数/板块、公募基金。
**不覆盖**：分钟 K、tick、Level-2、**港股**、**美股**、期货、期权。
财务指标端点不返回行业均值、评分、排名。

> 港股 / 美股彻底没有 → 与「只做 A 股」的决定一致，`_is_hk` / `_is_us` 分支及其 yfinance 兜底一并移除（详见 §7.3）。

## 3. Tushare api_name → fuyao 端点路由

项目实际调用的 A 股 `api_name` 共 15 个（港美股 12 个已移除）。逐个定性：

| Tushare api_name | fuyao 路由 | 完整度 |
| --- | --- | --- |
| `stock_basic` | `meta/tickers/list` + 指数成分反查行业 | 🟡 部分 |
| `daily_basic` | `valuations/snapshot` + `prices/snapshot` + 派生 | 🟡 部分 |
| `daily` | `prices/historical`（`interval=1d`） | 🟢 完整 |
| `weekly` | `prices/historical` → 本地按周重采样 | 🟢 完整（派生） |
| `income` | `financials/income-statements` | 🟡 13/23 行项目 |
| `balancesheet` | `financials/balance-sheets` | 🔴 7/34 行项目 |
| `cashflow` | `financials/cash-flow-statements` | 🟡 5/13 行项目 |
| `fina_indicator` | `financials/indicators`（逐期请求） | 🟡 10/19 字段 |
| `dividend` | `corporate-actions/adjustment-factors` | 🟡 缺 `base_share`/`end_date` |
| `trade_cal` | `calendar/trading-days` | 🟡 仅近一年 |
| `fina_mainbz` | — | 🔴 无 |
| `top10_holders` | — | 🔴 无 |
| `fina_audit` | — | 🔴 无 |
| `pledge_stat` | — | 🔴 无 |
| `repurchase` | — | 🔴 无 |
| `yc_cb` | — | 🔴 无（改为配置常量） |

## 4. 字段映射表

### 4.1 利润表 `income`

fuyao `item[]` 21 字段，其中报表行项目 13 个。

| Tushare 列 | fuyao 字段 | 说明 |
| --- | --- | --- |
| `ts_code` | `thscode` | 直传 |
| `end_date` | `period_end_ms` | ms → `YYYYMMDD` 字符串（Asia/Shanghai） |
| `report_type` | — | 恒填 `"1"`（合并报表）；`"6"` 母公司**不可得** |
| `revenue` | `operating_income` | 营业收入 |
| `oper_cost` | `operating_costs` | 营业成本 |
| `operate_profit` | `operating_profit` | 营业利润 |
| `total_profit` | `profit_total` | 利润总额 |
| `income_tax` | `income_tax_expense` | 所得税费用 |
| `n_income` | `net_profit` | 净利润 |
| `n_income_attr_p` | `parent_holder_net_profit` | 归母净利润 |
| `sell_exp` | `sales_fee` | 销售费用 |
| `admin_exp` | `manage_fee` | 管理费用 |
| `rd_exp` | `research_and_development_expenses` | 研发费用 |
| `basic_eps` | `basic_eps` | 基本每股收益 |
| `minority_gain` | **派生** | `net_profit - parent_holder_net_profit` |
| `finance_exp` | ⚠️ `interest_expenses` | **口径不同**，见下 |
| `biz_tax_surch` | — | 缺失 |
| `assets_impair_loss` | — | 缺失 |
| `credit_impair_loss` | — | 缺失 |
| `fv_value_chg_gain` | — | 缺失 |
| `invest_income` | — | 缺失 |
| `asset_disp_income` | — | 缺失 |
| `non_oper_income` / `non_oper_exp` | — | 缺失 |
| `oth_income` | — | 缺失（筛选器 Tier2 用） |
| `diluted_eps` / `dt_eps` | — | 缺失 |

> ⚠️ **`interest_expenses` ≠ `fin_exp`。** 财务费用 = 利息支出 − 利息收入 + 汇兑损益 + 手续费。
> `valuation_engine` 用 `finance_exp / 平均有息负债` 估债务成本 Kd，用利息支出代入会**高估** Kd
> （利息收入未抵扣）。加上有息负债本身已缺失（§4.2），该 Kd 路径整体降级，改用配置常量。
> 因此本方案**不**把 `interest_expenses` 映射成 `finance_exp`，而是另立 `interest_exp` 列并
> 让下游走缺失分支 —— 用错口径的数比没有数更危险。

fuyao 独有、Tushare 无对应：`operating_expenses`（营业支出，金融业口径）、`operating_costs` 已用。

### 4.2 资产负债表 `balancesheet` —— 缺口最严重

fuyao `item[]` 15 字段，报表行项目只有 **7** 个。

| Tushare 列 | fuyao 字段 | 说明 |
| --- | --- | --- |
| `money_cap` | `cash` | 货币资金 |
| `accounts_receiv` | `accounts_receivable` | 应收账款 |
| `total_cur_assets` | `total_current_assets` | 流动资产合计 |
| `total_assets` | `assets_total` | 资产总计 |
| `total_liab` | `total_debt` | 负债合计 |
| `total_hldr_eqy_exc_min_int` | ⚠️ `holder_equity_total` | **口径不同**：所有者权益**合计**含少数股东权益，Tushare 该列是**扣除**少数股东权益的归母权益 |
| （无对应） | `non_current_nets_total` | 非流动资产净值合计 |

**缺失的 27 项**，按对下游的破坏程度排序：

| 缺失字段 | 破坏了什么 |
| --- | --- |
| `st_borr`, `lt_borr`, `bond_payable`, `non_cur_liab_due_1y` | **有息负债 → 净负债 → EV → DCF 桥、Kd**。筛选器 Tier2 杠杆项、`valuation_engine` 全部依赖 |
| `goodwill` | §13 高商誉预警 |
| `total_cur_liab` | 自算流动比率（改用指标端点 `current_ratio`） |
| `minority_int` | 归母权益还原、少数股东占比 |
| `inventories` | 存货、存货周转（改用指标端点 `inventory_turnover_ratio`） |
| `fix_assets`, `cip`, `intang_assets` | 资本结构描述、重资产判断 |
| `trad_asset` | 交易性金融资产（现金等价物口径） |
| `defer_tax_assets`, `defer_tax_liab` | 递延税 |
| `notes_receiv`, `oth_receiv`, `oth_cur_assets`, `lt_eqt_invest` | 资产明细 |
| `notes_payable`, `acct_payable`, `contract_liab`, `adv_receipts`, `payroll_payable`, `taxes_payable`, `oth_payable`, `oth_cur_liab`, `lt_payable`, `lease_liab`, `provisions`, `defer_inc_non_cur_liab` | 负债明细、经营性占款分析 |

> **这一条是整个替换里最贵的代价。** 「有息负债」在 A 股基本面框架里是核心量，
> fuyao 的资产负债表拿不到任何一项有息负债明细，也没有汇总口径。
> 只能退到指标端点的 `assets_debt_ratio`（资产负债率）和 `long_term_debt_equity_ratio`
> （长期负债权益比）、`earned_interest_multiple`（利息保障倍数）做**定性**杠杆判断。
> 净负债、EV、EV/EBITDA、DCF 的净负债桥**不可计算** → 显式降级。

### 4.3 现金流量表 `cashflow`

fuyao `item[]` 14 字段，报表行项目 6 个。

| Tushare 列 | fuyao 字段 |
| --- | --- |
| `n_cashflow_act` | `act_cash_flow_net` |
| `n_cashflow_inv_act` | `invest_cash_flow_net` |
| `n_cash_flows_fnc_act` | `financing_cash_flow_net` |
| `c_pay_acq_const_fiolta` | `pay_fixed_assets_etc_cash` |
| `c_pay_dist_dpcp_int_exp` | `pay_dividends_profits_interest_cash` |
| （无对应） | `cash_equivalents_net_addition` |

缺失：`depr_fa_coga_dpba`（折旧）、`amort_intang_assets`（无形摊销）、
`lt_amort_deferred_exp`（长期待摊摊销）、`c_pay_to_staff`、`c_paid_for_taxes`、
`n_recp_disp_fiolta`、`receiv_tax_refund`、`c_recp_return_invest`。

> 折旧摊销三项缺失 → **EBITDA 与 FCFF 无法自算**，且指标端点也不提供 EBITDA。
> 自由现金流退化为 `FCF = 经营现金流净额 − 购建固定资产等支付的现金`（这两项都在），
> 这是可接受的常用近似，需在产物里标注口径。

### 4.4 财务指标 `fina_indicator`

`GET /api/a-share/financials/indicators?thscode=&report=YYYY-[1-4]`（`1`=一季报 `2`=中报 `3`=三季报 `4`=年报）。

两个必须注意的形状差异：

1. **`abilities` 是数组不是对象**，固定 5 个元素、固定顺序 `growth / profitability / solvency / operation / cash-flow`，
   每个元素为 `{ability, indicators: [{index_id, value}]}`。必须 `for ab in abilities: if ab["ability"] == ...` 遍历，
   **不能** `abilities["growth"]`。
2. **一次请求只出一个报告期。** Tushare `fina_indicator` 一次返回整条多期序列；
   fuyao 要按报告期逐个请求。取 5 年年报 = 5 次请求，5 年全季 = 20 次请求。
   → provider 内部循环 + 合并成多期 DataFrame，并按 `end_date` 降序，对齐原契约。
3. `value` 是**字符串或 null**，需转 float；`null` 保持 `None`，不补零。

已确认存在的 `index_id`（来自官方示例 `examples/inspirations/02-financial-health/example.html`）：

| ability | index_id | Tushare 对应列 |
| --- | --- | --- |
| growth | `calculate_operating_income_yoy_growth_ratio` | `revenue_yoy` |
| growth | `calculate_operating_profit_yoy_growth_ratio` | （新增，无对应） |
| growth | `calculate_parent_holder_net_profit_yoy_growth_ratio` | `netprofit_yoy` |
| growth | `total_assets_growth_ratio` | （新增） |
| profitability | `index_weighted_avg_roe` | `roe_waa` |
| profitability | `index_deduct_weighted_avg_roe` | （扣非加权 ROE，用于派生 `profit_dedt`） |
| profitability | `sale_gross_margin` | `grossprofit_margin` |
| profitability | `sale_net_interest_ratio` | `netprofit_margin` |
| profitability | `total_assets_net_ratio` | ≈ ROA |
| solvency | `assets_debt_ratio` | `debt_to_assets` |
| solvency | `current_ratio` | `current_ratio` |
| solvency | `quick_ratio` | `quick_ratio` |
| solvency | `cash_ratio` | （新增） |
| solvency | `earned_interest_multiple` | （利息保障倍数，替代部分杠杆判断） |
| solvency | `long_term_debt_equity_ratio` | （长期负债权益比） |
| operation | `total_assets_turnover_ratio` | `assets_turn` |
| operation | `current_assets_turnover_ratio` | （新增） |
| operation | `inventory_turnover_ratio` | （替代自算存货周转） |
| operation | `receive_account_turnover_ratio` | （新增） |
| cash-flow | `net_profit_cash_content` | （净利润现金含量） |
| cash-flow | `operating_cash_flow_net_divide_income` | （经营现金流/营收） |
| cash-flow | `cash_meet_invest_ratio` | （现金满足投资比率） |
| cash-flow | `cash_operating_index` | （现金营运指数） |

Tushare `fina_indicator` 中**无对应**的：`roe`（非加权）、`rd_exp`、`ocfps`、`bps`、
`profit_dedt`、`ebitda`、`fcff`、`netdebt`、`interestdebt`。其中 `ocfps` / `bps` / `profit_dedt` 可派生（§6），
`ebitda` / `fcff` / `netdebt` / `interestdebt` **不可得** → 降级。

> ⚠️ `index_id` 清单来自官方示例页而非契约文档，文档未给出完整字典。
> provider 必须按 `index_id` **软匹配**：命中就用，未命中留 `None`，
> 且遇到未知 `index_id` 时记录一次 WARN，不得抛错 —— 上游随时可能增删指标。

### 4.5 行情、分红、日历、代码表

| Tushare 列 | fuyao 来源 | 换算 |
| --- | --- | --- |
| `daily.trade_date` | `prices/historical.date_ms` | ms → `YYYYMMDD` |
| `daily.open/high/low/close` | `open_price/high_price/low_price/close_price` | 直传（元） |
| `daily.vol` | `volume`（**股**） | Tushare `vol` 单位是**手** → `volume / 100` |
| `daily.amount` | `turnover`（元） | Tushare `amount` 单位是**千元** → `turnover / 1000` |
| `weekly.*` | 日 K 本地重采样 | 按 ISO 周取 last close / first open / max high / min low / sum vol |
| `dividend.cash_div_tax` | `dividend_per_share`（每股税前） | 直传 |
| `dividend.stk_div` | `per_share_bonus` | 直传 |
| `dividend.ex_date` | `ex_date_ms` | ms → `YYYYMMDD` |
| `dividend.end_date` | **启发式派生** | 由 `ex_date` 反推所属报告期（见 §6.4） |
| `dividend.base_share` | — | 缺失 → 派息率改走 DPS/EPS 口径，分红总额降为估算（§6.4） |
| `dividend.record_date` | — | 缺失 → §6 登记日恒为「—」（§6.4） |
| `trade_cal.cal_date` | `calendar/trading-days.date`（已是 `yyyyMMdd`） | 直传 |
| `trade_cal.is_open` | — | 返回的都是交易日 → 恒填 `1`；`start_date/end_date` 本地过滤 |
| `stock_basic.ts_code/name` | `meta/tickers/list.thscode/name` | 直传 |
| `stock_basic.industry` | 指数成分反查（§6.5） | 派生 |
| `stock_basic.area/market/list_date/fullname` | — | 缺失 |

## 5. 单位与格式契约（provider 必须逐条遵守）

下游代码对单位做了大量隐式假设，改错一个数就全错。provider 的职责是**把 fuyao 的单位还原成
Tushare 的单位**，而不是让下游适应新单位。

| 量 | Tushare 单位（下游假设） | fuyao 单位 | provider 换算 |
| --- | --- | --- | --- |
| 三表金额 | 元（原值） | 元（原值） | 直传。展示层 `format_number(divider=1e6)` 转百万元 |
| `daily_basic.total_mv` / `circ_mv` | **万元** | 无此字段 | 派生后 `/ 10000` 回填为万元（§6.1） |
| `daily_basic.total_share` / `float_share` | **万股** | 无此字段 | 派生后 `/ 10000` 回填为万股（§6.1） |
| `daily.vol` | **手** | `volume` 为股 | `/ 100` |
| `daily.amount` | **千元** | `turnover` 为元 | `/ 1000` |
| `dividend.base_share` | **万股** | 无 | 缺失 |
| 指标端点比率 | **百分数原值**（如 `15.0` = 15%） | 百分数原值（字符串） | `float()`，不再乘 100 |
| `pe_ttm` 亏损股 | **NaN**（不是负数） | 可能为 `null` **或负数** | ⚠️ 见下 |
| 日期 | 8 位 `YYYYMMDD` **字符串** | 毫秒时间戳 | `ms → Asia/Shanghai 日期 → strftime("%Y%m%d")` |
| 行序 | `end_date` **降序**（最新在前） | 三表已降序；K 线未声明；日历升序 | provider 统一强制降序 |

### 5.1 两个高危陷阱

**(1) `pe_ttm` 的 NaN 语义。** 筛选器靠 `pe_valid = df["pe_ttm"].notna()` 剔除亏损股。
Tushare 对亏损股给 NaN；fuyao 文档明说「负数可能反映亏损」且「不得自动补零、取绝对值」。
→ provider 必须把 **`pe_ttm <= 0` 转成 NaN**，否则亏损股会带着负 PE 通过估值筛选，
排序时排到最前面（负数最小）。这是会静默产出错误结论的那类 bug。

**(2) 日期切片是位置式的。** 下游从不解析日期，全靠 `df["end_date"].str[4:6] == "06"`、
`.str.endswith("1231")`、`.str[:4]` 判断报告期。provider 返回的必须是
**严格 8 字符零填充字符串**，不能是 `datetime`、不能是 `int`、不能带 `-`。
毫秒 → 日期必须按 **Asia/Shanghai** 转换：`period_end_ms` 是上海零点，
用 UTC 转会退到前一天（12-31 变 12-30，报告期识别全废）。

## 6. 派生量（有误差，必须在产物中标注）

### 6.1 总股本与总市值

fuyao 没有股本、没有市值。可用的自洽推导链：

```
total_share ≈ parent_holder_net_profit / basic_eps      # 归母净利 / 基本EPS = 加权平均股本
total_mv    = last_price × total_share
```

误差来源：`basic_eps` 用的是**加权平均股本**，与期末总股本在当期发生增发/回购时不等；
且 `basic_eps` 为 0 或 null 时链条断裂（亏损股 EPS 为负 → 取绝对值后仍可用）。

**交叉校验（沿用项目已有的双源校验模式）**：

```
total_mv_alt = pb_mrq × holder_equity_total             # 独立第二估计
```

两者相差 >20% 时记 WARN 并优先采用 EPS 链（PB 分母口径含少数股东权益，偏差更系统性）。
另有第三来源 `auction/snapshot.float_market_cap`（流通市值），仅当日有效，用于抽查。

> 所有由此派生的市值都必须在 `data_pack_market.md` 里标注「派生值，非上游直供」。
> 筛选器的市值门槛（`min_market_cap_yi`）建议**放宽 10%**以吸收派生误差。

### 6.2 BPS / OCFPS

```
bps   = holder_equity_total / total_share
ocfps = act_cash_flow_net  / total_share
```

依赖 §6.1 的 `total_share`，误差同源。

### 6.3 扣非净利润 `profit_dedt`

```
profit_dedt ≈ index_deduct_weighted_avg_roe / index_weighted_avg_roe × parent_holder_net_profit
```

两个 ROE 同分母（加权平均净资产），相除即扣非/归母净利之比。分母为 0 或 null 时置 `None`。

### 6.4 分红归属报告期与分红总额

事件流只有 `ex_date_ms`，没有报告期、没有 `base_share`。

- **报告期归属**：A 股年报分红除权日通常落在次年 5–8 月，中期分红落在当年 9–11 月。
  启发式：`ex_date` 月份 ≤ 8 → 归属上一年年报（`{year-1}1231`）；≥ 9 → 归属当年中报（`{year}0630`）。
  这是启发式，跨年多次分红的公司可能错配 → provider 在同一报告期出现多条时**累加 DPS**，
  并在返回的 DataFrame 上打 `_derived_end_date=True` 标记。
- **一条 = 一次除权事件，消费端必须累加而非覆盖**。这是本次替换里最容易写错的一处：
  中期＋末期派息的公司一年会出现两行，任何 `drop_duplicates(subset=["end_date"])`
  或"后一行覆盖前一行"的写法都会丢掉第二次派息，把 0.35 元报成 0.20 元。
  受影响并已改为累加的位置：`financials._group_dividends_by_period`（§6 渲染，
  并在年度标签上写「2024 (2次)」）、`infrastructure._get_payout_by_year`、
  `derived_metrics._compute_payout_crosscheck` 法1、`screener_core` 的因子2 M、
  `quality_control._dividends_by_year`（读年度标签时只取前四位数字，不能 `fullmatch`）。
- **派息率**：原公式 `cash_div × base_share × 10000 ÷ 归母净利润` 不可用，
  改为 **`DPS ÷ 基本EPS × 100`**。股本在分子分母里约掉了，所以这不是降级——
  它反而少了一次单位换算，也不再依赖 §6.1 的派生股本。
  `basic_eps` 缺失或 `≤ 0.01` 时返回 `None`（区别于 0：0 是"不分红"，`None` 是"数据缺失"）。
  在 `derive.payout_ratio` 一处实现，§17.1 与 §17.10 法1/法3 共用。
- **§17.10 三重校验退化为双重**：法3 原本是"金额口径"，现在与法1 同为每股口径，
  两行数值必然相同。三行仍保留（Phase-3 prompt 与 `factor_interface.md` 按
  法1/法2/法3 编写），但法3 的作用已改为**证明 §17.10 与 §17.1 不会静默分歧**——
  两者不等即报告自相矛盾，代码会发 warning。唯一独立对照是
  每股口径（法1/法3）vs 法2（`c_pay_dist_dpcp_int_exp ÷ 归母净利润`，含利息与
  少数股东股利，系上界）。`max_dev` 取两两最大值，冗余对的 0 偏差不会成为最大值，
  所以推荐逻辑不受影响。
- **分红总额**：仍只能估算，`DPS × total_share`（派生股本，误差同 §6.1）。
  单独渲染 §6 而 §3 利润表未取到时，总额列输出「—」而不是编一个数。
- **登记日永久为「—」**：事件流没有 `record_date`。注意 `ensure_columns` 用 `pd.NA`
  补缺列，而 `bool(pd.NA)` 会抛 `TypeError: boolean value of NA is ambiguous`，
  所以 `str(value or "—")` 会**整节崩溃**；float `nan` 又是 truthy，同样写法会打印字面
  `"nan"`。统一走 `financials._date_cell`。

### 6.5 行业分类

`meta/tickers/list` 不返回行业。可用 `a-share-index/catalog/ths-index-list?tag=cn_industry`
拿到同花顺行业指数列表，再对每个行业指数调 `constituents/ths-stock-list` 建立
`ticker → 行业名` 反向表。约 90 个行业指数 = 90 次请求，**结果落盘长缓存（默认 30 天）**，
不进对话上下文。首次构建耗时约 30 秒（5 QPS 限流下）。

## 7. 降级清单 —— 替换的实际代价

### 7.1 逐节影响（A 股 `data_pack_market.md`）

| 节 | 状态 | 说明 |
| --- | --- | --- |
| §1 基本信息 | 🟡 降级 | 行业改为指数成分反查（§6.5）；`area`/`market`/`list_date`/`fullname` **缺失** |
| §2 市场行情 | 🟡 降级 | 总市值/总股本**派生**；`turnover_rate`（换手率）、`dv_ttm`（股息率 TTM）**缺失**（股息率可由 §6.4 的 DPS 与现价自算） |
| §3 合并利润表 | 🟡 降级 | 13/23 行项目；税金及附加、投资收益、营业外收支、资产/信用减值、公允价值变动、稀释 EPS **缺失** |
| §3P 母公司利润表 | 🔴 **移除** | `report_type=6` 无对应 |
| §4 合并资产负债表 | 🔴 **重度降级** | 7/34 行项目；**有息负债明细全无** |
| §4P 母公司资产负债表 | 🔴 **移除** | 同 §3P |
| §5 现金流量表 | 🟡 降级 | 5/13 行项目；折旧与摊销三项**缺失** → EBITDA/FCFF 不可算 |
| §6 分红历史 | 🟡 降级 | 报告期为启发式归属；分红总额派生；登记日恒为「—」；`div_proc`（进度）恒为「实施」 |
| §7 股东与治理 | 🟠 转 PDF | 无十大股东端点、无审计意见端点 → 两者都由年报 PDF 的 HLD / AUD 章节补齐；无 PDF 时写「未获取」，**不得默认标准无保留意见** |
| §9 主营业务构成 | 🟠 转 PDF | 无主营构成端点 → 年报 SEG 章节（分行业/分产品/分地区） |
| §11 十年周线行情 | 🟢 完整 | 日 K 本地重采样，无损 |
| §12 关键财务指标 | 🟡 换血 | 丢 9 个（含 EBITDA/FCFF/净负债/有息负债），新增 13 个（现金流质量、周转、利息保障） |
| §13 风险预警 | 🟡 降级 | 资产负债率预警**保留**；商誉预警失效；审计意见预警从「接口判定」改为「PDF AUD 章节判定」，无 PDF 则该预警不产出（不是判定为无风险） |
| §14 无风险利率 | 🟠 转检索 | 无国债收益率端点 → 协调器 Step A0 检索后写 `FUYAO_RISK_FREE_RATE`（+ `_SOURCE` / `_ASOF` 留痕）；未配置时用 `config.DEFAULT_RISK_FREE_RATE = 2.0` 并在表中标注「项目默认值」。`valuation_engine` 另有一个 `rf_default = 2.5`，仅当 `_store["risk_free_rate"]` 为空时才生效——正常流程下不会 |
| §15 股票回购 | 🟠 转 PDF | 无回购端点 → 年报 BUY 章节（已回购股份的用途）；用途关系到 §17.2 的 `O_mm` 只计注销型 |
| §16 股权质押 | 🔴 **仅线索** | 无质押端点，年报也无固定附注位置 → 只给带来源URL与检索日期的检索线索表，**永不产生数值**，不进 §17，不作否决门输入 |

**1 个节仅线索，2 个节整体移除（§3P/§4P 母公司报表），4 个节转 PDF，1 个节转检索，7 个降级，1 个无损。**

「转 PDF」和「移除」的区别是可信度而非工作量：PDF 章节有页码可溯源，抄下来的数字能被复核；
母公司报表和有息负债明细连原文都没有固定位置，属于接受损失。三条补数路线的分工见 §7.4。

关于 §11 的「无损」要补一句：fuyao 的历史行情支持前/后复权，但默认取
**不复权**（`FUYAO_PRICE_ADJUST` 未设时等价于 `none`），与 Tushare `daily` 的默认
口径一致，所以「无损」指的是替换前后一致，不是指口径最优。十年周线做长期
收益率分析时前复权更合适（`FUYAO_PRICE_ADJUST=qfq`），但那是行为变更，
因此设为可选而非默认；切换后必须清行情缓存，否则新旧口径会混在同一个缓存目录里。

### 7.2 筛选器（`screener_core.py`）影响

Tier 1 全市场初筛依赖 `stock_basic` + `daily_basic`（单日横截面 5000+ 行）。
fuyao 没有单日全市场 `daily_basic`，替代路径两条：

- **市值/PE/PB 门槛**：`meta/tickers/list` 取代码表（分页），
  `valuations/snapshot` 按 100 只一批取估值（5000 只 = 50 次请求），
  `prices/snapshot` 全市场分页取现价，市值按 §6.1 派生。
  首次全量约 **110 次请求 / 约 25 秒**（5 QPS），结果落盘缓存。
- **`dv_ttm`（股息率）门槛**：全市场横截面**不可得** → 门槛下移到 Tier 2，
  用 `dividend` 端点逐只重算（见下表），不是关闭。
- **`turnover_rate`（换手率）门槛**：**不可得** → 关闭。

实际落地后 Tier 1 的四处改动，都属于「宁可换口径、不可填零」：

| 改动 | 原因 | 为什么不填零 |
| --- | --- | --- |
| 市值门槛改用 **`circ_mv`（流通市值）** 而非 `total_mv` | 全市场快照没有股本，`total_mv` 在横截面上派生不出来（`adapt_daily_basic` 有说明）。`circ_mv` 来自集合竞价的 `float_market_cap`，是唯一独立来源的市值 | 口径变了要显式说明：同一只股票流通市值小于总市值，门槛数值的含义随之改变 |
| **换手率门槛移除** | 需要自由流通股本，无源 | — |
| **股息率门槛下移到 Tier 2** (`_check_dividend`) | Tier 1 拿不到 `dv_ttm`，但 Tier 2 每只一次 `dividend` 调用负担得起；用近 12 个月 `cash_div_tax`（每股、税前，与 Tushare `dv_ttm` 同口径）之和 ÷ 现价 × 100 现算 | 门槛不是删掉而是**搬家**；当成 0 分会把所有股票同等惩罚，等于改了排序基准 |
| Tier 1 打分的 `dv_weight` **按比例重分配**到 PE/PB 两项 | 同上，该项无输入 | 乘 0 会把每只股票的分数一起压低、改变入选名单；重新归一化后排序仍是配置里 3:3 的纯 PE/PB 权衡 |

Tier 2 逐只深筛中，`pledge_stat`、`fina_audit`、`yc_cb` 三项数据源消失。
两条硬否决（**股权质押比例**、**审计意见**）因此不可评估：
`_check_hard_vetoes` 退化为恒真，并把跳过的项记在 `skipped_vetoes` 里，
**由运行报告显式声明「这两条否决未执行」** —— 静默放行会让筛选结果看起来
比实际更干净。同理，对应打分项从权重里剔除而不是记 0 分。

还有一处口径需要知道：`_check_dividend` 的窗口名义上是「近 12 个月」，
但当窗口内一笔都没有时，它会**回落到最新一个有分红的报告期**——
理由是「按上一年年报派过息的公司不等于停止分红，只是还没到公告时点」。
代价是这个 `dv_ttm` 在年报公告前后并不严格等于滚动 12 个月，
用它做绝对水平的比较要留意；做门槛（是否派息）没有问题。

无风险利率（`FUYAO_RISK_FREE_RATE`）同时进入 Factor-2 的折现与 §17.11 的门槛
`II = max(3.5, Rf + 2)`。不配置就是 2.0% 的假设值，选股器与单股报告会一起偏，
所以部署清单（§9.4）把它列为必做项而非可选项。

### 7.3 港股 / 美股

fuyao 明文不覆盖港股、美股。按「只做 A 股」的决定：
`_is_hk` / `_is_us` 分支、`HK_*_MAP` / `US_*_MAP`、`yfinance_integration.py` 全部移除，
`validate_stock_code` 只接受 `.SH` / `.SZ`（`.BJ` 见下），`requirements.txt` 去掉 `yfinance`。

`.BJ`（北交所）：fuyao 的 `meta`、`valuations`、`auction` 明文接受 `.BJ`，
`tickers/list` 默认 `exchange=SH,SZ` 不含 BJ 需显式传。本方案**默认不启用 `.BJ`**
（与既有 A 股框架的涨跌幅/流动性假设不一致），但保留一个开关 `FUYAO_ENABLE_BJ=1`。

### 7.4 三条补数路线（WebSearch / PDF 的分工）

六个缺口不是同一种缺口，所以补法也不同。把它们混成一句「用 WebSearch 补上」是这套方案里
最容易出错的地方——因为三条路线的**可信度不同**，而报告的读者只能通过我们标注的来源来判断。

| 路线 | 覆盖的缺口 | 执行者 | 每轮成本 | 可信度 |
| --- | --- | --- | --- | --- |
| ① 自动检索一次 | §14 无风险利率 | 协调器 Step A0 → `.env` | 1 次 WebSearch | 有来源+日期，可复核 |
| ② 年报 PDF 原文 | §7 AUD、§7 HLD、§9 SEG、§15 BUY | `/business-analysis` Step 1C | 0（PDF 已在手） | 最高：有页码可溯源 |
| ③ 仅检索线索 | §16 股权质押 | 协调器 Step A1 → 填 §16 表 | 2 次 WebSearch | 最低：线索而非数值 |

三条路线的差别就是可信度的差别：

- **① 是一个全局标量。** Rf 一次取值服务整轮分析，不随股票缩放，所以搜一次就够；也正因为它同时
  喂 §II 门槛、WACC、DDM 和选股器 Factor-2，一个错的 Rf 不会报错，只会让下游所有折现结论
  一起偏。因此有**区间校验 `0.5 ≤ rate ≤ 6.0`**，越界或搜不到就**什么都不写**——
  用标注为「项目默认值」的 2.0% 比用一个来源可疑的数值安全。
- **② 是年报原文，可页码溯源。** 这四项没有其他可引用来源：接口没有，检索到的媒体转述不能
  当财务数据用。所以规则是照抄+页码，不做换算、不做归纳。没有 PDF 时它们是**空的**——
  §17.2 的 `O_mm` 记「未获取」而不是 0，§7 的审计判断写「未获取」而不是标准无保留意见。
- **③ 只是提醒人去看一眼公告。** 「质押比例」在公告里既可能指占总股本、也可能指占该股东持股，
  两者能差一个数量级，而换算需要的持股数我们没有。所以照抄原文连主语一起抄，
  并且**一旦被当成数值使用就是伪精确**——不写 `_store["pledge_stat"]`、不进 §17、不作否决门输入。

选股器不走任何一条：Tier 2 每轮 200 只，而 WebSearch 是 Agent 侧的单次调用，量级对不上。
所以 `_check_hard_vetoes` 保持恒真，`skipped_vetoes = ("股权质押比例", "审计意见")`
在运行报告里具名列出——**一个诚实的盲点比 200 个来源不明的数值安全。**

三条路线共用一条纪律：任何非接口数值必须带 **来源 + 日期 + 原值**，且
**缺失 ≠ 零**（查不到写「未找到公开披露」，不写 0）。「空占位」表示没查，
「未找到公开披露」表示查了没有，对读者不是一回事。

### 7.5 一句话代价总结

fuyao 能撑起**增长 / 盈利 / 现金流 / 估值倍数 / 长周期行情**这条主线，
撑不起**资产负债结构与有息负债 / EV** 这条副线；**股东治理、主营拆分、审计、回购**
四项能靠年报 PDF 撑起来，但代价是这四项的完整度取决于用户是否提供了 PDF；
**质押风险**则始终只有线索。如果研究框架的核心是前者，替换成立；
如果 §4 的负债明细是决策依据，替换后的产物不足以支撑原有结论。

## 8. 架构

### 8.1 接入点

```
tushare_collector.TushareClient._safe_call(api_name, **kwargs) ──┐
                                                                  ├──► FuyaoProvider.safe_call()
screener_core.TushareScreener._safe_call(api_name, **kwargs) ────┘         │
                                                                            ▼
                                              scripts/fuyao/adapters.py（api_name → 适配器）
                                                                            │
                                                                            ▼
                                              scripts/fuyao/client.py（HTTP / 认证 / 限流 / 重试）
                                                                            │
                                                                            ▼
                                                            https://fuyao.aicubes.cn
```

两个 `_safe_call` 退化为三行壳：拿 provider、转发、返回。
`valuation_engine.py` / `assembly.py` / `derived_metrics.py` **零改动**。

### 8.2 新增文件

```
scripts/fuyao/
├── __init__.py
├── client.py       # FuyaoClient：X-api-key、envelope 校验、429/5xx 退避、5 QPS 节流
├── errors.py       # FuyaoApiError / FuyaoDataUnavailable
├── mapping.py      # 字段映射表、单位换算因子、index_id 字典
├── convert.py      # ms↔YYYYMMDD、行序强制、类型规整、NaN 语义
├── derive.py       # total_share/total_mv/bps/ocfps/profit_dedt/周线重采样/行业反查
├── adapters.py     # 15 个 api_name 适配器，全部返回 Tushare 形状 DataFrame
└── provider.py     # FuyaoProvider.safe_call 分发 + UNSUPPORTED 集合
```

### 8.3 缺失的表达方式

对 6 个无源 `api_name`（`fina_mainbz` / `top10_holders` / `fina_audit` / `pledge_stat` /
`repurchase` / `yc_cb`），provider **返回空 DataFrame 但带正确的列名**：

```python
UNSUPPORTED = {"fina_mainbz", "top10_holders", "fina_audit", "pledge_stat", "repurchase", "yc_cb"}
# → pd.DataFrame(columns=EXPECTED_COLUMNS[api_name])
```

理由：下游每个 `get_*` 方法都已有 `if df.empty: return placeholder` 分支
（港股/美股占位符路径证明了这一点），返回**带列名的空表**能让 `df["col"]` 不抛
`KeyError`，同时让 `.empty` 为真、走占位符分支。这样 5 个节自动渲染成
「*数据源不支持*」而不是崩溃，也不会出现 0 值污染。

同时 provider 在首次遇到每个 `UNSUPPORTED` 端点时打印一次
`[fuyao] UNSUPPORTED api=xxx → 该节将标记为数据源不支持`，让缺失可见而不静默。

### 8.4 缓存

沿用项目现有两套缓存，键里加 provider 前缀避免与旧 Tushare 缓存混用：

| 数据 | TTL |
| --- | --- |
| 三表 / 指标 / 分红 | 168 h（财务） |
| 日 K / 周 K / 快照 / 估值 | 24 h（行情） |
| 代码表 / 交易日历 | 7 d |
| 行业反向表（§6.5） | 30 d |

## 9. 本机部署（Windows）

沙箱装不了包也连不上 fuyao，所以**只有本机能跑通**。下面 6 步按顺序执行，
每步都有一个可观察的通过标志；任何一步的标志没出现，不要往下走。

### 9.1 前置

| 项 | 要求 | 检查 |
| --- | --- | --- |
| Python | 3.10 – 3.13 | `python --version` |
| 网络 | 能访问 `https://fuyao.aicubes.cn` | 浏览器打开 `https://fuyao.aicubes.cn/admin` |
| Key | fuyao 控制台申请 | 见 9.3 |
| 磁盘 | 约 200 MB（venv 含 pandas/pyarrow/matplotlib） | — |

### 9.2 建环境

```bat
cd D:\项目\Turtle_investment_framework
init.bat
```

`init.bat` 会：找 Python ≥3.10 → 建 `.venv` → 装 `requirements.txt` →
检查 `HITHINK_FINANCE_API_KEY` 与 `FUYAO_RISK_FREE_RATE` → 跑测试。

从旧版本升上来的必须重装一次依赖 —— `tushare`、`yfinance` 已从
`requirements.txt` 移除，`requests` 新加入，旧 venv 里的 `tushare` 不会自己消失：

```bat
init.bat --force-install
```

**通过标志**：末尾打印测试全绿，且没有 `tushare` 相关的 ImportError。

### 9.3 配 Key

三种写法，优先级从高到低：命令行 `--api-key` → 环境变量
`HITHINK_FINANCE_API_KEY`（别名 `FUYAO_API_KEY` / `API_KEY`）→ 项目 `.env` 文件。
注意 `.env` **不会覆盖**已存在的真实环境变量（`config._load_env_file`），
所以环境变量里留着一个旧 Key 时，改 `.env` 是没用的。

```powershell
# 推荐：用户级环境变量，持久，不入库
[Environment]::SetEnvironmentVariable("HITHINK_FINANCE_API_KEY", "PASTE_KEY_HERE", "User")
```

把 `PASTE_KEY_HERE` 换成 Key 本身，**不要带尖括号、不要带引号**。占位符习惯写成
`<your-key>` 那样，替换时很容易把 `<` `>` 一起留下——环境变量不做去括号，它们会随 Key
一起发出去，而服务端的回答与「Key 无效」一字不差。这类值现在会被形态检查拦下
（`key_shape_problems`），但一旦漏过去，只看报错是查不出来的。

设完**要新开一个终端**——已开的窗口读不到新写的用户级变量，这是最常见的
「明明设了却报 2001」。

`.env` 已在 `.gitignore` 里。Key 只走 `X-api-key` 请求头，不进 URL、不进日志、
不进 `output/selfcheck/` 的原始响应文件——这是刻意设计，所以自检产物可以放心留存。

**通过标志**：`init.bat` 已经打印过这一行；单独复核用（只报字符数，不回显 Key）：

```bat
.venv\Scripts\python -c "import sys; sys.path.insert(0,'scripts'); from config import get_api_key; print('key chars:', len(get_api_key()))"
```

### 9.4 配无风险利率（别跳过）

fuyao 没有国债收益率端点，`FUYAO_RISK_FREE_RATE` 是**唯一**的 Rf 来源。
不设就回退到 2.0% 的项目默认假设，报告会标注来源，但数值错了会同时压偏
§14、§17.11 的门槛 II（`max(3.5, Rf+2)`）、WACC、DDM 与选股器 Factor-2。

```powershell
# 到中债估值中心查当日 10 年期国债到期收益率，例如 1.85
[Environment]::SetEnvironmentVariable("FUYAO_RISK_FREE_RATE", "1.85", "User")
```

单位是**百分数**，写 `1.85` 而不是 `0.0185`。写在 `0.5`–`6.0` 之外的值会被
`config.get_risk_free_rate` 拒绝并回退到默认值（stderr 有一行说明），因为一个
越界的 Rf 不会报错，只会让下游所有折现结论一起偏。

**可选：让 Agent 自动查。** `/turtle-analysis` 的 Step A0 会 WebSearch 当日 10 年期
国债到期收益率、做同一个 `0.5`–`6.0` 区间校验，通过才往 `.env` 写这三个变量：

| 变量 | 内容 |
| --- | --- |
| `FUYAO_RISK_FREE_RATE` | 数值，百分数 |
| `FUYAO_RISK_FREE_SOURCE` | 来源（机构名或 URL），写进 §14 表格的「来源」列 |
| `FUYAO_RISK_FREE_ASOF` | 数据日期（`YYYY-MM-DD` 或 `YYYYMMDD`），新增一列「数据日期」 |

三点纪律：手工设置仍是主路径（真实环境变量优先于 `.env`，`_load_env_file` 不覆盖）；
SOURCE/ASOF 只在 RATE 也设置时生效，否则会把 2.0% 的默认假设伪装成中债的引用；
搜不到或越界时 Agent **不写**，§14 照旧显示「项目默认值」，自检照旧给 ⚠️。

自检里这一项有两条：`FUYAO_RISK_FREE_RATE 已配置`，以及 RATE 配了之后才出现的
`Rf 来源与数据日期可复核`。后者缺失同样是 ⚠️——本项目对任何非接口数据都要求
三件套（来源、日期、原值），一个没来源的 `1.85` 事后无法核对。所以 `--strict`
下要全绿，三个变量得配齐；只配 RATE 会留一条告警，那是提醒不是报错。

### 9.5 单元测试（层 a，不需要 Key 也不需要网络）

```bat
.venv\Scripts\python -m pytest tests/ -q
```

**通过标志**：`1054 passed, 17 skipped`（24+ 个测试文件）。
17 个 skip 是刻意的，不是环境问题。

这一层证明的是「适配层按*文档约定*的形状工作」。文档写错、接口改版、
单位与描述不符，这层一概发现不了 —— 那是下一步的事。

其中 `tests/test_na_shaped_sections.py` 专门补一个盲区：老的
`tests/fixtures/mock_tushare_responses/` 里全是**完整的 Tushare 帧**，
`ensure_columns` 没有任何列需要填，于是**没有一个渲染函数见过 `pd.NA`**——
迁移后真正的形状（有行、但接口给不出的列全是 `pd.NA`）一次都没被测到。
该文件按每个接口的列契约造出这种帧，跑完整 data pack，然后断言渲染结果里
没有「数据获取失败」「计算失败」、没有 `<NA>`、没有裸 `nan`、17 个小节一个不少。
第一次跑就抓出 3 个真 bug。

### 9.6 联调自检（层 b，第一次碰真实接口）

```bat
.venv\Scripts\python scripts\fuyao_selfcheck.py --code 600519.SH
```

约 **30 次请求 / 20 秒**（5 QPS 节流下）。可选参数：
`--code` 换股票、`--industry` 额外验行业反查（首次 ~91 请求，之后命中 30 天磁盘缓存）、
`--strict` 把 ⚠️ 也当失败、`--verbose` 打印每次 GET 的路径与参数名（不打印响应体）。

**先验 Key 再跑全量**：`--auth-probe` 只打 3~6 次请求，不打印任何数据，做两个正交实验——
按**域**各打一次（元信息 1 + A 股 2）看是不是权限范围问题；元信息也被拒时再按**凭据**各打一次
（你的 Key / 随便编的陌生 Key / 完全不带 `X-api-key`）看服务端到底认不认这个值：

```bat
.venv\Scripts\python scripts\fuyao_selfcheck.py --auth-probe
```

第一个探针就是文档里的最小请求（`meta/tickers/search?q=600519&limit=1`）。开头还会打印
Key 指纹 `sha256:xxxxxxxx`（不显示 Key 本身）—— 换过 Key 后指纹必须变，否则发出去的还是旧值。
判读表见 §9.9。

对照实验比的是 **(HTTP 状态, `code`, `message`) 三元组**，`message` 不能省：实测服务端对
「完全不带 `X-api-key`」返回的是 `code=2003 Missing X-api-key` —— 和拒绝一个 Key 时**同一个
状态码、同一个 `code`**（`docs/api/README.md` 的错误表把「未认证」记作 2001，与线上行为不一致）。
只比 `(状态, code)` 会把「头没送到」和「不认这个值」压成一类。

**如果这个 Key 在别处能用**，还有一步纯离线的比对——服务端对「打错的 Key」「被截断的 Key」
「已吊销的 Key」回的是同一句话，再探也分不开，只有指纹能分开：

```bat
.venv\Scripts\python scripts\fuyao_selfcheck.py --compare-key
```

在提示符后粘贴「在别处能用」的那个 Key：输入**不回显**、**不进 shell 历史**（这正是不推荐
`--api-key` 的原因）、**不联网**，只打印长度、形态问题和 `sha256[:8]`，并与当前生效值比对。
退出码 `0` = 两处同一个值 / `1` = 不是同一个（差异就是原因）/ `2` = 没有可比对的对象。

产物写 `output/selfcheck/`：`{端点}.raw.json`（原始响应）、
`{端点}.frame.csv`（适配后的 DataFrame）、`summary.json`、`report.md`。
终端只报每个端点的行数/列数/请求数与逐项结论 —— **量级错误在一列数字里显而易见，
在一行 PASS/FAIL 里完全看不见**，所以 CSV 是真正要看的东西。

退出码：`0` 全通过 / `1` 有 ❌（`--strict` 下 ⚠️ 也算）/ `2` Key 未配置或代码非法。

三种结论要分开读：

- **❌ FAIL** —— 契约被打破。先看 `report.md` 对应端点小节，再拿 `.raw.json`
  核对字段到底是接口没给还是适配器漏了。
- **⚠️ WARN** —— 多数不是 bug：现金流三项之和与现金净增加额的残差（fuyao 无
  「汇率变动影响」字段）、Rf 未配置、未收录的 `index_id`、快照非当日。
- **·· SKIP** —— 无法判定，不是通过。最常见的是集合竞价快照在非交易时段为空，
  于是 `circ_mv ≤ total_mv` 这条**单位锚**判不了 —— 想验它就在交易时段跑一次。

**通过标志**：`✅ 数据层契约成立`，且 ❌ 为 0。

### 9.7 端到端产物（层 c）

```bat
.venv\Scripts\python scripts\tushare_collector.py --code 600887.SH --output output\data_pack_market.md
```

**通过标志**：产物含 §1–§17 全部小节；§3P/§4P/§7/§9/§15/§16 显示
「数据源不支持」而不是 0 值或空白；§17.10–§17.13 的四张网格有数。

选股器另跑（Tier 1 全市场首次约 110 请求 / 25 秒，结果落盘）：

```bat
.venv\Scripts\python scripts\screener_core.py --tier1-only
```

### 9.8 环境变量总表

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `HITHINK_FINANCE_API_KEY` | 无（缺失即 `FuyaoAuthError 2001`） | 认证。别名 `FUYAO_API_KEY` / `API_KEY` |
| `FUYAO_BASE_URL` | `https://fuyao.aicubes.cn` | 换环境/走代理时用 |
| `FUYAO_MIN_INTERVAL` | `0.2`（≈5 QPS） | 请求间最小间隔（秒）。调小会撞 4001 |
| `FUYAO_RISK_FREE_RATE` | `2.0`（假设值） | 见 9.4。百分数，越界（<0.5 或 >6.0）即拒绝并回退 |
| `FUYAO_RISK_FREE_SOURCE` | 未设 | 可选。Rf 的来源文字，填进 §14「来源」列。仅在 RATE 已设时生效 |
| `FUYAO_RISK_FREE_ASOF` | 未设 | 可选。Rf 的数据日期（`YYYY-MM-DD` / `YYYYMMDD`），设了才有「数据日期」列。仅在 RATE 已设时生效 |
| `FUYAO_PRICE_ADJUST` | `none`（不复权） | 取 `qfq`/`forward` 前复权、`hfq`/`backward` 后复权。前复权对 §11 十年行情分析上更合理，但属行为变更故默认关闭；改了要清行情缓存 |
| `FUYAO_INDICATOR_PERIODS` | `11`（10 年报 + 最新中报），夹在 1–20 | 不限定区间时 `fina_indicator` 最多取几期。每期一次请求 |
| `FUYAO_ENABLE_BJ` | 未设（禁用） | 置 `1` 才接受 `.BJ` 代码，见 §7.3 |

### 9.9 故障排查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `code=2001 HITHINK_FINANCE_API_KEY is not set` | 变量没设，或设完没重开终端 | 见 9.3；用 `python -c "from fuyao import describe_key_source; print(describe_key_source())"` 看当前终端读到了什么（只报长度/来源/指纹，不回显 Key，别用 `echo %HITHINK_FINANCE_API_KEY%`） |
| `code=2003 Invalid or revoked API key` | Key 到了服务端**被拒**：值本身坏了，或 Key 失效/未开通该端点权限 | 两个 CLI 都会自动打印 API Key 诊断（形态+来源，不显示 Key）并以退出码 2 结束。先看有没有形态问题——**首尾引号**最常见（`set KEY="abc"` 会把引号一起发出去，而 `.env` 里的引号会被 `_load_env_file` 去掉，所以同一个 Key 放 `.env` 反而能用），**首尾被 `<` `>` 等成对符号包裹**同样常见（占位符 `<your-key>` 替换时把括号留下了），其次是从网页复制带的全角引号。形态干净就跑 `python scripts\fuyao_selfcheck.py --auth-probe`（3~6 次请求，见下两行）来分清「Key 死了」「A 股没开通」还是「头没送到」。重试无用（`1xxx`/`2xxx` 一律不重试），也不要改用模拟数据 |
| 形态诊断说「无异常」，还是 2003 | `2003` 有**四**个原因：Key 缺失、无效、已撤销，或**客户端没有正确传递请求头**（`Financial-API-main/docs/mcp.md:70`）。code 本身一个都分不出来 | 跑 `--auth-probe`。第一步按域分：元信息通而 A 股被拒 → Key 有效但**没开通 A 股能力**，改订阅范围，重签同范围的 Key 无用。元信息也被拒 → 再按凭据做对照实验，比对「你的 Key / 陌生 Key / 不带头」三种回答的 **(HTTP 状态, `code`, `message`)**：<br>· 你的 Key ≠ 不带头 → 头**一定送到了**（服务端对缺头有专门的回答，你没拿到它），代理吞头可排除；此时你的 Key ≡ 陌生 Key → **值服务端不认**，你的 Key ≠ 陌生 Key → 服务端**认识**这个 Key 只是不放行（未激活/过期/未开通授权范围）；<br>· 你的 Key ≡ 不带头 ≠ 陌生 Key → 服务端**没收到**头，查 `HTTP_PROXY`/`HTTPS_PROXY`/抓包工具/公司网关；<br>· 三者全同 → 这一轮分不出来，同时查指纹和代理。<br>**`message` 必须参与比较**：线上对缺头返回的是 `2003 Missing X-api-key`，状态码和 `code` 与拒绝一个 Key 完全相同（`docs/api/README.md` 记的 2001 与线上行为不一致），只比 `(状态, code)` 会把两种原因压成一类。<br>退出码 0 正常 / 2 认证问题 / 1 无法定性（网络错误或对照实验被限流时**不下结论**） |
| 新建的 Key 立刻就被拒 | 「控制台里新建了」和「本地发出去的是那个新的」是两件事 | 看 `--auth-probe` 开头的指纹 `sha256:xxxxxxxx`：换 Key 后指纹必须变。没变说明旧值还在生效（环境变量优先级 / `.env` 不覆盖环境变量 / 终端没重开，见上面两行）。指纹变了还被拒，再看对照实验 |
| 同一个 Key **在别处能用**，这里被拒 | 服务端对「打错的」「被截断的」「已吊销的」Key 回同一句话，再探也分不开；唯一能分开的是两处发的是不是同一个字符串 | 跑 `python scripts\fuyao_selfcheck.py --compare-key`，在提示符后粘贴那个能用的 Key（不回显、不进 shell 历史、不联网）。指纹**不同** → 本机发的是别的值；此时它还会拿粘贴的值套一遍已知的包裹方式（尖括号/引号/反引号/各种括号），命中就直接说「Key 本身没问题，只是外面套了一对 `<` `>`」，否则按上面两行清旧变量、新开终端。指纹**相同** → 不是「设错了」，是来源/出口被区别对待或授权范围不含这里调的接口，带 `request_id` 找数据方 |
| Key 是对的，但值被**占位符的括号**包住了 | 安装说明把占位符写成 `<your-key>`，替换时留下了 `<` `>`。这种值 `.strip()` 去不掉、不含引号、不含空白、全是 ASCII，早期形态检查判它「无异常」，而服务端对它的回答与「Key 无效」一字不差——三路对照实验也看不出来 | 已修：`key_shape_problems` 会报「首尾被 `<` `>` 包裹」，`--compare-key` 会直接点名；本文与 `client.py` 的缺 Key 提示都改用不带括号的 `PASTE_KEY_HERE`。真实案例 2026-09-05：本机 43 字符、指纹与能用的 41 字符 Key 不同，差异正是一对尖括号 |
| `--auth-probe` 三端点全绿，可之前明明报过 2003 | 「现在通了」不构成对那次失败的解释——这条命令通常正是在改完本地配置之后跑的 | 判据是**指纹**：把绿灯这次开头的 `sha256:xxxxxxxx` 与失败那次打印的比。**变了** → 当时发出去的是另一个值，原因就是它，到此结束；**没变** → 本地什么都没改却通了，那次才可能是服务端瞬时状态，留着 `request_id`。诊断块在请求之前打印，所以它只说 Key 长什么样，不对结果下任何结论 |
| 改了 `.env` 却毫无变化 | `_load_env_file` 有 `if key not in os.environ`，`.env` **永远不覆盖**真实环境变量 | 诊断块的「生效来源」会直接告诉你是 `环境变量` 还是 `.env`。是前者就先删掉旧变量（`[Environment]::SetEnvironmentVariable("HITHINK_FINANCE_API_KEY", $null, "User")`）再新开终端 |
| Key 明明换了却还是被拒 | 三个变量名同时存在，高优先级的旧值一直生效（顺序 `HITHINK_FINANCE_API_KEY` > `FUYAO_API_KEY` > `API_KEY`） | 诊断块的「已设置」一行会列出全部命中的变量名并标出哪个生效；指纹 `sha256:xxxxxxxx` 变了才说明新 Key 真读到了 |
| `code=1003` | 区间超过 10 年 | `prices/historical` 硬上限；十年行情由本地分页拼接，不要手工传超过 10 年的区间 |
| `code=4001` 频繁 | QPS 超了 | 提高 `FUYAO_MIN_INTERVAL`（如 `0.3`）。客户端已有指数退避，反复出现说明并发来源不止一个 |
| `代码非法: ...HK` | 港股/美股已随 Tushare 一并移除 | 只接受 `.SH`/`.SZ`（`.BJ` 见 `FUYAO_ENABLE_BJ`） |
| `circ_mv ≤ total_mv` 判 SKIP | 非交易时段集合竞价快照为空 | 交易时段重跑一次；这是整条派生链唯一的独立单位锚，值得专门验一次 |
| §2 市值整段为空 | 亏损股 `basic_eps ≤ 0` → 股数派生失败 | 数据源限制，非 bug。换一只盈利股验证链路是否完好 |
| 自检 ⚠️ 报未收录的 `index_id` | `INDEX_ID_MAP` 按构造就是不完整的（从示例 HTML 提取，接口无字典） | 把 ⚠️ 里的 id 贴到 `mapping.INDEX_ID_MAP` 补映射；不补只是少几个指标，不会错 |
| `ImportError: pyarrow` | 旧 venv 没重装依赖 | `init.bat --force-install` |
| `RequestsDependencyWarning: urllib3 ... doesn't match a supported version` | 跑的不是项目 venv —— 警告里的路径指向 `AppData\Roaming\Python\PythonXX\site-packages` 就是用户级安装的那套 | 对 `--auth-probe` 只是噪声（`requests` 仍能发请求，结论有效），但采集器要的是 venv 里的 pandas/pyarrow。**所有命令都用 `.venv\Scripts\python`**，别用裸 `python`；本项目 venv 是 `init.bat` 建的，`pyvenv.cfg` 里写着它绑的解释器 |
| 沙箱/CI 全绿，本机行为却不一样 | `requirements.txt` 全是开区间（`pandas>=1.5.0`），本机 venv 可能解析到 pandas 3.x，而测试基线是在 pandas 2.3.3 上跑的；pandas 3 改了默认字符串 dtype、copy-on-write 等语义 | 本机先跑一遍 §9.8 的 `.venv\Scripts\python -m pytest tests\ -q`——**本机绿了才算绿**。要固定就把 `requirements.txt` 里的开区间改成本机实测通过的版本 |
| 财务缓存里 `income` 没有 `basic_eps` | 缓存早于该字段加入 | 采集器加 `--cache-refresh`（或删 `output\.collector_cache\`）；选股器加 `--cache-refresh`（Tier 2 用 `--cache-tier2-refresh`，缓存目录 `output\.screener_cache\`） |
| 成批 `UnicodeDecodeError: 'gbk' codec can't decode byte ...` | **cp936 的响面**。裸 `open(path)` 用的是平台 locale：沙箱是 UTF-8，Windows 中文版是 cp936。仓库里的文件（fixture、prompt、报告）都是 UTF-8，于是每一次读都可能炸 | 已修：13 处读文件点（10 处 `tests/`、3 处 `scripts/cache_utils.py`）全部显式写 `encoding="utf-8"`。新加读文件的代码一律显式声明编码，**别依赖默认值**——它在两个运行时不是同一个值 |
| 测试没报错，但结果是「暂无…」「数据为空」这类空值分支 | **cp936 的静面，比响面危险得多**。UTF-8 的中文字节经常同时是**合法的 GBK 序列**，于是文件**不报错**地解码成乱码：`dividend.json` 里的 `"div_proc": "实施"` 变成 `"瀹炴柦"`，`get_dividends` 那个 `div_proc == "实施"` 的过滤器就把每一行都丢掉，返回「暂无已实施分红」。**看起来像行为 bug，其实和上一行是同一个根因** | 判据：`open(p, 'rb').read().decode('gbk')` 如果**成功**，这个文件就正在被静默误读。同样由 `encoding="utf-8"` 修掉；诊断时先怀疑编码，再怀疑逻辑 |
| `PermissionError: [WinError 32] 另一个程序正在使用此文件` | Windows 不允许删一个还开着句柄的文件。`download_report.py` 在 `with open(...)` **块内**就 `os.remove(tmp_path)`，把一次「这不是 PDF，重试下一个源」的可恢复拒绝变成崩溃 | 已修：块内只记结论，出块再删，且走 `_unlink_quietly`（永不抛——索引器和杀软也可能握着句柄）；覆盖文件用 `os.replace`，不要 remove 再 rename。这一类在 Linux 上永远看不见 |
| §2 市场行情 / §11 十年周线行情 整段变成「数据获取失败: nan」 | `df.loc[df[col].idxmax(), date_col]`：**`idxmax()` 在全 NA 列上的行为按 pandas 大版本分叉**——pandas 2 返回 `nan`（带 `FutureWarning`），随后 `.loc[nan]` 抛 `KeyError: nan`；pandas 3 直接从 `idxmax` 抛 `ValueError`。两个运行时都坏，坏法不同。`assemble_data_pack` 的 `except Exception` 又把它写进文档，所以**不会有 traceback**，只会少两个小节 | 已修：`financials.py::_extreme_at` 先 `pd.to_numeric(..., errors="coerce").dropna()`（NA 填出来的列是 `object` dtype，裸 `.idxmax()` 会按字符串比，把 `"9.0"` 判得比 `"25.5"` 大），没有可比值就返回 `(None, None)`——**一列缺失只该花掉一个单元格，不是一整节**。同批的 `_value_at_date` / `_pct_change` / `_drawdown_pct` 都挡了 `den == 0`（停牌或新股可能给出 0 的低点，老的 f-string 会抛 `ZeroDivisionError` 或渲染成「inf%」） |
| §13 出现 `- [AUDIT_RISK\|高] 审计意见非标准: <NA>` | `str(pd.NA)` 是字面量 `"<NA>"`，为真且不在旧的排除表里，于是**「没有审计意见」被编造成一条高风险**。`audit_result` 在 fuyao 根本没有对应端点（Phase 2 才从年报 PDF 里来），所以缺失是**常态** | 已修：调用点传原始单元格而不是 `str(...)`，`check_audit_risk` 先 `is_missing` 再比对 `_CLEAN_OR_UNKNOWN_AUDIT`。**把缺数据报成发现，比什么都不报更糟**——它把一条虚构的风险摆到人的眼前。渲染结果里出现 `<NA>` 或裸 `nan` 一律当格式 bug 处理：缺失该渲染成「-」/「—」，而 `"<NA>"` 的 `<`（0x3C）排在所有数字（0x39）之上，落在日期列里会静默改变哪一行算「最新」 |
| `Tier 2: 0it [00:52, ?it/s]` 长时间不动 | **不是卡住**。进度条原先在 `screener.run()` **之前**开、之后关，它的计时覆盖了整个 Tier-1 全市场扫描；而 `--tier1-only` 下 Tier-2 回调根本不触发，于是显示成「Tier 2 停在 0」，其实是 52 秒真实的 Tier-1 工作被贴错了标签 | 已修：进度条改成回调里首次触发时**懒创建**。同一处还收窄了一个 `except ImportError`——它原先套住整个 `run()` 调用，深处任何 `ImportError` 都会让整轮全市场扫描静默重跑一遍 |
| 自检里 `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF` 两个 ⚠️ | **按设计如此，不是缺陷**。`fuyao_selfcheck.py` 把这两项注册为 `soft=True` 探针：fuyao 没有债券收益率曲线端点，无风险利率只能是配置常量，⚠️ 是在**要出处**而不是报错 | 按 §9.4 把两个变量填上（来源 + 取数日期），⚠️ 即消。不填不影响跑通，但 §17 的夏普/超额类指标就没有可追溯的口径 |

### 9.10 验证分层（哪些已证、哪些未证）

| 层 | 手段 | 沙箱可否 | 证到什么 |
| --- | --- | --- | --- |
| (a) 契约一致性 | 单元测试 + mock fixture | ✅ 可 | 适配层按文档约定的形状工作 |
| (b) 真实响应形状 | `fuyao_selfcheck.py` | ❌ 需本机 | 文档没写错、接口没改版、单位与描述一致 |
| (c) 端到端产物 | 单只股票跑完 16 节 | ❌ 需本机 | 降级节渲染成占位符而非崩溃或 0 值污染 |

沙箱只能保证 (a)。(b)(c) 必须在本机执行 —— 这也是 §6 全部派生量唯一的验证机会。
三层全绿之后仍然未证的东西，`fuyao_selfcheck.py` 的 `report.md` 末尾有一份
「已证 / 未证」清单，其中最要紧的两条：**分红报告期归属是日历启发式**
（特别分红与按季分红会归错期，自检只能验派息率落在可信区间），
**单只股票不能外推**（ST、次新、亏损股走的是别的分支）。








