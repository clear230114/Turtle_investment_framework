"""烟蒂策略（静态价值型）Python 指标引擎 — v2.0-rc 接入。

对应 ciguttprepare/烟蒂股分析Prompt_v1.7.md 的三大支柱中所有 [COMPUTABLE] 部分：
支柱一 T0/T1/T2 资产垫、支柱二 FCF/资产烧损率、子类型 A 预筛与股息可持续性评分、
B/C 型的可算前置条件。策略规则原文见 strategies/cigarbutt/references/strategy_rules.md。

分工纪律与全仓一致：能算的绝不让模型猜。本模块产出 ``output/cigarbutt_metrics.md``，
Phase 3（LLM）只做支柱三兑现逻辑判定、Fact Check 定性项与报告组装，不重算任何数值。

数据接缝与 tushare_collector 完全一致：复用 TushareClient 的取数、限速与 TTL 磁盘缓存，
跑完 collector 之后本模块全部命中缓存，零额外请求。

fuyao 覆盖边界（诚实降级，绝不补零冒充）：
- 资产负债表无 ``tradable_fin_assets``（交易性金融资产）、无定期存款明细 → 现金池
  仅含 ``money_cap``，口径偏保守；
- 无 ``inventories``（存货）、无 ``oth_eqttools_pshol`` 类其他流动资产明细 → T2 按
  0 计入这两项，结果标注为**下界**；
- 无 ``st_borr``/``lt_borr``（有息负债）→ **T1 不可直接计算**，输出数学界：
  有息负债 ≤ 总负债 ⇒ T0 通过必蕴含 T1 通过；现金池/股本 ≥ T1_NAV ≥ T0_NAV。
- 合同负债（v1.7 特殊科目规则）在 fuyao 无源，跳过并标注。
"""

import argparse
import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import validate_stock_code  # noqa: E402
from format_utils import format_number, format_plain  # noqa: E402

# A股市场股息率门槛（v1.7 分市场标准；fuyao 仅覆盖 A 股）
DV_TTM_THRESHOLD_A = 4.0
PB_THRESHOLD = 0.5
MIN_DIVIDEND_YEARS = 5

# 资产烧损率 T 级阈值（通过 / 预警下沿 / 否决线），见 strategy_rules.md 支柱二
BURN_THRESHOLDS = {
    "T0": {"pass": 0.0, "warn_floor": -0.05, "veto": -0.05},
    "T1": {"pass": 0.05, "warn_floor": 0.0, "veto": 0.0},
    "T2": {"pass": 0.10, "warn_floor": 0.05, "veto": 0.05},
}

# T2 存货折扣系数（v1.7：白酒/消费品 0.8、一般制造 0.7、电子/时尚 0.5、在建地产 0.7）
DEFAULT_INVENTORY_FACTOR = 0.7


def _to_float(value: Any) -> Optional[float]:
    """NaN/<NA>/None → None；其余转 float。与派生链的缺失纪律一致。"""
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out):
        return None
    return out


# ---------------------------------------------------------------------------
# 支柱一：存量资产垫
# ---------------------------------------------------------------------------

def cash_pool(money_cap: Any) -> Optional[float]:
    """现金池（元）。fuyao 只有货币资金一个现金类科目，交易性金融资产与定期
    存款无源——现金池因此是下界，报告中必须带此标注。"""
    return _to_float(money_cap)


def t0_nav(cash: Optional[float], total_liab: Optional[float],
           shares: Optional[float]) -> Optional[float]:
    """T0_NAV = (现金池 − 总负债) / 总股本，元/股。"""
    if cash is None or total_liab is None or not shares:
        return None
    return (cash - total_liab) / shares


def t1_bounds(cash: Optional[float], total_liab: Optional[float],
              shares: Optional[float]) -> Tuple[Optional[float], Optional[float]]:
    """T1_NAV 的数学界（元/股）。

    有息负债不可直接计算，但 0 ≤ 有息负债 ≤ 总负债 恒成立，因此
    T0_NAV ≤ T1_NAV ≤ 现金池/股本。返回 (lower, upper)；任一输入缺失返回
    (None, None)。
    """
    if cash is None or total_liab is None or not shares:
        return (None, None)
    return ((cash - total_liab) / shares, cash / shares)


def t2_nav(cash: Optional[float], receivables: Any, inventories: Any,
           other_cur: Any, total_liab: Optional[float], shares: Optional[float],
           inventory_factor: float = DEFAULT_INVENTORY_FACTOR) -> Optional[float]:
    """T2_NAV（分项口径，下界）= (现金池 + 应收×0.85 + 存货×系数 + 其他流动×0.5 − 总负债) / 股本。

    fuyao 无存货与其他流动资产明细，对应项按 0 计入 → 结果是**下界**（真实 T2
    只会更高）。存货折扣系数按行业取值，默认一般制造业 0.7。
    """
    if cash is None or total_liab is None or not shares:
        return None
    recv = (_to_float(receivables) or 0.0) * 0.85
    inv = (_to_float(inventories) or 0.0) * inventory_factor
    oth = (_to_float(other_cur) or 0.0) * 0.5
    return (cash + recv + inv + oth - total_liab) / shares


def t2_nav_wide(total_cur_assets: Any, total_liab: Optional[float],
                shares: Optional[float]) -> Optional[float]:
    """T2_NAV（流动资产口径，上界）= (流动资产合计 − 总负债) / 股本。

    这是 v1.7 分级表里 T2 的判定口径（「流动资产 − 总负债 > 市值」），存货等
    全部按 1.0 计 → 对高存货行业偏乐观。真实 T2 ∈ [分项下界, 本口径]，
    两端一起看才有区分度：连上界都不覆盖股价的标的无需再看。
    """
    tca = _to_float(total_cur_assets)
    if tca is None or total_liab is None or not shares:
        return None
    return (tca - total_liab) / shares


def tier_status(price: Optional[float], t0: Optional[float],
                t1_low: Optional[float], t1_high: Optional[float],
                t2: Optional[float]) -> Dict[str, str]:
    """三级资产垫判定（判定标准：X_NAV > 股价，即「清算价值高于市值」）。

    - T0：直接判定。
    - T1：不可直接计算。T0 通过 ⇒ T1 必通过（有息负债 ≤ 总负债）；T0 未通过时，
      若上界 现金池/股本 ≤ 股价 → T1 必不通过；否则「无法确认」。
    - T2：直接判定（fuyao 口径为下界）。
    最终分级取最严的「通过」级；T1 无法确认时按下一级保守归类并标注。
    """
    out: Dict[str, str] = {"T0": "无法判定", "T1": "无法判定", "T2": "无法判定",
                           "tier": "无资产垫等级", "notes": []}
    if price is None:
        out["notes"].append("股价缺失，三级均无法判定")
        return out

    if t0 is not None:
        out["T0"] = "通过" if t0 > price else "未通过"

    if out["T0"] == "通过":
        out["T1"] = "通过（由 T0 蕴含）"
        out["tier"] = "T0"
    elif t1_low is not None and t1_high is not None:
        if t1_high <= price:
            out["T1"] = "未通过（上界仍低于股价）"
        else:
            out["T1"] = "无法确认（有息负债无源，介于通过与未通过之间）"

    if t2 is not None:
        out["T2"] = "通过" if t2 > price else "未通过"

    if out["tier"] != "T0":
        if out["T2"] == "通过":
            out["tier"] = "T2"
            if out["T1"].startswith("无法确认"):
                out["notes"].append("T1 无法确认，按 T2 保守归类")
        elif out["T2"] == "未通过" and out["T1"].startswith("未通过"):
            out["tier"] = "无资产垫等级"
        else:
            out["tier"] = "无资产垫等级（T1 待有息负债数据确认）"
    return out


# ---------------------------------------------------------------------------
# 支柱二：低维持运营开支
# ---------------------------------------------------------------------------

def free_cash_flow(ocf: Any, capex: Any) -> Optional[float]:
    """FCF = 经营性现金流 − 资本性开支（c_pay_acq_const_fiolta，取绝对值）。"""
    ocf_f, capex_f = _to_float(ocf), _to_float(capex)
    if ocf_f is None or capex_f is None:
        return None
    return ocf_f - abs(capex_f)


def burn_rate(fcf_value: Optional[float], nav_per_share: Optional[float],
              shares: Optional[float]) -> Optional[float]:
    """资产烧损率 = FCF / (对应 T 级 NAV × 总股本)。分母为资产垫金额（元）。"""
    if fcf_value is None or nav_per_share is None or not shares:
        return None
    cushion = nav_per_share * shares
    if cushion == 0 or not math.isfinite(cushion):
        return None
    return fcf_value / cushion


def burn_verdict(rate: Optional[float], tier: str) -> str:
    """按 T 级分层判定烧损率（BURN_THRESHOLDS：通过/预警/否决）。"""
    if rate is None or tier not in BURN_THRESHOLDS:
        return "无法判定"
    th = BURN_THRESHOLDS[tier]
    if rate >= th["pass"]:
        return "通过"
    if rate > th["veto"]:
        return "预警"
    return "否决"


def pillar2_pass(fcf_positive: Optional[bool], burn_ok: Optional[bool],
                 ocf_3y_positive: Optional[bool]) -> Optional[bool]:
    """支柱二通过条件：三选二。任两项成立即通过。

    未知（None）不参与计数——「一真一假一未知」既不能判通过也不能判失败，
    返回 None（无法判定）。把未知当 False 计入就是让"不知道"冒充"确实失败"。
    """
    flags = [f for f in (fcf_positive, burn_ok, ocf_3y_positive) if f is not None]
    if not flags:
        return None
    passes = sum(1 for f in flags if f)
    fails = len(flags) - passes
    if passes >= 2:
        return True
    if fails >= 2:
        return False
    return None


def fcf_conversion(fcf_value: Optional[float], net_profit: Any) -> Optional[float]:
    """FCF 转换率 = FCF / 净利润（>0.8 优，<0.5 利润质量差）。"""
    np_f = _to_float(net_profit)
    if fcf_value is None or np_f is None or np_f == 0:
        return None
    return fcf_value / np_f


# ---------------------------------------------------------------------------
# 子类型 A：高股息破净型
# ---------------------------------------------------------------------------

def div_per_share_by_year(div_df: pd.DataFrame) -> Dict[int, float]:
    """按年度累加每股派息（元/股，税前口径 cash_div_tax）。

    fuyao 的分红事件流里一个日历年可能有多行（中期+末期），消费方必须**累加
    而不是覆盖**（与 derive 的纪律一致）。只统计已实施且派息 > 0 的事件。
    collector 的 get_dividends 存储帧用 ``cash_div_tax`` 列（无 ``cash_div``），
    这里两者都认，保证独立取数与复用存储两种路径都工作。
    """
    out: Dict[int, float] = {}
    if div_df is None or div_df.empty:
        return out
    for _, row in div_df.iterrows():
        if str(row.get("div_proc", "")) != "实施":
            continue
        dps = _to_float(row.get("cash_div_tax"))
        if dps is None:
            dps = _to_float(row.get("cash_div"))
        if dps is None or dps <= 0:
            continue
        end_date = str(row.get("end_date", ""))
        if len(end_date) < 4 or not end_date[:4].isdigit():
            continue
        year = int(end_date[:4])
        out[year] = out.get(year, 0.0) + dps
    return out


def dividend_streak(dps_by_year: Dict[int, float], latest_year: Optional[int]) -> Optional[int]:
    """连续派息年数：从最新有派息的年度往前数，遇到断档即停。"""
    if not dps_by_year:
        return None
    if latest_year is None:
        latest_year = max(dps_by_year)
    streak = 0
    year = latest_year
    while year in dps_by_year and dps_by_year[year] > 0:
        streak += 1
        year -= 1
    return streak


def dividend_cagr_pct(dps_by_year: Dict[int, float], years: int = 5) -> Optional[float]:
    """近 N 年股息 CAGR（%）。首尾任一缺失或非正 → None（不猜）。"""
    if len(dps_by_year) < 2:
        return None
    latest = max(dps_by_year)
    base = dps_by_year.get(latest - years + 1)
    if not base or base <= 0 or not dps_by_year.get(latest):
        return None
    return ((dps_by_year[latest] / base) ** (1 / (years - 1)) - 1) * 100


def dv_ttm_from_events(div_df: pd.DataFrame, price: Any,
                       asof: Optional[str] = None) -> Optional[float]:
    """TTM 股息率（%）= 最近 12 个月已实施除权事件的每股派息合计 ÷ 现价。

    fuyao 的 daily_basic 无 dv_ttm（无源，见 fuyao_selfcheck 的 ⚠️ 清单），但分红
    事件流 + 现价都有——按事件流的 ex_date 滚动 12 个月派生，口径在报告中标注
    为「事件流派生」而非接口值。
    """
    price_f = _to_float(price)
    if div_df is None or div_df.empty or not price_f:
        return None
    now = pd.Timestamp(asof) if asof else pd.Timestamp.now()
    total = 0.0
    for _, row in div_df.iterrows():
        if str(row.get("div_proc", "")) != "实施":
            continue
        ex = pd.to_datetime(str(row.get("ex_date", "")), errors="coerce")
        if pd.isna(ex):
            continue
        days = (now - ex).days
        if 0 <= days <= 365:
            dps = _to_float(row.get("cash_div_tax"))
            if dps is None:
                dps = _to_float(row.get("cash_div"))
            total += dps or 0.0
    if total <= 0:
        return None
    return total / price_f * 100


def a_type_prescreen(dv_ttm: Any, pb: Any, streak: Optional[int]) -> Dict[str, Any]:
    """A 型核心条件（全部满足才算成立，硬性门槛，任一不达标即不成立）。"""
    dv, pb_f = _to_float(dv_ttm), _to_float(pb)
    cond_dv = dv is not None and dv >= DV_TTM_THRESHOLD_A
    cond_pb = pb_f is not None and pb_f <= PB_THRESHOLD
    cond_streak = streak is not None and streak >= MIN_DIVIDEND_YEARS
    reasons = []
    if not cond_dv:
        reasons.append(f"股息率 {'缺失' if dv is None else f'{dv:.2f}%'} < 门槛 {DV_TTM_THRESHOLD_A}%")
    if not cond_pb:
        reasons.append(f"PB {'缺失' if pb_f is None else f'{pb_f:.2f}'} > 门槛 {PB_THRESHOLD}")
    if not cond_streak:
        reasons.append(f"连续派息 {'缺失' if streak is None else f'{streak}年'} < {MIN_DIVIDEND_YEARS}年")
    return {
        "core_pass": cond_dv and cond_pb and cond_streak,
        "conditions": {"dv_ttm": dv, "pb": pb_f, "streak": streak},
        "fail_reasons": reasons,
    }


def dividend_score(streak: Optional[int], payout_pct: Optional[float],
                   fcf_cover: Optional[float], div_cagr: Optional[float],
                   interest_bearing_ratio: Optional[float]) -> Dict[str, Any]:
    """股息可持续性评分（v1.7 五维度，每项 0-2 分）。

    fuyao 无有息负债明细 → 「负债压力」维度不可计算，**不计入总分**（总分上限
    8 而非 10），绝不给 0 分冒充「危险」——0 分是测量，NA 是不知道。
    """
    dims: List[Tuple[str, Optional[int], str]] = []

    if streak is None:
        dims.append(("派息年限", None, "无分红事件"))
    elif streak >= 10:
        dims.append(("派息年限", 2, f"连续{streak}年"))
    elif streak >= 5:
        dims.append(("派息年限", 1, f"连续{streak}年"))
    else:
        dims.append(("派息年限", 0, f"连续{streak}年"))

    if payout_pct is None:
        dims.append(("派息率", None, "无源（EPS 或 DPS 缺失）"))
    elif 30 <= payout_pct <= 60:
        dims.append(("派息率", 2, f"{payout_pct:.1f}%"))
    elif 20 <= payout_pct <= 80:
        dims.append(("派息率", 1, f"{payout_pct:.1f}%"))
    else:
        dims.append(("派息率", 0, f"{payout_pct:.1f}%"))

    if fcf_cover is None:
        dims.append(("FCF覆盖", None, "FCF 或股息缺失"))
    elif fcf_cover > 1.2:
        dims.append(("FCF覆盖", 2, f"{fcf_cover:.2f}"))
    elif fcf_cover >= 0.8:
        dims.append(("FCF覆盖", 1, f"{fcf_cover:.2f}"))
    else:
        dims.append(("FCF覆盖", 0, f"{fcf_cover:.2f}"))

    if div_cagr is None:
        dims.append(("股息增长", None, "首尾年份不完整"))
    elif div_cagr > 3:
        dims.append(("股息增长", 2, f"CAGR {div_cagr:.1f}%"))
    elif div_cagr >= 0:
        dims.append(("股息增长", 1, f"CAGR {div_cagr:.1f}%"))
    else:
        dims.append(("股息增长", 0, f"CAGR {div_cagr:.1f}%"))

    # 负债压力：fuyao 无有息负债明细，本维度恒为不可计算（不计入总分）
    dims.append(("负债压力", None, "无源（fuyao 无有息负债明细）"))

    scored = [s for _, s, _ in dims if s is not None]
    max_score = 2 * len([1 for _, s, _ in dims if s is not None])
    total = sum(scored) if scored else 0
    return {"total": total, "max": max_score, "dims": dims}


# ---------------------------------------------------------------------------
# 子类型 B/C 可算前置
# ---------------------------------------------------------------------------

def net_cash_proxy(cash: Optional[float], total_liab: Optional[float]) -> Optional[float]:
    """净现金代理（总负债口径，元）。

    v1.7 B 型条件 4 的「净现金」按有息负债口径定义；fuyao 只有总负债口径——
    本值是**保守下界**（真实净现金 ≥ 本值），标注后可用。
    """
    if cash is None or total_liab is None:
        return None
    return cash - total_liab


def c2_safety_pad(t_nav: Optional[float], price: Optional[float]) -> Optional[bool]:
    """C2 估值安全垫：NAV/市值 ≥ 1.5（等价于 T_NAV ≥ 1.5 × 股价）。"""
    if t_nav is None or not price:
        return None
    return t_nav >= 1.5 * price


# ---------------------------------------------------------------------------
# 渲染与主流程
# ---------------------------------------------------------------------------

def _fmt_yi(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value / 1e8:,.2f} 亿"


def _fmt_nav(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.3f} 元/股"


class CigarButtAnalyzer:
    """取数复用 TushareClient（缓存兼容），计算全部 [COMPUTABLE] 指标。"""

    def __init__(self, ts_code: str, client=None):
        self.ts_code = ts_code
        self.client = client
        self._store: Dict[str, pd.DataFrame] = {}
        self.metrics: Dict[str, Any] = {}

    # --- 取数（全部命中 collector 的 TTL 缓存） ---

    def fetch(self) -> None:
        from tushare_collector import TushareClient  # 本地导入避免环
        self.client = self.client or TushareClient()
        c = self.client
        c.get_basic_info(self.ts_code)
        c.get_income(self.ts_code)
        c.get_balance_sheet(self.ts_code)
        c.get_cashflow(self.ts_code)
        c.get_dividends(self.ts_code)
        self._store = dict(c._store)

        # 两个补充取数（各 1 次请求，之后走缓存）：
        # 1) get_basic_info 的 daily_basic 字段集不含股息率 → 单独取；
        # 2) get_dividends 只保留最近 5 个年度（§6 展示够用），但 A 型「派息年限
        #    ≥10 年」评分需要更长窗口 → 独立取全量事件流。
        self._store["cigarbutt_daily"] = c._cached_call(
            "daily_basic", ts_code=self.ts_code,
            fields="ts_code,trade_date,dv_ttm,dv_ratio")
        self._store["dividends_full"] = c._cached_call(
            "dividend", ts_code=self.ts_code,
            fields="ts_code,end_date,div_proc,cash_div_tax,cash_div,ex_date")

    # --- 计算 ---

    def compute(self) -> Dict[str, Any]:
        m: Dict[str, Any] = {"ts_code": self.ts_code}

        basic = self._store.get("basic_info")
        if basic is not None and not basic.empty:
            d = basic.iloc[0]
            m["price"] = _to_float(d.get("close"))
            m["pb"] = _to_float(d.get("pb"))
            m["shares"] = (_to_float(d.get("total_share")) or 0) * 1e4  # 万股 → 股
            m["total_mv"] = _to_float(d.get("total_mv"))  # 万元
            m["trade_date"] = str(d.get("trade_date", ""))
        else:
            m["price"] = m["pb"] = m["shares"] = m["total_mv"] = None
            m["trade_date"] = ""
        dv_daily = self._store.get("cigarbutt_daily")
        if dv_daily is not None and not dv_daily.empty:
            dv_row = dv_daily.sort_values("trade_date", ascending=False).iloc[0]
            m["dv_ttm_interface"] = _to_float(dv_row.get("dv_ttm"))
        else:
            m["dv_ttm_interface"] = None
        # fuyao 的 dv_ttm 无源 → 从分红事件流派生（接口值仅作交叉参考，恒为 NA）
        div_full = self._store.get("dividends_full")
        m["dv_ttm"] = dv_ttm_from_events(div_full, m["price"])

        bs = self._latest(self._store.get("balance_sheet"))
        m["bs_period"] = str(bs.get("end_date", "")) if bs is not None else ""
        cash = cash_pool(bs.get("money_cap")) if bs is not None else None
        total_liab = _to_float(bs.get("total_liab")) if bs is not None else None
        receivables = _to_float(bs.get("accounts_receiv")) if bs is not None else None
        m["cash"] = cash
        m["total_liab"] = total_liab
        m["receivables"] = receivables
        # inventories / other_cur 在 fuyao 无源 → 传 None，T2 内按 0 计
        m["t0"] = t0_nav(cash, total_liab, m["shares"])
        m["t1_low"], m["t1_high"] = t1_bounds(cash, total_liab, m["shares"])
        m["t2"] = t2_nav(cash, receivables, None, None, total_liab, m["shares"])
        total_cur_assets = _to_float(bs.get("total_cur_assets")) if bs is not None else None
        m["total_cur_assets"] = total_cur_assets
        m["t2_wide"] = t2_nav_wide(total_cur_assets, total_liab, m["shares"])
        # T2 分级判定用流动资产口径（v1.7 分级表定义）；分项口径作保守下界并列展示。
        # 真实 T2 ∈ [t2, t2_wide]，两端夹逼——上界都不通过的标的无须再看。
        m["tier"] = tier_status(m["price"], m["t0"], m["t1_low"], m["t1_high"], m["t2_wide"])
        m["net_cash_proxy"] = net_cash_proxy(cash, total_liab)
        m["c2_pad_t2"] = c2_safety_pad(m["t2"], m["price"])

        # 支柱二：FCF。v1.7 通过条件①定义为「最近一个完整财年」→ 主计算取最新
        # 年末期；中期/季度行仅作对比参考展示（是否年化 ×2 由 Phase 3 决定并标注）。
        cf = self._store.get("cashflow")
        annual_rows, interim_rows = [], []
        if cf is not None and not cf.empty:
            for _, row in cf.sort_values("end_date", ascending=False).iterrows():
                entry = {"end_date": str(row.get("end_date", "")),
                         "fcf": free_cash_flow(row.get("n_cashflow_act"),
                                               row.get("c_pay_acq_const_fiolta"))}
                if entry["end_date"].endswith("1231"):
                    annual_rows.append(entry)
                else:
                    interim_rows.append(entry)
            annual_rows = annual_rows[:4]
            interim_rows = interim_rows[:2]
        m["fcf_annual_rows"] = annual_rows
        m["fcf_interim_rows"] = interim_rows
        m["annual_period"] = annual_rows[0]["end_date"] if annual_rows else ""
        latest_fcf = annual_rows[0]["fcf"] if annual_rows else None
        m["latest_fcf"] = latest_fcf

        tier_label = m["tier"]["tier"]
        tier_key = tier_label.split("（")[0] if tier_label.startswith("T") else None
        if tier_key and tier_key not in BURN_THRESHOLDS:
            tier_key = None
        nav_for_burn = {"T0": m["t0"], "T1": m["t1_low"], "T2": m["t2"]}.get(tier_key)
        m["burn"] = burn_rate(latest_fcf, nav_for_burn, m["shares"])
        m["burn_verdict"] = burn_verdict(m["burn"], tier_key or "T2")
        m["burn_tier_used"] = tier_key or "T2(下界)"

        # 利润端同样取最新完整财年，保证与 FCF 同期配对（禁止跨期混用）
        income_annual = self._latest_annual(self._store.get("income"))
        m["inc_period"] = str(income_annual.get("end_date", "")) if income_annual is not None else ""
        m["basic_eps"] = _to_float(income_annual.get("basic_eps")) if income_annual is not None else None
        net_profit = _to_float(income_annual.get("n_income_attr_p")) if income_annual is not None else None
        m["net_profit"] = net_profit
        m["fcf_conv"] = fcf_conversion(latest_fcf, net_profit)

        ocf_flags = []
        if cf is not None and not cf.empty:
            annual_ocf = cf[cf["end_date"].astype(str).str.endswith("1231")] \
                .sort_values("end_date", ascending=False).head(3)
            for _, row in annual_ocf.iterrows():
                v = _to_float(row.get("n_cashflow_act"))
                ocf_flags.append(v is not None and v > 0)
        m["ocf_3y_positive"] = (all(ocf_flags) and len(ocf_flags) == 3) if ocf_flags else None
        fcf_positive = latest_fcf is not None and latest_fcf > 0
        burn_ok = m["burn_verdict"] == "通过" if m["burn"] is not None else None
        m["pillar2"] = pillar2_pass(fcf_positive, burn_ok, m["ocf_3y_positive"])

        # 子类型 A 预筛与评分（全量分红事件流，突破 §6 的 5 年展示窗口）
        div_frame = self._store.get("dividends_full")
        if div_frame is None or div_frame.empty:
            div_frame = self._store.get("dividends")
        dps_by_year = div_per_share_by_year(div_frame)
        m["dps_by_year"] = dps_by_year
        latest_div_year = max(dps_by_year) if dps_by_year else None
        m["div_streak"] = dividend_streak(dps_by_year, latest_div_year)
        m["div_cagr"] = dividend_cagr_pct(dps_by_year)
        annual_year = int(m["annual_period"][:4]) if m["annual_period"][:4].isdigit() else None
        inc_year = int(m["inc_period"][:4]) if m["inc_period"][:4].isdigit() else None
        m["latest_dps"] = dps_by_year.get(inc_year or annual_year) if (inc_year or annual_year) else None
        try:
            from fuyao.derive import payout_ratio
            m["payout_pct"] = payout_ratio(m["latest_dps"], m["basic_eps"])
        except Exception:
            m["payout_pct"] = None
        annual_fcf_year = int(m["annual_period"][:4]) if m["annual_period"][:4].isdigit() else None
        annual_dps = dps_by_year.get(annual_fcf_year) if annual_fcf_year else None
        # FCF 股息覆盖率 = FCF ÷ 股息总额；股息总额 = DPS × 股数（除号必须带括号，
        # 否则变成 (FCF÷DPS)×股数，量级爆炸）
        m["fcf_cover"] = (latest_fcf / (annual_dps * m["shares"])
                          if latest_fcf and annual_dps and annual_dps > 0 and m["shares"]
                          else None)
        m["a_type"] = a_type_prescreen(m["dv_ttm"], m["pb"], m["div_streak"])
        m["div_score"] = dividend_score(m["div_streak"], m["payout_pct"],
                                        m["fcf_cover"], m["div_cagr"], None)

        # C 型估值安全垫（NAV/市值）
        m["nav_to_mv_t2"] = (m["t2"] / m["price"]) if (m["t2"] is not None and m["price"]) else None
        self.metrics = m
        return m

    @staticmethod
    def _latest(df: Optional[pd.DataFrame]) -> Optional[pd.Series]:
        if df is None or df.empty:
            return None
        return df.sort_values("end_date", ascending=False).iloc[0]

    @staticmethod
    def _latest_annual(df: Optional[pd.DataFrame]) -> Optional[pd.Series]:
        if df is None or df.empty:
            return None
        annual = df[df["end_date"].astype(str).str.endswith("1231")]
        if annual.empty:
            return None
        return annual.sort_values("end_date", ascending=False).iloc[0]

    # --- 渲染 ---

    def render(self) -> str:
        m = self.metrics
        lines: List[str] = []
        ap = lines.append
        ap(f"# 烟蒂指标包：{self.ts_code}")
        ap("")
        ap("> 产出：scripts/cigarbutt_metrics.py（全部 [COMPUTABLE] 指标，Python 确定性计算）")
        ap("> 数据期次与单位逐项标注；fuyao 无源科目显式列出，绝无补零。Phase 3 直接引用，不得重算。")
        ap("")
        ap("## CB.1 支柱一：存量资产垫（T0/T1/T2）")
        ap("")
        ap(f"- 数据期次（资产负债表）：{m['bs_period']}；股价 {format_plain(m['price'])} 元（{m['trade_date']}）")
        ap(f"- 现金池 = 货币资金 {_fmt_yi(m['cash'])}"
           "（⚠️ fuyao 无交易性金融资产/定期存款明细，现金池为下界）")
        shares_wan = (m["shares"] or 0) / 1e4
        ap(f"- 总负债 = {_fmt_yi(m['total_liab'])}；总股本 = {format_number(shares_wan, divider=1, decimals=0)} 万股")
        ap(f"- **T0_NAV = (现金池 − 总负债) ÷ 股本 = {_fmt_nav(m['t0'])}**")
        ap(f"- T1_NAV 不可直接计算（fuyao 无短期/长期借款明细）。数学界："
           f"[{_fmt_nav(m['t1_low'])}, {_fmt_nav(m['t1_high'])}]"
           "（有息负债 ≤ 总负债 ⇒ T0 通过必蕴含 T1 通过）")
        ap(f"- **T2_NAV（分项下界） = (现金池 + 应收×0.85 − 总负债) ÷ 股本 = {_fmt_nav(m['t2'])}**"
           "（⚠️ 存货/其他流动资产无源按 0 计，真实 T2 只会更高）")
        ap(f"- **T2_NAV（流动资产口径） = (流动资产 {_fmt_yi(m.get('total_cur_assets'))} − 总负债) ÷ 股本 = {_fmt_nav(m.get('t2_wide'))}**"
           "（v1.7 分级表口径，存货未打折——真实 T2 介于分项下界与本口径之间，分级判定取本口径）")
        ap(f"- 判定：T0 {m['tier']['T0']}；T1 {m['tier']['T1']}；T2 {m['tier']['T2']}")
        ap(f"- **资产垫分级：{m['tier']['tier']}**"
           + ("".join(f"（{n}）" for n in m["tier"]["notes"])))
        ap(f"- 净现金代理（总负债口径，保守下界）= {_fmt_yi(m['net_cash_proxy'])}")
        ap(f"- C2 估值安全垫（T2_NAV ≥ 1.5×股价）："
           f"{m['c2_pad_t2'] if m['c2_pad_t2'] is not None else '无法判定'}")
        ap("")
        ap("## CB.2 支柱二：低维持运营开支")
        ap("")
        ap("**完整财年（主计算口径，v1.7 条件①定义为完整财年）**：")
        ap("")
        ap("| 财年 | FCF（百万元） |")
        ap("|:-------|------------:|")
        for row in m["fcf_annual_rows"]:
            f = row["fcf"]
            f_str = "—" if f is None else f"{f / 1e6:,.1f}"
            ap(f"| {row['end_date']} | {f_str} |")
        if m["fcf_interim_rows"]:
            ap("")
            ap("中期参考（未年化；是否按 ×2 年化由 Phase 3 决定并标注季节性偏差）：")
            ap("")
            ap("| 报告期 | FCF（百万元） |")
            ap("|:-------|------------:|")
            for row in m["fcf_interim_rows"]:
                f = row["fcf"]
                f_str = "—" if f is None else f"{f / 1e6:,.1f}"
                ap(f"| {row['end_date']} | {f_str} |")
        ap("")
        burn_pct = "—" if m["burn"] is None else f"{m['burn'] * 100:.1f}%"
        conv_str = "—" if m["fcf_conv"] is None else f"{m['fcf_conv']:.2f}"
        ap(f"- 最新完整财年（{m['annual_period']}）FCF = {_fmt_yi(m['latest_fcf'])}")
        ap(f"- 资产烧损率（按 {m['burn_tier_used']} 口径）= {burn_pct} → 判定：{m['burn_verdict']}")
        ap(f"- FCF 转换率 = {conv_str}（FCF ÷ 归母净利润）")
        ap(f"- 近3年经营现金流均为正：{m['ocf_3y_positive']}")
        ap(f"- **支柱二三选二判定：{m['pillar2']}**")
        ap("")
        ap("## CB.3 子类型 A：高股息破净型预筛")
        ap("")
        a = m["a_type"]
        ap(f"- 股息率(TTM，事件流派生) = {format_plain(None if m['dv_ttm'] is None else round(m['dv_ttm'], 2))}%（门槛 ≥ {DV_TTM_THRESHOLD_A}%）")
        ap(f"- PB = {format_plain(m['pb'])}（门槛 ≤ {PB_THRESHOLD}）")
        ap(f"- 连续派息 = {m['div_streak']} 年（门槛 ≥ {MIN_DIVIDEND_YEARS} 年）")
        ap(f"- **A 型核心条件：{'全部满足' if a['core_pass'] else '不成立'}**")
        for r in a["fail_reasons"]:
            ap(f"  - 不达标：{r}")
        ap(f"- 最新年度每股派息 = {format_plain(m['latest_dps'])} 元（{m['inc_period'][:4] if m['inc_period'] else '—'} 财年）")
        payout_str = "—" if m["payout_pct"] is None else f"{round(m['payout_pct'], 1)}"
        cover_str = "—" if m["fcf_cover"] is None else f"{round(m['fcf_cover'], 2)}"
        ap(f"- 派息率（DPS÷EPS）= {payout_str}%")
        ap(f"- FCF 股息覆盖率 = {cover_str}")
        ap("")
        sc = m["div_score"]
        ap(f"股息可持续性评分：**{sc['total']} / {sc['max']}**"
           + ("（「负债压力」维度因 fuyao 无有息负债明细不计入总分，非 0 分）" if sc["max"] < 10 else ""))
        ap("")
        ap("| 维度 | 得分 | 说明 |")
        ap("|:-----|:---:|:-----|")
        for name, score, note in sc["dims"]:
            ap(f"| {name} | {'—' if score is None else score} | {note} |")
        ap("")
        ap("## CB.4 子类型 B/C 可算前置")
        ap("")
        ap(f"- B 型条件4（净现金 > 0，总负债口径保守下界）：{_fmt_yi(m['net_cash_proxy'])}"
           "——真实净现金 ≥ 此值")
        nav_mv_str = "—" if m["nav_to_mv_t2"] is None else f"{m['nav_to_mv_t2']:.2f}x"
        ap(f"- C2 估值安全垫 NAV/市值（T2 口径）= {nav_mv_str}"
           "（≥1.5x 为硬性门槛之一）")
        ap(f"- SOTP 所需的子公司名单/持股比例/市值：fuyao 无源 → Phase 1B WebSearch 补线索")
        ap("")
        ap("## CB.5 fuyao 无源科目清单（本包缺失但策略需要的）")
        ap("")
        for item in ("交易性金融资产 / 定期存款（现金池上游）", "存货 / 其他流动资产（T2 完整口径）",
                     "短期借款 / 长期借款 / 租赁负债（T1 精确口径）", "合同负债（特殊科目规则）",
                     "有息负债率（A 型评分「负债压力」维度）"):
            ap(f"- {item}")
        ap("")
        ap(f"*数据期次：资产负债表/利润表/现金流 {m['bs_period']} / {m['inc_period']}；"
           f"行情 {m['trade_date']}。全部数值可由 data_pack §3/§4/§5/§6/§1 复算。*")
        return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="烟蒂策略 Python 指标引擎（T0/T1/T2 资产垫 + FCF + 子类型A预筛）")
    parser.add_argument("--code", required=True, help="A 股代码，如 600887.SH 或 600887")
    parser.add_argument("--output", default="output/cigarbutt_metrics.md",
                        help="输出路径（默认 output/cigarbutt_metrics.md）")
    args = parser.parse_args(argv)

    ts_code = validate_stock_code(args.code)
    analyzer = CigarButtAnalyzer(ts_code)
    analyzer.fetch()
    analyzer.compute()
    text = analyzer.render()

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Output written to {args.output}")
    print(f"File size: {len(text.encode('utf-8')):,} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
