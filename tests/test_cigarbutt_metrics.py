"""烟蒂策略 Python 指标引擎的单元测试。

覆盖 scripts/cigarbutt_metrics.py 的全部纯函数与一个离线集成用例（注入假
TushareClient，不打网络）。数值口径对照 strategies/cigarbutt/references/strategy_rules.md
与 ciguttprepare/烟蒂股分析Prompt_v1.7.md 的原始公式。
"""

import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import cigarbutt_metrics as cb  # noqa: E402


# --- 缺失值纪律 ---

class TestToFloat:
    def test_none_and_nan_are_missing(self):
        assert cb._to_float(None) is None
        assert cb._to_float(float("nan")) is None
        assert cb._to_float(np.nan) is None
        assert cb._to_float(pd.NA) is None

    def test_strings_and_numbers(self):
        assert cb._to_float("12.5") == 12.5
        assert cb._to_float(3) == 3.0


# --- 支柱一 ---

class TestPillar1:
    def test_cash_pool_ignores_junk(self):
        assert cb.cash_pool(1.5e9) == 1.5e9
        assert cb.cash_pool("<NA>") is None

    def test_t0_nav(self):
        # 现金 20 亿、总负债 15 亿、股本 10 亿股 → 每股净现金 0.5 元
        assert cb.t0_nav(2e9, 1.5e9, 1e9) == pytest.approx(0.5)

    def test_t0_nav_missing_inputs(self):
        assert cb.t0_nav(None, 1.5e9, 1e9) is None
        assert cb.t0_nav(2e9, None, 1e9) is None
        assert cb.t0_nav(2e9, 1.5e9, 0) is None

    def test_t1_bounds_bracket_t0_and_cash(self):
        low, high = cb.t1_bounds(2e9, 1.5e9, 1e9)
        assert low == pytest.approx(0.5)          # = T0_NAV
        assert high == pytest.approx(2.0)         # 现金池/股本
        assert low <= high

    def test_t1_bounds_missing(self):
        assert cb.t1_bounds(None, None, None) == (None, None)

    def test_t2_nav_counts_receivables_discount_and_treats_missing_as_zero(self):
        # 现金 10 亿 + 应收 2 亿×0.85 + (存货无源→0) − 总负债 8 亿 = 2.85 亿 → 0.285 元/股
        got = cb.t2_nav(1e9, 2e8, None, None, 8e8, 1e9)
        assert got == pytest.approx((1e9 + 2e8 * 0.85 - 8e8) / 1e9)

    def test_t2_nav_inventory_factor(self):
        got = cb.t2_nav(0, 0, 1e8, None, 0, 1e9, inventory_factor=0.6)
        assert got == pytest.approx(1e8 * 0.6 / 1e9)

    def test_tier_t0_pass_implies_t1(self):
        # 股价 0.4 < T0_NAV 0.5 → T0 通过，T1 由 T0 蕴含
        out = cb.tier_status(0.4, t0=0.5, t1_low=0.5, t1_high=2.0, t2=0.9)
        assert out["T0"] == "通过"
        assert out["T1"] == "通过（由 T0 蕴含）"
        assert out["tier"] == "T0"

    def test_tier_t0_fail_t1_vetoed_by_upper_bound(self):
        # 上界 现金池/股本 0.3 ≤ 股价 0.4 → T1 必不通过；T2 通过 → 归 T2
        out = cb.tier_status(0.4, t0=0.1, t1_low=0.1, t1_high=0.3, t2=0.6)
        assert out["T0"] == "未通过"
        assert out["T1"] == "未通过（上界仍低于股价）"
        assert out["T2"] == "通过"
        assert out["tier"] == "T2"

    def test_tier_t1_undetermined_between_bounds(self):
        # 上界 0.8 > 股价 0.4 > T0 0.1 → T1 无法确认；按 T2 保守归类并标注
        out = cb.tier_status(0.4, t0=0.1, t1_low=0.1, t1_high=0.8, t2=0.6)
        assert out["T1"].startswith("无法确认")
        assert out["tier"] == "T2"
        assert any("T1" in n for n in out["notes"])

    def test_tier_all_fail(self):
        out = cb.tier_status(5.0, t0=0.1, t1_low=0.1, t1_high=0.3, t2=0.2)
        assert out["tier"].startswith("无资产垫等级")

    def test_tier_missing_price(self):
        out = cb.tier_status(None, t0=0.5, t1_low=0.5, t1_high=2.0, t2=0.9)
        assert out["T0"] == "无法判定"


# --- 支柱二 ---

class TestPillar2:
    def test_fcf(self):
        assert cb.free_cash_flow(5e8, -1.2e8) == pytest.approx(3.8e8)
        assert cb.free_cash_flow(5e8, 1.2e8) == pytest.approx(3.8e8)  # capex 绝对值化
        assert cb.free_cash_flow(None, 1e8) is None

    def test_burn_rate(self):
        # FCF 1 亿 / 资产垫 (0.5 元 × 10 亿股 = 5 亿) = 20%
        assert cb.burn_rate(1e8, 0.5, 1e9) == pytest.approx(0.20)
        assert cb.burn_rate(1e8, 0.0, 1e9) is None

    def test_burn_verdict_t_thresholds(self):
        assert cb.burn_verdict(0.00, "T0") == "通过"       # T0 ≥ 0%
        assert cb.burn_verdict(-0.03, "T0") == "预警"      # −5% ~ 0%
        assert cb.burn_verdict(-0.06, "T0") == "否决"      # < −5%
        assert cb.burn_verdict(0.06, "T1") == "通过"       # T1 ≥ 5%
        assert cb.burn_verdict(0.02, "T1") == "预警"
        assert cb.burn_verdict(-0.01, "T1") == "否决"      # < 0%
        assert cb.burn_verdict(0.12, "T2") == "通过"       # T2 ≥ 10%
        assert cb.burn_verdict(0.07, "T2") == "预警"
        assert cb.burn_verdict(0.04, "T2") == "否决"       # < 5%
        assert cb.burn_verdict(None, "T0") == "无法判定"

    def test_pillar2_three_choose_two(self):
        assert cb.pillar2_pass(True, True, False) is True
        assert cb.pillar2_pass(True, False, False) is False
        # 一真一假一未知 → 无法判定（未知绝不冒充失败）
        assert cb.pillar2_pass(False, None, True) is None
        assert cb.pillar2_pass(True, None, None) is None
        # 两项已知失败 → 即使第三项未知也判失败
        assert cb.pillar2_pass(False, False, None) is False
        assert cb.pillar2_pass(None, None, None) is None

    def test_fcf_conversion(self):
        assert cb.fcf_conversion(4e8, 5e8) == pytest.approx(0.8)
        assert cb.fcf_conversion(4e8, 0) is None


# --- 子类型 A ---

def _div_frame(rows):
    """rows: (end_date, div_proc, cash_div) → fuyao 分红事件流形状。"""
    return pd.DataFrame(rows, columns=["end_date", "div_proc", "cash_div"])


class TestDividendAnalysis:
    def test_yearly_accumulation_not_overwrite(self):
        # 同一年度中期+末期两行必须累加（fuyao 事件流的已知形状）
        df = _div_frame([("20241231", "实施", 0.5), ("20240630", "实施", 0.3)])
        by_year = cb.div_per_share_by_year(df)
        assert by_year[2024] == pytest.approx(0.8)

    def test_skips_non_implemented_and_non_positive(self):
        df = _div_frame([("20241231", "预案", 0.9), ("20231231", "实施", 0.0),
                         ("20221231", "实施", 0.4)])
        by_year = cb.div_per_share_by_year(df)
        assert 2024 not in by_year
        assert 2023 not in by_year
        assert by_year[2022] == pytest.approx(0.4)

    def test_streak_counts_consecutive_years(self):
        by_year = {2025: 0.6, 2024: 0.6, 2023: 0.6, 2022: 0.6, 2021: 0.6,
                   2019: 0.5}  # 2020 断档
        assert cb.dividend_streak(by_year, 2025) == 5

    def test_streak_empty(self):
        assert cb.dividend_streak({}, None) is None

    def test_cagr(self):
        by_year = {2021: 1.0, 2022: 1.0, 2023: 1.0, 2024: 1.0, 2025: 1.2}
        # 4 年复合 (1.2/1.0)^(1/4) − 1
        assert cb.dividend_cagr_pct(by_year) == pytest.approx(
            ((1.2 / 1.0) ** 0.25 - 1) * 100, rel=1e-6)

    def test_cagr_incomplete(self):
        assert cb.dividend_cagr_pct({2025: 1.0}) is None
        assert cb.dividend_cagr_pct({2021: 0.0, 2025: 1.0}) is None

    def test_dv_ttm_derived_from_events_rolling_12m(self):
        # asof 固定以保证确定性：TTM 窗口（2025-08-01 起）内的两笔计入，窗口外的不计
        df = _div_frame([("20241231", "实施", 0.3), ("20250630", "实施", 0.15),
                         ("20230131", "实施", 9.9)])
        df["ex_date"] = ["20250820", "20260115", "20250201"]
        got = cb.dv_ttm_from_events(df, price=5.0, asof="20260801")
        # 窗口内：20250820(0.3) + 20260115(0.15) = 0.45 元 → 0.45/5.0 = 9%
        assert got == pytest.approx(9.0)

    def test_dv_ttm_derived_none_when_no_events_or_price(self):
        assert cb.dv_ttm_from_events(None, 5.0) is None
        assert cb.dv_ttm_from_events(_div_frame([]), 5.0) is None
        df = _div_frame([("20241231", "实施", 0.3)])
        df["ex_date"] = ["20200722"]  # 全部在窗口外
        assert cb.dv_ttm_from_events(df, 5.0, asof="20260801") is None
        assert cb.dv_ttm_from_events(df, None, asof="20260801") is None

    def test_a_type_prescreen_pass(self):
        out = cb.a_type_prescreen(6.0, 0.4, 10)
        assert out["core_pass"] is True
        assert out["fail_reasons"] == []

    def test_a_type_prescreen_hard_thresholds(self):
        out = cb.a_type_prescreen(3.9, 0.4, 10)
        assert out["core_pass"] is False
        assert any("股息率" in r for r in out["fail_reasons"])

    def test_a_type_prescreen_missing_data_never_passes(self):
        # 缺失不是通过——硬性门槛缺失即不成立（宁可错杀不伪造）
        out = cb.a_type_prescreen(None, None, None)
        assert out["core_pass"] is False
        assert len(out["fail_reasons"]) == 3

    def test_dividend_score_na_dimension_not_counted(self):
        # 负债压力维度无源 → 不计入总分（上限 8），绝不记 0 分
        out = cb.dividend_score(10, 45.0, 1.5, 5.0, None)
        assert out["max"] == 8
        assert out["total"] == 8
        dims = {name: score for name, score, _ in out["dims"]}
        assert dims["负债压力"] is None

    def test_dividend_score_partial(self):
        out = cb.dividend_score(6, 85.0, 0.5, None, None)
        dims = {name: score for name, score, _ in out["dims"]}
        assert dims["派息年限"] == 1
        assert dims["派息率"] == 0
        assert dims["FCF覆盖"] == 0
        assert out["max"] == 6  # 3 个可算维度


# --- 子类型 B/C 前置 ---

class TestBCPrescreen:
    def test_net_cash_proxy_is_conservative_lower_bound(self):
        assert cb.net_cash_proxy(2e9, 1.5e9) == 5e8

    def test_c2_safety_pad(self):
        assert cb.c2_safety_pad(1.6, 1.0) is True     # NAV/市值 = 1.6 ≥ 1.5
        assert cb.c2_safety_pad(1.4, 1.0) is False
        assert cb.c2_safety_pad(None, 1.0) is None


# --- 离线集成：注入假 TushareClient，走完整 compute + render ---

class FakeClient:
    """复刻 TushareClient 的 _store 契约与 _cached_call 接口（不渲染、不打网络）。"""

    def __init__(self):
        self._store = {}

    def _cached_call(self, api_name, **kwargs):
        if api_name == "daily_basic":
            return pd.DataFrame([{"trade_date": "20260904", "dv_ttm": 6.0,
                                  "dv_ratio": 6.0}])
        if api_name == "dividend":
            return self._store.get("dividends_full")
        raise AssertionError(f"unexpected cached call: {api_name}")

    def get_basic_info(self, code):
        self._store["basic_info"] = pd.DataFrame([{
            "trade_date": "20260904", "close": 4.0, "pe_ttm": 8.0,
            "pb": 0.45, "total_mv": 360000.0, "circ_mv": 300000.0,
            "total_share": 900000.0,  # 万股 → 90 亿股
        }])

    def get_income(self, code):
        self._store["income"] = pd.DataFrame([
            {"end_date": "20251231", "basic_eps": 0.5, "n_income_attr_p": 4.5e8},
            {"end_date": "20241231", "basic_eps": 0.45, "n_income_attr_p": 4.0e8},
        ])

    def get_balance_sheet(self, code):
        self._store["balance_sheet"] = pd.DataFrame([{
            "end_date": "20251231", "money_cap": 4.0e9, "accounts_receiv": 1.0e9,
            "total_cur_assets": 6.0e9, "total_liab": 3.0e9,
            "total_hldr_eqy_exc_min_int": 5.0e9, "total_assets": 8.0e9,
        }])

    def get_cashflow(self, code):
        self._store["cashflow"] = pd.DataFrame([
            {"end_date": "20251231", "n_cashflow_act": 6e8, "c_pay_acq_const_fiolta": -1e8},
            {"end_date": "20241231", "n_cashflow_act": 5e8, "c_pay_acq_const_fiolta": -1.2e8},
            {"end_date": "20231231", "n_cashflow_act": 4e8, "c_pay_acq_const_fiolta": -0.8e8},
        ])

    def get_dividends(self, code):
        # 复刻 get_dividends 的两个真实行为：存最近窗口事件、列名是 cash_div_tax；
        # ex_date 供 TTM 股息率派生（事件时间轴）
        rows = [(f"{year}1231", "实施", 0.3, f"{year + 1}0722") for year in range(2016, 2026)]
        rows.append(("20250630", "实施", 0.1, "20250815"))
        frame = pd.DataFrame(rows, columns=["end_date", "div_proc", "cash_div_tax", "ex_date"])
        self._store["dividends"] = frame.iloc[-6:]     # §6 只展示最近 5 个年度
        self._store["dividends_full"] = frame           # cigarbutt 独立取全量


class TestAnalyzerOffline:
    @pytest.fixture()
    def metrics(self):
        analyzer = cb.CigarButtAnalyzer("600999.SH", client=FakeClient())
        analyzer.fetch()
        analyzer.compute()
        return analyzer.metrics

    def test_market_inputs(self, metrics):
        assert metrics["price"] == 4.0
        assert metrics["shares"] == pytest.approx(9e9)   # 万股 → 股

    def test_pillar1_values(self, metrics):
        # 现金 40 亿 − 负债 30 亿 = 10 亿 → /90亿股 ≈ 0.111 元/股
        assert metrics["t0"] == pytest.approx(1e9 / 9e9)
        assert metrics["t2"] > metrics["t0"]             # 应收 0.85 折计入
        # 股价 4.0 远高于 T2 下界 0.206 → 三级全不过；T1 由上界排除
        assert metrics["tier"]["T1"] == "未通过（上界仍低于股价）"
        assert metrics["tier"]["tier"] == "无资产垫等级"

    def test_pillar2_values(self, metrics):
        # FCF = 6 − 1 = 5 亿
        assert metrics["latest_fcf"] == pytest.approx(5e8)
        assert metrics["ocf_3y_positive"] is True
        assert metrics["pillar2"] is True
        # FCF 股息覆盖率 = 5亿 ÷ (0.4 元 × 90亿股) ≈ 1.39——除号必须作用于股息总额
        assert metrics["fcf_cover"] == pytest.approx(5e8 / (0.4 * 9e9), rel=1e-6)

    def test_a_type_core_pass(self, metrics):
        # dv_ttm=6.0 ≥ 4、pb=0.45 ≤ 0.5、连续派息 ≥ 5 年 → A 型核心条件成立
        assert metrics["a_type"]["core_pass"] is True
        # 全量事件流（2016-2025）突破 §6 的 5 年展示窗口 → 连续 10 年
        assert metrics["div_streak"] == 10
        # 派息率与最新财年配对：2025 年 DPS = 0.3 + 0.1（中期累加）= 0.4 ÷ EPS 0.5
        assert metrics["payout_pct"] == pytest.approx(80.0)

    def test_render_contains_discipline_markers(self):
        analyzer = cb.CigarButtAnalyzer("600999.SH", client=FakeClient())
        analyzer.fetch()
        analyzer.compute()
        text = analyzer.render()
        assert "CB.1" in text and "CB.5" in text
        # 无源标注纪律：三类关键标注必须出现
        assert "下界" in text
        assert "无源" in text
        assert "T0 通过必蕴含 T1 通过" in text
        # 公式过程：每个 NAV 都带代入数字
        assert "T0_NAV = (现金池 − 总负债) ÷ 股本" in text
        # 完整财年纪律：主计算口径必须显式标注
        assert "完整财年" in text
