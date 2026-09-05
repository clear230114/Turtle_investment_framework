# 项目现状：架构、进展、问题与后续安排

> 快照日期 **2026-09-05**。这份文档写的是「此刻」，注定会过期。三份长期文档不会：
> 数据源契约与本机 runbook 看 [FUYAO_MIGRATION.md](FUYAO_MIGRATION.md)，缺口补数的
> 取舍看 [GAP_FILL_PLAN.md](GAP_FILL_PLAN.md)，功能与用法看 [../README.md](../README.md)。
> 本文只做它们做不到的一件事：把散在三处的状态拼成一张可行动的图，并明确写下
> **哪些结论已经被证明、哪些还没有**。

## 0. 一页结论

1. **数据源替换已完成。** Tushare / yfinance 依赖彻底移除（全仓库零 import），
   `scripts/fuyao/` 是一层适配器：对上仍然交付 Tushare 的列名、单位、`YYYYMMDD`
   字符串日期与倒序排列，对下走同花顺 REST。所以 §1–§17 的取数与打分代码一行没改。
   代价是覆盖范围收窄为沪深 A 股，以及 6 类数据在新数据源里没有对应接口。

2. **沙箱全绿，本机曾经不绿，差异全部来自运行时而非逻辑。** 沙箱基线
   **1054 passed / 0 failed / 17 skipped**（Python 3.10 + pandas 2.3.3）；
   2026-09-05 你本机第一次跑完整 runbook 是 **91 failed / 924 passed / 8 errors**
   （Python 3.14 + pandas 3.0.5 + cp936 locale）。四类缺陷已逐个定位并修完，
   见 §3.1 —— 它们**在 Linux/UTF-8/pandas 2 上永远不会红**，这本身是这个项目
   最重要的一条教训。同日本机复跑确认修复生效：**1069 passed / 0 failed / 3 skipped**。

3. **P0 四条命令已于 2026-09-05 本机复跑，全部符合预期**（结果表见 §4.1）；
   P1 五项工程债同日清偿（§4.2）。Key 一事已收口：注册表用户变量本就是干净值，
   与 `.env` 指纹一致（`09542eaf`）；带括号的值只活在修复前启动的进程快照里，
   **新开终端即正常，无需删改任何配置**（详见 §2.3 追记）。

## 1. 总体架构

### 1.1 两层混合：确定性 Python + 提示词驱动的 LLM

分工的原则是**能算的绝不让模型猜**：凡是有确定算法的（取数、单位换算、比率、
CAGR、分位、网格、渲染）留在 Python 里，可测试、可复现；凡是需要判断的
（护城河、治理、行业格局、管理层可信度）留在提示词里，由 Agent 读年报原文完成。

这条边界也是**测试能覆盖到哪里**的边界：`tests/` 的 1054 个断言全部落在 Python 侧，
提示词侧只能靠 `tests/test_phase*_prompt*.py` 检查结构与占位符是否齐全，
内容质量没有自动化判据。

### 1.2 数据接缝只有一个方法

```
FuyaoProvider.safe_call(api_name, **kwargs) -> pd.DataFrame
```

与旧的 `TushareClient._safe_call` 同签名、同返回形状。`TushareScreener` 与
`TushareClient` 都接受 `provider=` 注入，它们各自的 `_safe_call` 是一行委托。
**要改数据层，只碰 `scripts/fuyao/`。** 测试注入替身而不是 monkeypatch `_safe_call`，
所以接缝一旦被绕开，测试立刻能看见。

`safe_call` 有一个必须知道的性质：**它对数据类失败不抛异常，只返回空表**。
空表因此是歧义的——「真的没数据」「降级了」「适配器炸了」看起来一模一样。
进程内唯一的原因记录是 `derive._WARNED`（`warn_once` 的去重集合），
判读任何空段都要先看告警键。

### 1.3 目录职责

| 路径 | 行数 | 职责 |
| --- | --- | --- |
| `scripts/fuyao/` | ~2.7k | 数据源适配层。`client.py` 只管 HTTP / 限速 / 重试 / 认证；`mapping.py` 是端点路由 + 列契约 + 单位因子；`adapters.py` 每个 Tushare `api_name` 一个函数；`convert.py` 负责 `ensure_columns` 与排序；`derive.py` 是所有派生量（股本、周线重采样、派息率）；`provider.py` 是对外那一个方法 |
| `scripts/tushare_modules/` | ~2.8k | §1–§17 的取数与渲染。文件名保留 `tushare_` 前缀，它现在指的是「Tushare 形状的列契约」，**不是数据源** |
| `scripts/screener_core.py` | 1.4k | 龟龟选股器，Tier 1 全市场过滤 + Tier 2 逐股深度分析 |
| `scripts/valuation_engine.py` | 1.5k | 独立估值引擎，DCF/DDM/PE Band/PEG/PS 自动分类 |
| `scripts/pdf_preprocessor.py` | 0.9k | 年报 11 个目标章节定位，输出 `pdf_sections.json` |
| `scripts/fuyao_selfcheck.py` | 1.7k | 真实接口联调自检，约 25–30 请求，含 `--auth-probe` / `--compare-key` 两个认证诊断模式 |
| `prompts/` `strategies/` `shared/` | — | LLM 侧：协调器、三个 Phase、龟龟策略、估值、共享定性 6 维度 |
| `tests/` | ~11k | 24 个测试文件，1054 passed / 17 skipped |

### 1.4 流水线

`Phase 0` 下载年报 PDF → `Phase 1A`（Python，fuyao 采集 §1–§17，产出
`data_pack_market.md`）与 `Phase 2A`（Python，pdfplumber 章节定位）并行 →
`Phase 1B`（Agent，WebSearch 补治理/行业/质押线索）与 `Phase 2B`（Agent，
从 PDF 精提取 AUD/HLD/SEG/BUY 四个接口缺口章节）→ `Phase 3`（定性 + 定量 + 估值，
产出 MD + HTML 双报告）。

关键约束：**Phase 2B 的四个章节没有其他来源**。用户不提供 PDF，这四项就是空的，
不能用 WebSearch 顶替（理由见 GAP_FILL_PLAN §2.2）。

### 1.5 请求预算与缓存

fuyao 一个报告期一次请求，所以「10 年财务指标」= 10 次往返。实测预算：
**单只股票 Tier 2 = 恰好 7 次请求**（`daily_basic` / `dividend` / `fina_indicator` /
`income` / `cashflow` / `balancesheet` / `weekly` 各一次）；单股完整自检 25 次；
周线最贵——上游 `interval` 只接受 `1d`，520 根周线要拉 ~2400 根日线在本地聚合。

限速默认 `FUYAO_MIN_INTERVAL=0.2`（≈5 QPS），失败指数退避 + 抖动并遵守 `Retry-After`。
Parquet 分层磁盘缓存：`stock_basic` 7 天 / `daily_basic` 当日 / Tier 2 财务 168 小时 /
Tier 2 行情 24 小时 / 全局（Rf）24 小时。**`ScreenerCache.put` 故意吞掉写失败**，
所以缺 pyarrow 时每次存都是静默 no-op —— 冷缓存永远不该让报告挂掉。

## 2. 进展

### 2.1 迁移主线：四条决定与它们的后果

四条决定在迁移开始时就定下，至今没有动摇，每一条都有代价：

| 决定 | 后果 |
| --- | --- |
| API 契约唯一来源 = 本地 `Financial-API-main`，不查网 | 端点、字段、错误码全部对着本地文档写。已发现文档与线上行为不一致的地方（见 §3.5），判据一律取线上 |
| 只做 A 股 | HK/US 代码路径与 `yfinance` 是**删除**而非停用。留下 11 个孤儿 fixture（`hk_*` ×5、`us_*` ×6）零引用 |
| 硬替换，不做双 provider、不做 fallback | 没有「回退到 Tushare」这条路。适配层出问题就是整段没数据，不会静默换源——这是有意的，静默换源会让两种口径的数混在一份报告里 |
| 尽可能完整实现，能跑为止 | 6 类缺口没有被隐藏，而是各自明确了补数路线或明确承认为盲点 |

### 2.2 缺口补数：三条路线，可信度不同，不可互换

6 类数据在 fuyao 没有对应接口。它们走三条路线，**路线本身就是可信度**：

① **协调器自动检索**（只有无风险利率一项）：全局标量，搜一次服务整轮分析，
值得自动化。Step A0 用 WebSearch 取 10Y 国债到期收益率，校验落在 0.5–6.0 后写
`.env`；搜不到就什么都不写，§14 显示项目默认值 2.0% 并标注为假设值。

② **年报 PDF**（审计意见 / 十大股东 / 主营构成 / 股票回购）：可页码溯源，
是这四项唯一的引用级来源。缺失时写「未获取」，**不得默认标准无保留意见**，
回购用途未披露时 §17.2 的 O 记「未获取」而不是 0。

③ **只做检索线索**（股权质押）：协调器 Step A1 把公告原文填进 §16 的四行线索表
（带来源 URL + 检索日期 + `⚠️ 需人工核实`）。**不换算口径、不写入 §17、
不作为否决门输入。** 一旦被当成数值使用就是伪精确。

选股器不吃 ②③——Tier 2 一轮 200 只股票，WebSearch 是 Agent 侧单次调用，量级对不上。
所以 `_check_hard_vetoes` 保持停用，`skipped_vetoes = ("股权质押比例", "审计意见")`
在运行报告里显式列出。**一个诚实的盲点比 200 个来源不明的数值安全。**

### 2.3 认证这条线：已关闭

现场进展值得记下来，因为它是一个完整的诊断故事：初次跑 `--auth-probe`
三端点全 `code=2003`，指纹 43 字符；换 Key 后指纹变了，仍然全 2003；
三路对照实验给出「头确实送到了、值服务端不认」（代理已排除）；你提到同一个 Key
在别处可用；最终定位为**那个 Key 外面套了一对尖括号**——安装说明把占位符写成
`<your-key>`，替换时括号留下了。这种值 `.strip()` 去不掉、不含引号、不含空白、
全是 ASCII，当时的形态检查判它「无异常」，而服务端对它的回答与「Key 无效」一字不差。

两处都已修：`key_shape_problems` 会报「首尾被 `<` `>` 包裹」，所有安装说明改用
不带括号的 `PASTE_KEY_HERE`。**教训：诊断器漏掉的形态 = 用户查不出来的形态。**
去掉括号后三端点全 `code=0`，Key 与 A 股权限都正常。

> **2026-09-05 追记（同日第二次修正）**：干净 `.env`（Key 41 字符，指纹
> `sha256:09542eaf`）已重新生成并经自检验证。曾把「带尖括号」归因于注册表里的
> 系统环境变量——**错了一半**：事后核对注册表，用户变量已是干净值（41 字符，
> 指纹同为 `09542eaf`，与 `.env` 完全相同）；带括号的 43 字符值只存在于
> **修复之前启动的进程**的环境快照里（Windows 改环境变量不通知运行中的进程）。
> 判据与处置：`describe_key_source()` 在旧快照进程里报括号、新开的终端里干净；
> 新开终端即用注册表干净值，什么都不用删。旧快照只影响在修复前启动的那个
> 终端/应用，重启即消。

### 2.4 验证基线（三层，两层还在你手上）

| 层 | 手段 | 沙箱 | 现状 |
| --- | --- | --- | --- |
| (a) 契约一致性 | pytest + mock fixture | ✅ | 沙箱 **1054 / 0 / 17**（pandas 2.3.3）；**本机 1069 passed / 0 failed / 3 skipped**（Python 3.14 + pandas 3.0.5，含编码纪律回归） |
| (b) 真实响应形状 | `fuyao_selfcheck.py` | ❌ 需本机 | 2026-09-05 复跑：25 请求 · **✅ 97 · ❌ 0 · ⚠️ 0**（首跑 ❌2 已修于 §3.1/§3.4；Rf 三件套填后 ⚠️ 清零） |
| (c) 端到端产物 | 单股跑完 17 节 | ❌ 需本机 | 600887.SH 产出 **22,684 字节**，§2/§11 为真实表格，全产物零「数据获取失败」/零 `<NA>`（首跑 13,737 字节且整段失败的问题已修并复跑确认） |

**(a) 绿只证明接法、单位和算术在 mock 上成立**，不证明字段名、单位、顺序与线上一致，
也不证明你的运行时。这三件事分别由 (b)、(b)、以及本机跑 (a) 来证。

## 3. 目前遇到的问题

### 3.1 运行时缺陷：本机会红、沙箱永远绿（已修，2026-09-05 本机复跑确认）

这是本轮最要紧的一类。**沙箱是 Linux + UTF-8 默认编码 + pandas 2.3.3，
你的 `.venv` 是 Windows + cp936 locale + Python 3.14 + pandas 3.0.5。**
下面每一条都在一边致命、在另一边完全看不见。

**① cp936 有两张脸，静的那张更危险。** 裸 `open(path)` 用平台 locale。
响面是 `UnicodeDecodeError: 'gbk' codec can't decode…`，86 个失败 + 8 个 setup error，
一眼能看见。静面是：UTF-8 的中文字节**经常同时是合法的 GBK 序列**，于是文件
**不报错**地解码成乱码——`dividend.json` 里 `"div_proc": "实施"` 变成 `"瀹炴柦"`，
`get_dividends` 的 `div_proc == "实施"` 过滤器把每行都丢掉，返回「暂无已实施分红」。
`TestGetDividends` 那三个断言失败**看起来像行为 bug，根因和那 86 个是同一个**。
判据：`open(p,'rb').read().decode('gbk')` 若成功，这个文件正在被静默误读。
已修：13 处读文件点（10 处 `tests/`、3 处 `scripts/cache_utils.py`）显式 `encoding="utf-8"`。

**② `os.remove` 时句柄还开着 → `PermissionError [WinError 32]`。**
`download_report.py` 在 `with open(...)` 块内就删 `tmp_path`，把一次「这不是 PDF，
换下一个源」的可恢复拒绝变成崩溃。已修：块内只记结论、出块再删，走永不抛的
`_unlink_quietly`（索引器和杀软也可能握着句柄），覆盖用 `os.replace`。

**③ `Series.idxmax()` 在全 NA 列上按 pandas 大版本分叉。** pandas 2 返回 `nan`
（带 `FutureWarning`），随后 `.loc[nan]` 抛 `KeyError: nan`；pandas 3 直接从 `idxmax`
抛 `ValueError`。两边都坏，坏法不同。而 `assemble_data_pack` 的 `except Exception`
把它写进文档，所以**不会有 traceback**，只是 §2 市场行情 和 §11 十年周线行情
整段变成「数据获取失败: nan」。已修：`financials.py::_extreme_at` 先
`pd.to_numeric(errors="coerce").dropna()`（NA 填出来的列是 `object` dtype，
裸 `.idxmax()` 会按字符串比，把 `"9.0"` 判得比 `"25.5"` 大），无可比值返回
`(None, None)`——**一列缺失只该花掉一个单元格，不是一整节**。

**④ `Tier 2: 0it [00:52, ?it/s]` 不是卡住。** 进度条原先在 `screener.run()` 之前开、
之后关，计时覆盖了整个 Tier-1 全市场扫描；`--tier1-only` 下 Tier-2 回调根本不触发。
已修：改成回调里懒创建。同一处还收窄了一个套住整个 `run()` 的 `except ImportError`
——深处任何 `ImportError` 都会让整轮全市场扫描静默重跑一遍。

### 3.2 夹具盲区：1000 个绿测试是怎么放过一整类缺陷的

根因值得单独写一节，因为它会再犯。`tests/fixtures/mock_tushare_responses/` 里全是
**完整的 Tushare 帧**，`convert.ensure_columns` 没有任何列需要填，于是
**整个测试套件里没有一个渲染函数见过 `pd.NA`**。而迁移后生产环境的真实形状是：
行是真的，接口给不出的列全是 `pd.NA`。

三个缺失标记在布尔上下文里行为**互不相同**，这是那一整类缺陷的机理：
`None` 为假；`float('nan')` **为真**；`pd.NA` **抛** `TypeError: boolean value of NA
is ambiguous`。而 `str(pd.NA)` 是字面量 `"<NA>"`，为真，并且 `<`（0x3C）排在
所有数字（0x39）之上——落在日期列里会静默改变哪一行算「最新」。

已补：`tests/test_na_shaped_sections.py`（36 个测试）按每个接口的列契约、
只给身份列造出这种帧，跑完整 data pack，然后**断言渲染结果**而不是「有没有抛异常」
（因为 `assemble_data_pack` 吞异常，「没抛」什么都不证明）：不许出现「数据获取失败」
「计算失败」、不许有 `<NA>`、不许有裸 `nan`、17 个小节一个不少。它第一次跑就抓出
3 个真缺陷：§2/§11 的 `idxmax`、下面这条编造的审计风险、以及两个裸 `nan`。

**编造的风险比缺失的数据更糟。** §13 曾输出
`- [AUDIT_RISK|高] 审计意见非标准: <NA>` —— 调用点传的是 `str(pd.NA)`，
它为真且不在旧的排除表里，于是「没有审计意见」被编造成一条高风险。
而 `audit_result` 在 fuyao 根本没有对应端点（Phase 2 才从年报 PDF 来），
**缺失是常态**。已修：调用点传原始单元格，`check_audit_risk` 先 `is_missing`
再比对已知的「干净或未知」集合。

### 3.3 结构性缺口：不是 bug，是数据源没有

补零或用相似字段顶替，会让错的数伪装成对的数，比整段缺失危险得多。完整清单在
FUYAO_MIGRATION §4 / §7，这里只记最要紧的：

- **资产负债表缺 28 列**（`goodwill`、`inventories`、`st_borr`、`lt_borr`、
  `total_cur_liab`、`minority_int` …）→ **有息负债明细全无，EV / 净负债不可算**。
- **现金流缺折旧摊销三项** → **EBITDA / FCFF 不可重建**。
- **`fin_exp` 必须保持 NA。** fuyao 的 `interest_expenses` 落在 `interest_exp`；
  财务费用 = 利息支出 − 利息收入 + 汇兑损益 + 手续费，用利息支出顶替会高估，
  而 cost-of-debt 要除它。谁「顺手」填上 `fin_exp` 就引入了一个安静的错误。
- **无 `base_share`（分红基数股本）** → 分红总额与支付率只能走每股口径
  `DPS ÷ EPS`。§17.10 因此少了一条独立估计：法 1 与法 3 现在同式，
  唯一独立的一对是每股口径 vs 法 2 的现金流口径。§6 登记日永久为「—」。
- **分红报告期是日历启发式**（1–8 月 → 上年年报，9–12 月 → 当年中报），
  每行带 `_derived_end_date=True`。特别分红/按季分红会归错期；一个期间可能多行
  （中期+末期），消费方必须**累加而不是覆盖**。
- **选股器三处门槛变化**：市值门槛改用**流通市值**（全市场快照没有股本数，
  算不出总市值；沿用 `total_mv` 这个名字会是一次静默的定义变更）；
  换手率门槛**删除**；股息率门槛从 Tier 1 **下移**到 Tier 2 逐股重算。
  Tier 1 打分里的 `dv_weight` 是**重新分配**到 PE/PB 上，不是乘 0——
  乘 0 会压低每一个分数并改变谁能入选。

一句话代价：fuyao 撑得起**增长 / 盈利 / 现金流 / 估值倍数 / 长周期行情**这条主线，
撑不起**资产负债结构与有息负债 / EV** 这条副线。

### 3.4 上游异常与自检口径（已修，但值得记住形状）

- **`stock_basic` 返回 `code=1003`。** `asset_type` 是**闭合枚举**
  （`a-share` / `a-share-index` / `forex` / `fund-otc` / `fund-etf` / `fund-lof` /
  `fund-reits`），代码里曾传 Tushare 味的 `"stock"`。危险之处在于它**在响应里看不见**：
  `safe_call` 把数据类失败降级成空表，故障两层之后才以 `Universe: 0 stocks`
  出现，且没有报错。已修，并且断言下在**请求**上（两条目录路径各一条），
  因为断言在响应上的话，替身会照样应答。
- **`fina_indicator` 返回 `code=5003`。** 未发布的报告期本该回 `3002`（缺数据，
  客户端会吞），实测回的是 `5003`——可重试码，重试完抛出，**一次抛出把已发布的
  九年一起丢掉**。已修：`_get_per_item` 让单个报告期的失败只降级它自己；
  同时不再请求尚未结束的年度期间。
- **周线 `trade_date` 的那个 ❌ 是自检自己的口径问题。** 断言拿周线日期去交易日历
  交叉验证，但日历上游固定只覆盖近一年，而周线窗口是 400 天——早于日历起点的根
  被算成「不是真实交易日」。已修：早于 `calendar_start` 的部分明确标为不判定。
- **两个 ⚠️ 不是缺陷。** `FUYAO_RISK_FREE_SOURCE` / `FUYAO_RISK_FREE_ASOF` 在自检里
  注册为 `soft=True` 探针：fuyao 没有债券收益率曲线端点，Rf 只能是配置常量，
  ⚠️ 是在**要出处**而不是报错。填上即消，不填不影响跑通，但 §17 的超额类指标
  事后无法核对。
- **`INDEX_ID_MAP` 按构造不完整**（从示例页面提取，接口没公布字典）。未知 id
  只 `warn_once` 并跳过；本机首跑报了 1 个未收录 id，补映射即可，不补只是少几个指标。

### 3.5 工程债

- **`requirements.txt` 全是开区间**（`pandas>=1.5.0`），这正是「pandas 2 上验证过的
  套件跑在 pandas 3 上」的原因。**这是 §3.1③ 的制度性根因，不修就会再犯。**
- **仓库不在 git 下**，所有编辑不可逆，没有 diff 可看、没有 revert 可用。
- **`assemble_data_pack` 吞掉每一节的异常**（`except Exception` → 写进文档），
  §17 是「计算失败」，审计子节是一个裸 `pass`。这让报告永不崩溃，代价是**故障
  只能从渲染文本里观察**。所有新测试必须断言文本，不能断言「没抛异常」。
- **文档与线上错误码不一致**：`docs/api/README.md` 记「不带 Key」是 `2001`，
  线上实际返回 `2003 Missing X-api-key`——与拒绝一个 Key 同状态码同 code，
  只有 `message` 能区分。判据要取实际能区分的那一维。
- **11 个孤儿 fixture**（`hk_*` ×5、`us_*` ×6）零引用，因不在 git 下所以留着没删。
- **提示词侧没有内容级测试**，只有结构与占位符检查。

## 4. 未来安排

### 4.1 P0 —— ✅ 已完成（2026-09-05 本机按序复跑，四条全绿）

| 命令 | 文档预期 | 实测 |
| --- | --- | --- |
| `pytest tests\ -q` | 91 failed → 0 | **1069 passed / 0 failed / 3 skipped** |
| `fuyao_selfcheck.py --code 600519.SH` | ❌ 2 → 0 | **25 请求 · ✅ 97 · ❌ 0 · ⚠️ 0** |
| `tushare_collector.py --code 600887.SH` | 无「数据获取失败」/`<NA>` | **22,684 字节**，§2/§11 真实表格，失败标记 0 处 |
| `screener_core.py --tier1-only` | Universe 四位数而非 0 | **5567 → 过滤 2190 → 截取 200** |

过程记录：复跑会话继承到的环境快照里 Key 带尖括号（注册表实际值已干净，归因
修正见 §2.3 追记），命令行跑时以**进程内剥括号**过渡；Tier 1 另报一条已知
代价——上市日期无数据源，「上市满 3 年」过滤跳过，次新股可能混入结果
（FUYAO_MIGRATION §7.2 同款条目）。

### 4.2 P1 —— ✅ 已落地（2026-09-05）

1. **锁版本 ✅**：`requirements.txt` 全部钉死为本机实测版本（pandas 3.0.5 /
   numpy 2.5.2 / pyarrow 25.0.1 / requests 2.34.2 / pdfplumber 0.11.10 /
   pytest 9.1.1 等），文件头写明「不要改回 `>=`」。§3.1③ 的制度性根因就此关闭。
2. **放进 git ✅**：已 `git init` 并完成首次提交。`.gitignore` 原有规则已覆盖
   `.env` / `output/` / `.venv` / `*.pdf` / `Financial-API-main` 之外的运行产物，
   无需改动；仓库净重约 13 MB / 705 文件。
3. **编码回归 ✅**：新增 `tests/test_encoding_discipline.py`——AST 遍历第一方
   `.py` 的内建 `open()` / `io.open()` / `Path.read_text()` / `Path.write_text()`，
   文本模式必须显式 `encoding`（二进制模式豁免；`pdfplumber.open`/`fitz.open`
   这类二进制库函数与 vendored `Financial-API-main/` 有意排除；另设调用点数量
   下限，防止遍历本身失效时静默通过）。落地时顺手修掉 `tests/test_config.py`
   里 7 处 `write_text` 缺 `encoding`——这类调用点之前不在「13 处 open」的清点里。
4. **INDEX_ID_MAP ✅（无需补）**：本期自检报告明确「无未收录的 index_id」，
   早前的未收录 id（`fa_expand_ratio` 一类，见 `mapping.py` 注释）已在映射表。
5. **Rf 出处 ✅**：三件套齐全——`RATE=1.68`（沿用原环境变量值）、
   `SOURCE=中国债券信息网 财政部-中国国债收益率曲线（10年期）`、
   `ASOF=2026-09-04`。来源与数值经 WebSearch 核实（中债曲线 2026-09-04 十年期
   1.68%，与已配值吻合），自检 Rf 项由 ⚠️ 转 ✅。三变量落在 `.env`；
   `_SOURCE`/`_ASOF` 与系统环境变量不重名，不存在被覆盖问题。

### 4.3 P2 —— 数据完整度

1. **跑通一次带 PDF 的完整流程——Python 层已验，LLM 层待跑。** 2026-09-05 已用
   真实年报验证（600887 伊利 FY2025，巨潮直链，259 页）：`pdf_preprocessor`
   **11/11 章节命中**，四个新 id 的内容逐一核实——AUD 含完整意见段原文与关键
   审计事项（p.78-80；注意「标准无保留意见」在审计报告正文不逐字出现，意见类型
   由「公允反映了」句式表达，这正是 Phase 2B 要读的原文）、HLD 含前十名股东表
   与质押列（「质押」×8）、SEG 含分行业/分产品与毛利率、BUY 含回购/注销/用途。
   **尚未验的**：Phase 2B 的 LLM 提取与 Phase 3 报告合成（§7/§9/§15 与 §17.2 的 O
   真实落位），需跑一次带 PDF 的 `/turtle-analysis` 全流程确认。
2. **多股型态覆盖**：单只股票不能外推。ST 股、次新股、亏损股（`basic_eps ≤ 0`
   → 股数派生失败 → §2 市值整段为空）走的是别的分支，各挑一只跑一遍。
3. **交易时段跑一次自检**：`circ_mv ≤ total_mv` 是整条派生链**唯一的独立单位锚**
   （`circ_mv` 来自集合竞价，是全 API 唯一独立来源的市值），非交易时段快照为空
   会判 SKIP。这一条值得专门在盘中验一次。
4. **v2.0-rc 路线图**（README 里已列）：烟蒂策略接入 shared 模块 + 端到端调优。

### 4.4 明确不做

- **不做双 provider / 不做回退 Tushare。** 静默换源会让两种口径的数混进一份报告。
- **不用 WebSearch 补 ② 那四项。** 年报 PDF 可页码溯源，检索结果不能；
  用检索顶替是严格更差的选择（GAP_FILL_PLAN §2.2）。
- **不把质押线索变成数值**、不写入 §17、不作为否决门输入。
- **不测 `total_mv ≈ close × total_share`。** `total_mv` 就是这么算出来的，恒成立，
  测它等于什么都没测。真正的三角验证是 `derive.cross_check_total_share` 的第二条路
  （`pb_mrq × 权益 ÷ 价格`，20% 容差，两条路不共享输入）。
- **不给 `pre_close` 补 0。** 它是本地算的（历史端点不返回前收），最旧一根没有
  `pre_close` 是正确的。

## 5. 复现与追溯

- 本机 runbook 与故障排查表：[FUYAO_MIGRATION.md](FUYAO_MIGRATION.md) §9.1–§9.10，
  §3.1 那四类缺陷在 §9.9 各有一行。
- 字段级映射看 §4，降级清单看 §7，派生量的误差来源看 §6。
- 缺口补数为什么这么分工：[GAP_FILL_PLAN.md](GAP_FILL_PLAN.md)。
- 自检产物：`output\selfcheck\report.md` + 每个端点的 `{端点}.raw.json`，
  末尾附一份「已证 / 未证」清单。
- **Key 纪律**：Key 只走 `X-api-key` 请求头，所以落盘 `path` + `params` 是安全的；
  不入代码 / 提示词 / 日志 / 产物。自查用
  `python -c "from fuyao import describe_key_source; print(describe_key_source())"`
  （只报长度、来源、`sha256[:8]` 指纹），**不要用 `echo %HITHINK_FINANCE_API_KEY%`**。
