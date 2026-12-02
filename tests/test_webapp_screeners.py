"""Tests for scripts/webapp_modules/screeners.py — dashboard data parsing."""

from pathlib import Path

from webapp_modules import screeners

TURTLE_CSV = (
    "ts_code,name,industry,channel,close,total_mv,composite_score,roe_waa,"
    "fcf_yield,R,floor_premium,pe_ttm,pb,dv_ttm,ev_ebitda,fcf_margin,goodwill_ratio\n"
    "000543.SZ,皖能电力,电力,main,7.32,1677458.14,0.8,12.95,"
    "12.77,4.69,-0.08268,8.98,0.925,5.17,3.11,7.85,0.0\n"
    "600874.SH,创业环保,环境治理,watch,5.62,885470.73,0.74,8.65,"
    "26.81,9.07,0.35,10.05,0.847,3.71,3.51,49.87,0.0\n"
)

CIGAR_MD = """# 烟蒂初筛（A 股）：20260904

> Stage 1：PB ≤ 0.5 快筛，101 只入围；Stage 2：逐股资产负债表判定资产垫。口径与单股指标包（cigarbutt_metrics.md）完全一致。
> 分级结果：{'T2': 2, '无资产垫等级': 3, '数据缺失（无股本）': 1}

| 代码 | 名称 | 行业 | PB | 股价 | 现金池(亿) | 总负债(亿) | T0_NAV | T2下界 | T2流动 | 资产垫等级 | 净现金代理(亿) | 期次 |
|:-----|:-----|:-----|---:|---:|---------:|---------:|------:|------:|------:|:---------|-------------:|:-----|
| 000910.SZ | 大亚圣象 | 家居用品 | 0.46 | 5.39 | 16.8 | 24.2 | -1.34 | 0.97 | 6.58 | T2 | -7.4 | 20260630 |
| 600048.SH | 保利发展 | 房地产 | 0.32 | 5.25 | 1,338.1 | 8,364.9 | -60.99 | -60.42 | 12.57 | T2 | -7,026.7 | 20260630 |
| 300268.SZ | 佳沃食品 | 农产品加工 | -2.19 | 12.93 | 0.5 | 2.6 | -1.20 | -0.60 | 1.99 | 无资产垫等级 | -2.1 | 20260630 |

> 注：入围 ≠ 可投资。
"""


def _write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return p


class TestTurtleScreener:
    def test_rows_and_columns(self, tmp_path):
        data = screeners.load_turtle_screener(_write(tmp_path, "screener_results.csv", TURTLE_CSV))
        assert len(data["rows"]) == 2
        labels = {c["key"]: c["label"] for c in data["columns"]}
        assert labels["composite_score"] == "综合分"
        assert labels["ts_code"] == "代码"
        # default 列必须是实际存在列的子集
        assert set(data["default_columns"]) <= set(labels)

    def test_unit_conversion(self, tmp_path):
        data = screeners.load_turtle_screener(_write(tmp_path, "screener_results.csv", TURTLE_CSV))
        row = data["rows"][0]["cells"]
        # 总市值：万元 → 亿（1e-4），千分位整数显示
        assert abs(row["total_mv"]["v"] - 167.745814) < 1e-6
        assert row["total_mv"]["s"] == "168"
        # 底价溢价在 screener_core.py 里已是百分数（(close/baseline-1)*100），不能再乘 100
        assert abs(row["floor_premium"]["v"] - (-0.08268)) < 1e-9
        assert row["floor_premium"]["s"] == "-0.1"
        # fcf_margin / goodwill_ratio 同样已是百分数，原样透传
        assert row["fcf_margin"]["s"] == "7.8"
        assert row["goodwill_ratio"]["s"] == "0.0"

    def test_string_columns(self, tmp_path):
        data = screeners.load_turtle_screener(_write(tmp_path, "screener_results.csv", TURTLE_CSV))
        row = data["rows"][0]["cells"]
        assert row["channel"]["s"] == "main"
        assert row["name"]["s"] == "皖能电力"

    def test_charts(self, tmp_path):
        data = screeners.load_turtle_screener(_write(tmp_path, "screener_results.csv", TURTLE_CSV))
        score, premium = data["charts"]
        # 0.8 → 第 8 桶，0.74 → 第 7 桶
        assert score["buckets"][8]["count"] == 1
        assert score["buckets"][7]["count"] == 1
        # -0.08% → 低于底价；0.35% → 安全边际充足 0–30%
        assert premium["buckets"][0]["count"] == 1
        assert premium["buckets"][1]["count"] == 1

    def test_missing_values(self, tmp_path):
        csv_with_gaps = TURTLE_CSV.replace("0.925", "").replace("3.11", "")
        data = screeners.load_turtle_screener(_write(tmp_path, "screener_results.csv", csv_with_gaps))
        row = data["rows"][0]["cells"]
        assert row["pb"] == {"v": None, "s": "—"}
        assert row["ev_ebitda"] == {"v": None, "s": "—"}


class TestCigarbuttScreen:
    def test_header_stats(self, tmp_path):
        data = screeners.parse_cigarbutt_screen(_write(tmp_path, "cigarbutt_screen.md", CIGAR_MD))
        assert data["asof"] == "2026-09-04"
        assert data["stage1_pb"] == 0.5
        assert data["stage1_count"] == 101
        assert data["grade_stats"] == {"T2": 2, "无资产垫等级": 3, "数据缺失（无股本）": 1}

    def test_table_rows(self, tmp_path):
        data = screeners.parse_cigarbutt_screen(_write(tmp_path, "cigarbutt_screen.md", CIGAR_MD))
        assert len(data["rows"]) == 3
        row = data["rows"][0]["cells"]
        assert row["code"]["s"] == "000910.SZ"
        assert row["name"]["s"] == "大亚圣象"
        assert row["grade"]["s"] == "T2"
        # 期次是字符串，不能被数字解析成 2.02606e+07
        assert row["period"]["s"] == "20260630"
        # 千分位数字（1,338.1）要能解析
        assert data["rows"][1]["cells"]["cash_pool"]["v"] == 1338.1

    def test_pb_buckets(self, tmp_path):
        data = screeners.parse_cigarbutt_screen(_write(tmp_path, "cigarbutt_screen.md", CIGAR_MD))
        pb_chart = [c for c in data["charts"] if c["title"] == "PB 分布"][0]
        counts = [b["count"] for b in pb_chart["buckets"]]
        # -2.19 → ≤0.3；0.32 → (0.3,0.4]；0.46 → (0.4,0.5]
        assert counts == [1, 1, 1]

    def test_grade_chart_from_stats(self, tmp_path):
        data = screeners.parse_cigarbutt_screen(_write(tmp_path, "cigarbutt_screen.md", CIGAR_MD))
        grade_chart = [c for c in data["charts"] if c["title"] == "资产垫等级分布"][0]
        assert grade_chart["buckets"][0] == {"label": "T2", "count": 2}
