"""Tests for output format validation — data_pack_market.md, pdf_sections.json, data_pack_report.md."""

import json
import os
import re

import pytest

from pdf_preprocessor import SECTION_KEYWORDS, write_output
from tests.support import make_client


def _assemble_empty_data_pack(tmp_path, ts_code="600887.SH"):
    """Assemble a data pack with every endpoint empty, for schema testing.

    ``make_client({})`` serves an empty frame for every endpoint — the same shape
    the real provider returns for a capability the source does not have — so the
    assembly runs through ``_safe_call`` for real instead of having it replaced.
    ``_cache_dir`` moves into ``tmp_path`` because ``_cached_basic_call`` would
    otherwise read the repo's own 7-day ``stock_basic`` cache and quietly make
    "empty" not empty.
    """
    client = make_client({})
    client._cache_dir = str(tmp_path / "cache")
    client._cache_enabled = False
    return client.assemble_data_pack(ts_code)


# --- Feature #71: data_pack_market.md schema validation ---

class TestDataPackMarketSchema:
    """Validate structure and content of data_pack_market.md output."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.result = _assemble_empty_data_pack(tmp_path, "600887.SH")

    def test_has_top_level_header(self):
        """Output starts with H1 header containing stock code."""
        assert "# 数据包 — 600887.SH" in self.result

    def test_has_timestamp(self):
        """Output includes generation timestamp."""
        assert re.search(r"\*生成时间: \d{4}-\d{2}-\d{2}", self.result)

    def test_cites_the_actual_data_source(self):
        """Header names 同花顺金融数据 (fuyao) — and must not still say Tushare.

        The provenance line is what a reader trusts when reconciling a number
        against the source, so a stale label is worse than no label.
        """
        assert "同花顺金融数据 (fuyao)" in self.result
        assert "Tushare" not in self.result

    def test_has_unit_label(self):
        """Output includes currency unit (百万元 for A-shares)."""
        assert "百万元" in self.result

    def test_section_headers_present(self):
        """All expected section headers are present in the output."""
        expected_sections = [
            "1. 基本信息",
            "2. 市场行情",
            "3. 合并利润表",
            "3P. 母公司利润表",
            "4. 合并资产负债表",
            "4P. 母公司资产负债表",
            "5. 现金流量表",
            "6. 分红历史",
            "7. 股东与治理",
            "9. 主营业务构成",
            "11. 十年周线行情",
            "12. 关键财务指标",
            "13. 风险警示",
            "14. 无风险利率",
            "15. 股票回购",
            "16. 股权质押",
            "17. 衍生指标",
        ]
        for section in expected_sections:
            assert section in self.result, f"Missing section: {section}"

    def test_agent_placeholder_sections(self):
        """Agent-only sections (§8, §10) have placeholder markers."""
        assert "§8 待Agent WebSearch补充" in self.result
        assert "§10 待Agent WebSearch补充" in self.result

    def test_completion_summary(self):
        """Output ends with completion summary line."""
        assert re.search(r"\*共 \d+/\d+ 个数据板块成功获取\*", self.result)


# --- Feature #72: pdf_sections.json schema validation ---

class TestPdfSectionsJsonSchema:
    """Validate structure of pdf_sections.json output."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        """Generate a pdf_sections.json using write_output with mock data."""
        self.output_path = str(tmp_path / "pdf_sections.json")
        contexts = {
            "P2": "受限资产合计 1,234 百万元",
            "P3": "应收账款账龄分析...",
            "P4": None,
            "P6": "或有负债说明...",
            "P13": "非经常性损益明细...",
            "MDA": "管理层讨论与分析内容...",
            "SUB": None,
        }
        self.output_data = write_output(contexts, "test_report.pdf", 200, self.output_path)
        with open(self.output_path, encoding="utf-8") as f:
            self.json_data = json.load(f)

    def test_required_section_keys_present(self):
        """Output JSON has a key for every section in the library."""
        for key in SECTION_KEYWORDS:
            assert key in self.json_data, f"Missing key: {key}"

    def test_metadata_present(self):
        """Output JSON has metadata with expected fields."""
        assert "metadata" in self.json_data
        meta = self.json_data["metadata"]
        assert "pdf_file" in meta
        assert "total_pages" in meta
        assert "extract_time" in meta
        assert "sections_found" in meta
        assert "sections_total" in meta

    def test_metadata_pdf_file(self):
        """Metadata pdf_file matches input filename."""
        assert self.json_data["metadata"]["pdf_file"] == "test_report.pdf"

    def test_metadata_total_pages(self):
        """Metadata total_pages matches input."""
        assert self.json_data["metadata"]["total_pages"] == 200

    def test_metadata_sections_found_count(self):
        """sections_found matches count of non-null section values."""
        non_null = sum(1 for k in SECTION_KEYWORDS
                       if self.json_data[k] is not None)
        assert self.json_data["metadata"]["sections_found"] == non_null

    def test_metadata_sections_total(self):
        """sections_total is «how many sections we looked for».

        It has to track SECTION_KEYWORDS, not a literal: the fixture above only
        supplies the original 7 ids, and a hardcoded 7 would have kept passing
        while the four API-gap sections were silently absent from the output.
        """
        assert self.json_data["metadata"]["sections_total"] == len(SECTION_KEYWORDS)
        assert self.json_data["metadata"]["sections_total"] == 11

    def test_section_values_are_str_or_none(self):
        """All section values must be str or None."""
        for key in SECTION_KEYWORDS:
            val = self.json_data[key]
            assert val is None or isinstance(val, str), f"{key} has invalid type: {type(val)}"

    def test_extract_time_format(self):
        """extract_time follows YYYY-MM-DD HH:MM:SS format."""
        ts = self.json_data["metadata"]["extract_time"]
        assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", ts)


# --- Feature #73: data_pack_report.md validation ---

class TestDataPackReportSchema:
    """Validate Phase 2B output contract defined in strategies/turtle/phase2_PDF解析.md.

    Targets the live prompt tree. `prompts/` still holds the v1 copy, which is
    read-only legacy — asserting against it would let the live contract drift
    without a single test going red.
    """

    @pytest.fixture(autouse=True)
    def setup(self):
        """Read the Phase 2 prompt to validate against."""
        prompt_path = os.path.join(os.path.dirname(__file__), "..", "strategies",
                                   "turtle", "phase2_PDF解析.md")
        with open(prompt_path, encoding="utf-8") as f:
            self.prompt_content = f.read()

    def test_prompt_defines_header_template(self):
        """Phase 2 prompt defines the output header template."""
        assert "年报附注数据包" in self.prompt_content

    def test_prompt_defines_pdf_source_metadata(self):
        """Phase 2 prompt specifies PDF source info in header."""
        assert "PDF来源" in self.prompt_content

    def test_prompt_defines_p_section_headers(self):
        """Phase 2 prompt defines all P-section headers."""
        for section in ("P2", "P3", "P4", "P6", "P13"):
            assert f"## {section}" in self.prompt_content or section in self.prompt_content, \
                f"Missing P-section definition: {section}"

    def test_prompt_defines_api_gap_sections(self):
        """AUD/HLD/SEG/BUY have no fuyao endpoint, so the PDF prompt is the only
        place their extraction contract is written down. An output section that
        the prompt never defines simply never gets produced."""
        for section, title in (("AUD", "审计意见"), ("HLD", "前十名股东"),
                               ("SEG", "主营业务构成"), ("BUY", "股票回购")):
            assert f'pdf_sections.json["{section}"]' in self.prompt_content, \
                f"{section} has no extraction instruction"
            assert f"## {section}. {title}" in self.prompt_content, \
                f"{section} missing from the output template"

    def test_prompt_keeps_buyback_purpose_requirement(self):
        """§17.2's O_mm counts only cancellation-type buybacks, so the prompt has
        to demand the purpose, not just the amount."""
        assert "已回购股份的用途" in self.prompt_content
        assert "注销" in self.prompt_content

    def test_prompt_distinguishes_missing_from_zero(self):
        """空白 ≠ 0 is the rule that keeps 「接口没有这个数」 from being reported as
        a genuine zero."""
        assert "空白 ≠ 0" in self.prompt_content

    def test_prompt_defines_unit_convention(self):
        """Phase 2 prompt specifies 百万元 as unit convention."""
        assert "百万元" in self.prompt_content

    def test_prompt_defines_missing_section_warning(self):
        """Phase 2 prompt defines a warning marker for missing sections."""
        # The prompt uses ⚠️ or similar warning for sections not found in PDF
        assert "未找到" in self.prompt_content or "跳过" in self.prompt_content or "缺失" in self.prompt_content

    def test_prompt_defines_sub_section(self):
        """Phase 2 prompt includes SUB (subsidiary) conditional section."""
        assert "SUB" in self.prompt_content

    def test_prompt_defines_page_count_metadata(self):
        """Phase 2 prompt specifies page count in metadata block."""
        assert "总页数" in self.prompt_content or "total_pages" in self.prompt_content
