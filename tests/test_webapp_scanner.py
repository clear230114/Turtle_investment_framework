"""Tests for scripts/webapp_modules/scanner.py — report library indexing."""

from pathlib import Path

from webapp_modules import scanner

DEEP_REPORT = """# 深度分析报告：宝丰能源（600989.SH）

> **龟龟投资框架 v2.0-beta | 穿透回报率 + 多方法估值**
> 分析日期：2026-09-08 | 数据截止：2025 年报

## 一、结论先行

**宝丰能源（600989.SH）— 观察（暂不建仓）。**
"""

BUSINESS_REPORT = """# 深度分析报告：测试商业（600600.SH）

> PDF-first 定性评估

## 一、结论

**测试商业（600600.SH）— 规避。**
"""


def make_tree(root: Path) -> None:
    (root / "600989_宝丰能源_深度分析报告.md").write_text(DEEP_REPORT, encoding="utf-8")
    (root / "600989_宝丰能源_深度分析报告.html").write_text("<html>exported</html>", encoding="utf-8")
    (root / "600600_测试商业_深度分析报告.md").write_text(BUSINESS_REPORT, encoding="utf-8")
    sub = root / "000910.SZ_大亚圣象"
    sub.mkdir()
    (sub / "qualitative_report.md").write_text(
        "# 定性分析报告：大亚圣象（000910.SZ）\n\n| 分析日期 | 2026-09-05 |\n", encoding="utf-8"
    )
    (root / "601111_建仓卖出纪律.md").write_text("# 建仓卖出纪律\n\n操作结论：持有", encoding="utf-8")
    (root / "cigarbutt_screen.md").write_text("# 烟蒂初筛（A 股）：20260904\n", encoding="utf-8")
    (root / "601111_research.md").write_text("# 研究笔记：中国国航\n", encoding="utf-8")
    # 只存工作数据的目录与文件，不应入库
    (root / "selfcheck").mkdir()
    (root / "selfcheck" / "ignored.md").write_text("# x", encoding="utf-8")
    (root / "screener_results.html").write_text("<html>screener</html>", encoding="utf-8")
    (root / "tmp_universe.parquet").write_bytes(b"")


def test_md_html_pairing(tmp_path):
    make_tree(tmp_path)
    entries = {e.id: e for e in scanner.scan_reports(tmp_path)}
    deep = entries["600989_宝丰能源_深度分析报告"]
    assert deep.md_rel == "600989_宝丰能源_深度分析报告.md"
    assert deep.html_rel == "600989_宝丰能源_深度分析报告.html"


def test_strategy_detection(tmp_path):
    make_tree(tmp_path)
    entries = {e.id: e for e in scanner.scan_reports(tmp_path)}
    assert entries["600989_宝丰能源_深度分析报告"].strategy == "龟龟策略"
    # 没有「穿透回报率」的深度分析报告 → 商业分析
    assert entries["600600_测试商业_深度分析报告"].strategy == "商业分析"
    assert entries["000910.SZ_大亚圣象/qualitative_report"].strategy == "商业分析"
    assert entries["601111_建仓卖出纪律"].strategy == "操作纪律"
    assert entries["cigarbutt_screen"].strategy == "烟蒂分析"
    assert entries["601111_research"].strategy == "研究笔记"


def test_code_name_extraction_subdir_preferred(tmp_path):
    make_tree(tmp_path)
    entries = {e.id: e for e in scanner.scan_reports(tmp_path)}
    qual = entries["000910.SZ_大亚圣象/qualitative_report"]
    assert qual.code == "000910.SZ"
    assert qual.name == "大亚圣象"
    deep = entries["600989_宝丰能源_深度分析报告"]
    assert deep.code == "600989"
    assert deep.name == "宝丰能源"


def test_rating_extraction(tmp_path):
    make_tree(tmp_path)
    entries = {e.id: e for e in scanner.scan_reports(tmp_path)}
    deep = entries["600989_宝丰能源_深度分析报告"]
    assert deep.rating == "观察"
    assert deep.rating_kind == "amber"
    assert entries["600600_测试商业_深度分析报告"].rating == "规避"
    assert entries["600600_测试商业_深度分析报告"].rating_kind == "red"
    assert entries["601111_建仓卖出纪律"].rating == "持有"
    # 没有评级关键词 → None
    assert entries["601111_research"].rating is None


def test_date_from_content(tmp_path):
    make_tree(tmp_path)
    entries = {e.id: e for e in scanner.scan_reports(tmp_path)}
    assert entries["600989_宝丰能源_深度分析报告"].date == "2026-09-08"
    # 表格行里的「| 分析日期 | 2026-09-05 |」也能取到
    assert entries["000910.SZ_大亚圣象/qualitative_report"].date == "2026-09-05"


def test_skip_working_dirs_and_exports(tmp_path):
    make_tree(tmp_path)
    ids = {e.id for e in scanner.scan_reports(tmp_path)}
    assert all(not i.startswith("selfcheck") for i in ids)
    # 没有 md 同伴的 screener 导出不算报告
    assert "screener_results" not in ids
    # .parquet 等非 md/html 不入库
    assert len(ids) == 6


def test_sorted_newest_first(tmp_path):
    make_tree(tmp_path)
    entries = scanner.scan_reports(tmp_path)
    mtimes = [e.mtime for e in entries]
    assert mtimes == sorted(mtimes, reverse=True)


def test_intermediate_products_are_data_packs(tmp_path):
    sub = tmp_path / "600160.SH_巨化股份"
    sub.mkdir()
    (sub / "computed_metrics.md").write_text("# CM\n", encoding="utf-8")
    (sub / "phase2b_extract.md").write_text("# P2B\n", encoding="utf-8")
    entries = {e.id: e for e in scanner.scan_reports(tmp_path)}
    assert entries["600160.SH_巨化股份/computed_metrics"].strategy == "数据包"
    assert entries["600160.SH_巨化股份/phase2b_extract"].strategy == "数据包"


def test_missing_output_dir(tmp_path):
    assert scanner.scan_reports(tmp_path / "nope") == []
