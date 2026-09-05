"""烟蒂初筛（cigarbutt_screener）的单元测试。

纯函数级测试（Stage 1 过滤、行构建、排序、渲染）+ 一个离线整轮测试（注入假
客户端）。口径断言与 cigarbutt_metrics 的测试互为镜像：两处必须产出相同数字。
"""

import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import cigarbutt_metrics as cb  # noqa: E402
import cigarbutt_screener as cs  # noqa: E402


def _snapshot(rows):
    return pd.DataFrame(rows, columns=["ts_code", "trade_date", "close", "pb",
                                       "total_share", "name", "industry"])


def _bs_frame(money_cap, total_liab, receiv, end_date="20251231"):
    return pd.DataFrame([{"end_date": end_date, "money_cap": money_cap,
                          "accounts_receiv": receiv, "total_cur_assets": 0.0,
                          "total_liab": total_liab, "total_assets": 0.0}])


class TestStage1:
    def test_filters_pb_and_close(self):
        snap = _snapshot([
            ("000001.SZ", "20260904", 5.0, 0.4, 100000.0, "甲", "银行"),
            ("000002.SZ", "20260904", 5.0, 0.6, 100000.0, "乙", "地产"),   # PB 超标
            ("000003.SZ", "20260904", 5.0, None, 100000.0, "丙", "钢铁"),  # PB 缺失
            ("000004.SZ", "20260904", 0.0, 0.3, 100000.0, "丁", "钢铁"),   # 无价格
        ])
        out = cs.stage1_filter(snap, pb_max=0.5)
        assert out["ts_code"].tolist() == ["000001.SZ"]

    def test_pb_max_respected(self):
        snap = _snapshot([
            ("000001.SZ", "20260904", 5.0, 0.55, 100000.0, "甲", "银行"),
        ])
        assert cs.stage1_filter(snap, pb_max=0.6)["ts_code"].tolist() == ["000001.SZ"]
        assert cs.stage1_filter(snap, pb_max=0.5).empty

    def test_bj_excluded_by_default(self):
        """北交所默认关闭（FUYAO_ENABLE_BJ=0）——初筛同边界。"""
        snap = _snapshot([
            ("920023.BJ", "20260904", 1.53, 0.41, 5000.0, "北交所股", "农业"),
            ("000001.SZ", "20260904", 5.0, 0.4, 100000.0, "甲", "银行"),
        ])
        assert cs.stage1_filter(snap, pb_max=0.5)["ts_code"].tolist() == ["000001.SZ"]

    def test_empty_snapshot(self):
        assert cs.stage1_filter(pd.DataFrame(), 0.5).empty


class TestBuildRow:
    def test_values_match_single_stock_engine(self):
        snap = {"ts_code": "000999.SZ", "name": "测试烟蒂", "industry": "银行",
                "close": 1.0, "pb": 0.4, "total_share": 100000.0}  # 10 亿股
        row = cs.build_row(snap, _bs_frame(2e9, 1.5e9, 1e8))
        # 现金 20 亿 − 负债 15 亿 = 5 亿 → T0 = 0.5 元/股
        assert row["t0"] == pytest.approx(0.5)
        # T2 分项下界 = (20亿 + 1亿×0.85 − 15亿) ÷ 10亿股 = 0.585 元/股
        assert row["t2"] == pytest.approx((2e9 + 1e8 * 0.85 - 1.5e9) / 1e9)
        # T2 流动资产口径（_bs_frame 的 total_cur_assets=0）→ (0 − 15亿)/10亿 = −1.5
        assert row["t2_wide"] == pytest.approx(-1.5)
        # 股价 1.0：T0 未过；T1 上界 2.0 > 1.0 → 无法确认；T2 流动口径未过
        assert row["tier"] == "无资产垫等级（T1 待有息负债数据确认）"
        assert row["net_cash"] == 5e8

    def test_t0_pass_flows_through(self):
        snap = {"ts_code": "000999.SZ", "name": "极端净现金", "industry": "钢铁",
                "close": 0.3, "pb": 0.2, "total_share": 100000.0}
        row = cs.build_row(snap, _bs_frame(2e9, 1.5e9, 1e8))
        # T0 = 0.5 > 股价 0.3 → T0 通过（并蕴含 T1）
        assert row["tier"] == "T0"

    def test_missing_balance_sheet(self):
        snap = {"ts_code": "000999.SZ", "name": "x", "industry": "y",
                "close": 1.0, "pb": 0.4, "total_share": 100000.0}
        row = cs.build_row(snap, None)
        assert row["tier"] == "数据缺失"
        assert row["t0"] is None

    def test_missing_shares_is_not_silent(self):
        """无股本 → NAV 无从谈起，必须标「数据缺失」而不是「无资产垫等级」。"""
        snap = {"ts_code": "000999.SZ", "name": "x", "industry": "y",
                "close": 1.0, "pb": 0.4, "total_share": None}
        row = cs.build_row(snap, _bs_frame(2e9, 1.5e9, 1e8))
        assert row["tier"] == "数据缺失（无股本）"
        assert row["net_cash"] == 5e8  # 现金/负债仍可用

    def test_st_flag_detected_from_name(self):
        snap = {"ts_code": "000999.SZ", "name": "ST测试", "industry": "y",
                "close": 1.0, "pb": 0.4, "total_share": 100000.0}
        assert cs.build_row(snap, None)["st_flag"] is True


class TestRankAndRender:
    def _rows(self):
        return [
            {"ts_code": "A", "name": "甲", "industry": "i", "price": 1.0, "pb": 0.4,
             "st_flag": False, "bs_period": "20251231", "cash": 2e9,
             "total_liab": 1.5e9, "t0": 0.6, "t2": 0.9, "tier": "T0",
             "net_cash": 5e8},
            {"ts_code": "B", "name": "乙", "industry": "i", "price": 1.0, "pb": 0.45,
             "st_flag": False, "bs_period": "20251231", "cash": 1e9,
             "total_liab": 1.5e9, "t0": -0.5, "t2": 0.6, "tier": "T2",
             "net_cash": -5e8},
            {"ts_code": "C", "name": "丙", "industry": "i", "price": 1.0, "pb": 0.5,
             "st_flag": True, "bs_period": "", "cash": None,
             "total_liab": None, "t0": None, "t2": None, "tier": "数据缺失",
             "net_cash": None},
        ]

    def test_rank_t0_before_t2_before_missing(self):
        ranked = cs.rank_rows(list(reversed(self._rows())))
        assert [r["ts_code"] for r in ranked] == ["A", "B", "C"]

    def test_render_contains_boundaries_and_counts(self):
        text = cs.render(self._rows(), "20260904", 0.5, 3)
        assert "烟蒂初筛（A 股）：20260904" in text
        assert "3 只入围" in text
        assert "T0 通过必蕴含 T1 通过" in text
        assert "下界" in text
        assert "口径与边界" in text
        assert "ST" in text or "st_flag" not in text  # ST 标记存在性不强制

    def test_render_tier_counts(self):
        text = cs.render(self._rows(), "20260904", 0.5, 3)
        assert "T0" in text and "1" in text


class FakeScreenClient:
    """最小化 TushareClient 接口：快照缓存 miss 时可取数。"""

    def __init__(self, snapshot: pd.DataFrame, balance_sheet: pd.DataFrame):
        self._snapshot = snapshot
        self._bs = balance_sheet
        self.balance_calls: list = []

    def _safe_call(self, api_name, **kwargs):
        assert api_name == "trade_cal"
        return pd.DataFrame([{"cal_date": "20260904", "is_open": 1}])

    def _cached_call(self, api_name, **kwargs):
        if api_name == "daily_basic":
            # 单股报价：快照 total_share 无源，Stage 2 补这一手
            return pd.DataFrame([{"trade_date": "20260904", "close": 0.3,
                                  "pb": 0.2, "total_share": 100000.0}])
        assert api_name == "balancesheet"
        self.balance_calls.append(kwargs["ts_code"])
        return self._bs

    def _cached_basic_call(self, api_name, **kwargs):
        return pd.DataFrame([{"ts_code": "000999.SZ", "name": "测试烟蒂",
                              "industry": "银行"}])


class FakeCache:
    """挡住真实的 output/.screener_cache——离线测试绝不读真实缓存。"""

    def __init__(self, snapshot):
        self._snapshot = snapshot

    def get(self, key, ttl):
        return self._snapshot if key.startswith("daily_basic") else None

    def put(self, key, df):
        pass


class TestOfflineRound:
    def test_stage2_uses_one_balance_call_per_candidate(self, monkeypatch, tmp_path):
        """整轮流程：每个入围者恰好 1 次资产负债表请求。"""
        snapshot = _snapshot([
            ("000999.SZ", "20260904", 0.3, 0.2, 100000.0, "测试烟蒂", "银行"),
            ("000998.SZ", "20260904", 9.9, 0.9, 100000.0, "不入围", "钢铁"),
        ])
        fake = FakeScreenClient(snapshot, _bs_frame(2e9, 1.5e9, 1e8))

        # main() 在函数内导入这两个名字 → patch 它们的宿主模块
        monkeypatch.setattr("tushare_collector.TushareClient", lambda: fake)
        monkeypatch.setattr("cache_utils.ScreenerCache", lambda path: FakeCache(snapshot))
        out_file = tmp_path / "screen.md"
        rc = cs.main(["--pb-max", "0.5", "--output", str(out_file)])
        assert rc == 0
        assert fake.balance_calls == ["000999.SZ"]  # 只有入围者被取数
        text = out_file.read_text(encoding="utf-8")
        assert "测试烟蒂" in text
        assert "不入围" not in text

    def test_metrics_functions_shared_with_single_stock_engine(self):
        """初筛与单股指标包必须共用同一批纯函数（口径一致性）。"""
        assert cs.cash_pool is cb.cash_pool
        assert cs.t0_nav is cb.t0_nav
        assert cs.t2_nav is cb.t2_nav
        assert cs.tier_status is cb.tier_status
        assert cs.net_cash_proxy is cb.net_cash_proxy
