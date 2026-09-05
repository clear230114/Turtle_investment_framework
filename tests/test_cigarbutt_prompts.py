"""烟蒂策略提示词模块的结构与占位符测试。

对齐 test_phase*_prompt*.py 的既有模式：只检查提示词文件的结构、交叉引用与
纪律标记是否齐全，不做内容质量判断（那是人工/实战的事）。
"""

import os

import pytest

PROMPT_DIR = os.path.join(os.path.dirname(__file__), "..", "strategies", "cigarbutt")
CMD_PATH = os.path.join(os.path.dirname(__file__), "..", ".claude", "commands",
                        "cigarbutt-analysis.md")


def _read(name: str) -> str:
    with open(os.path.join(PROMPT_DIR, name), encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="module")
def coordinator() -> str:
    return _read("coordinator.md")


@pytest.fixture(scope="module")
def phase3() -> str:
    return _read("phase3_assessment.md")


@pytest.fixture(scope="module")
def rules() -> str:
    return _read(os.path.join("references", "strategy_rules.md"))


@pytest.fixture(scope="module")
def cases() -> str:
    return _read(os.path.join("references", "case_studies.md"))


# --- 文件齐全 ---

class TestModuleLayout:
    def test_all_module_files_exist(self):
        for rel in ("coordinator.md", "phase3_assessment.md",
                    os.path.join("references", "strategy_rules.md"),
                    os.path.join("references", "case_studies.md")):
            assert os.path.exists(os.path.join(PROMPT_DIR, rel)), f"缺文件: {rel}"

    def test_slash_command_exists(self):
        assert os.path.exists(CMD_PATH)


# --- coordinator ---

class TestCoordinator:
    def test_references_python_engine(self, coordinator):
        assert "cigarbutt_metrics.py" in coordinator
        assert "cigarbutt_metrics.md" in coordinator

    def test_wires_shared_qualitative_module(self, coordinator):
        """「接入 shared 模块」的落点：必须显式复用 shared/qualitative 而非另起炉灶。"""
        assert "shared/qualitative" in coordinator
        assert "qualitative_report.md" in coordinator

    def test_reuses_turtle_phase2_extraction(self, coordinator):
        """PDF 提取规范是策略无关的，必须复用 turtle 的 phase2_PDF解析.md。"""
        assert "phase2_PDF解析.md" in coordinator

    def test_all_phases_present(self, coordinator):
        for phase in ("Phase 1", "Phase 1B", "Phase 2", "Phase 3"):
            assert phase in coordinator

    def test_ashare_only_boundary(self, coordinator):
        """fuyao 只覆盖 A 股——协调器必须拒绝港美股而不是做半程分析。"""
        assert "A股" in coordinator or "A 股" in coordinator

    def test_no_stale_datasource_mentions(self, coordinator):
        """Tushare/yfinance 已移除；提示词不得再引导用户去找它们。"""
        assert "yfinance" not in coordinator

    def test_missing_metrics_file_stops(self, coordinator):
        """没有 Python 数值层就必须停——LLM 不得凭报表自行计算 T0/T1/T2。"""
        assert "停止" in coordinator


# --- phase3_assessment ---

class TestPhase3:
    def test_numbers_come_from_python(self, phase3):
        assert "cigarbutt_metrics.md" in phase3
        # 禁止重算的纪律只需存在一种表述
        assert "重算" in phase3 and "禁止" in phase3

    def test_fact_check_21_items(self, phase3, rules):
        assert "Fact Check 21" in phase3 or "21 项" in phase3
        # 一票否决项与警告分类纪律必须在
        for marker in ("WARNING-Data", "WARNING-Risk", "VETO", "一票否决"):
            assert marker in phase3 or marker in rules

    def test_warning_data_does_not_count_into_rating(self, rules):
        """v1.7 的核心修正：数据缺失型警告不影响评级但必须披露。"""
        assert "WARNING-Risk" in rules and "WARNING-Data" in rules
        assert "只有 A / B+ / B" in rules

    def test_subtype_hard_gates(self, phase3):
        """硬性门槛：A 型核心条件、C2 安全垫、双标签前提。"""
        assert "全部满足" in phase3
        assert "双标签" in phase3

    def test_dividend_high_base_check_present(self, rules):
        """v1.7 新增的股息削减高基数修正必须移植。"""
        assert "高基数" in rules
        assert "正常化" in rules

    def test_na_discipline(self, rules):
        """0 是测量、NA 是不知道——评分维度缺失不计入总分。"""
        assert "不计入" in rules
        assert "下界" in rules  # fuyao 覆盖边界的诚实降级

    def test_burn_rate_tiers(self, rules):
        for line in ("T0", "T1", "T2"):
            assert line in rules
        assert "−5%" in rules and "5%" in rules and "10%" in rules

    def test_report_template_sections(self, phase3):
        for section in ("Executive Summary", "支柱一", "支柱二", "支柱三",
                        "Fact Check", "量化操作方案", "需要人工验证的内容",
                        "数据来源"):
            assert section in phase3

    def test_case_studies_ported(self, cases):
        for case in ("庆铃汽车", "非凡领域", "长和", "中教控股", "价值陷阱", "Tunneling"):
            assert case in cases


# --- 规则库与源提示词的关键数字一致性抽查 ---

class TestRulesConsistency:
    def test_t2_discount_factors(self, rules):
        assert "0.85" in rules   # 应收折扣
        assert "0.7" in rules or "0.6~0.8" in rules  # 存货折扣区间

    def test_entry_thresholds(self, rules):
        for ratio in ("0.85", "0.80", "0.70"):
            assert ratio in rules

    def test_a_type_thresholds(self, rules):
        assert "4%" in rules     # A股股息率门槛
        assert "0.5" in rules    # PB 门槛

    def test_b_type_minimums(self, rules):
        assert "30%" in rules    # 折价率与覆盖率
        assert "10%" in rules    # 子公司持股
