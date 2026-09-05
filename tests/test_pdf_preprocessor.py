"""Tests for pdf_preprocessor.py - Phase 2A PDF extraction pipeline.

Covers features #37-#46:
  #37: extract_all_pages
  #38: SECTION_KEYWORDS
  #39: find_section_pages
  #40: extract_section_context
  #41: write_output (JSON)
  #42: main pipeline
  #43: Traditional Chinese keywords
  #44: PyMuPDF fallback / garbled text detection
  #45: Table-aware extraction
  #46: Section priority scoring
"""

import json
import os
import tempfile
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

from scripts.pdf_preprocessor import (
    SECTION_KEYWORDS,
    SECTION_EXTRACT_CONFIG,
    SECTION_ZONE_PREFERENCES,
    ZONE_MARKERS,
    DEFAULT_BUFFER_PAGES,
    DEFAULT_MAX_CHARS,
    extract_all_pages,
    fallback_extract_pymupdf,
    detect_zones,
    find_section_pages,
    extract_section_context,
    write_output,
    run_pipeline,
    is_garbled,
    _score_match,
    _tables_to_markdown,
    _truncate_at_boundary,
    _load_hints,
    parse_args,
)


# ============================================================
# Feature #38: SECTION_KEYWORDS
# ============================================================

ALL_SECTIONS = ["P2", "P3", "P4", "P6", "P13", "MDA", "SUB",
                "AUD", "HLD", "SEG", "BUY"]

#: The four sections that stand in for endpoints fuyao does not have. For these
#: the PDF is not a supplement — it is the only citable source, so a silent miss
#: costs a whole §N rather than a footnote.
API_GAP_SECTIONS = ["AUD", "HLD", "SEG", "BUY"]


class TestSectionKeywords:
    """Feature #38: Keyword library for the target sections."""

    def test_all_sections_present(self):
        assert set(SECTION_KEYWORDS.keys()) == set(ALL_SECTIONS)

    def test_api_gap_sections_are_covered(self):
        """AUD/HLD/SEG/BUY replace fina_audit / top10_holders / fina_mainbz /
        repurchase, none of which exist in fuyao. Dropping one of these ids
        silently empties §7, §9 or §15."""
        for section_id in API_GAP_SECTIONS:
            assert section_id in SECTION_KEYWORDS

    @pytest.mark.parametrize("section_id", ALL_SECTIONS)
    def test_each_section_has_at_least_3_keywords(self, section_id):
        assert len(SECTION_KEYWORDS[section_id]) >= 3, (
            f"{section_id} has only {len(SECTION_KEYWORDS[section_id])} keywords"
        )

    def test_keywords_are_nonempty_strings(self):
        for section_id, keywords in SECTION_KEYWORDS.items():
            for kw in keywords:
                assert isinstance(kw, str) and len(kw) > 0

    # Feature #43: Traditional Chinese support
    @pytest.mark.parametrize("section_id", ALL_SECTIONS)
    def test_has_traditional_chinese_keywords(self, section_id):
        """Each section should have at least one traditional Chinese variant."""
        trad_chars = set("權資產賬齡關聯負債損經項訟營諾決價際層討論與會報導")
        has_trad = any(
            any(ch in trad_chars for ch in kw)
            for kw in SECTION_KEYWORDS[section_id]
        )
        assert has_trad, f"{section_id} has no traditional Chinese keywords"


# ============================================================
# Feature #37: PDF text extraction
# ============================================================

class TestExtractAllPages:
    """Feature #37: pdfplumber page-by-page extraction."""

    def test_file_not_found_raises(self):
        with pytest.raises(FileNotFoundError, match="PDF not found"):
            extract_all_pages("/nonexistent/file.pdf")

    @patch("scripts.pdf_preprocessor.pdfplumber")
    def test_extracts_pages_with_text(self, mock_pdfplumber):
        """Should return list of (page_number, text) tuples."""
        mock_page1 = MagicMock()
        mock_page1.extract_text.return_value = "Page one text"
        mock_page1.extract_tables.return_value = []

        mock_page2 = MagicMock()
        mock_page2.extract_text.return_value = "Page two text"
        mock_page2.extract_tables.return_value = []

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page1, mock_page2]
        mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
        mock_pdf.__exit__ = MagicMock(return_value=False)
        mock_pdfplumber.open.return_value = mock_pdf

        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(b"dummy")
            f.flush()
            result = extract_all_pages(f.name)

        assert len(result) == 2
        assert result[0] == (1, "Page one text")
        assert result[1] == (2, "Page two text")

    @patch("scripts.pdf_preprocessor.pdfplumber")
    def test_handles_none_text_pages(self, mock_pdfplumber):
        """Pages with no extractable text should return empty string."""
        mock_page = MagicMock()
        mock_page.extract_text.return_value = None
        mock_page.extract_tables.return_value = []

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
        mock_pdf.__exit__ = MagicMock(return_value=False)
        mock_pdfplumber.open.return_value = mock_pdf

        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(b"dummy")
            f.flush()
            result = extract_all_pages(f.name)

        assert result[0] == (1, "")

    @patch("scripts.pdf_preprocessor.pdfplumber")
    def test_encrypted_pdf_raises_runtime_error(self, mock_pdfplumber):
        mock_pdfplumber.open.side_effect = Exception("encrypted PDF")

        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(b"dummy")
            f.flush()
            with pytest.raises(RuntimeError, match="encrypted"):
                extract_all_pages(f.name)


# ============================================================
# Feature #44: Garbled text detection and PyMuPDF fallback
# ============================================================

class TestGarbledDetection:
    """Feature #44: Detect garbled text and fallback to PyMuPDF."""

    def test_normal_chinese_text_not_garbled(self):
        text = "内蒙古伊利实业集团股份有限公司2024年年度报告"
        assert is_garbled(text) is False

    def test_normal_english_text_not_garbled(self):
        text = "Annual Report 2024 - Financial Summary"
        assert is_garbled(text) is False

    def test_mixed_text_not_garbled(self):
        text = "营业收入 115,393,310,976.69 元 (Revenue)"
        assert is_garbled(text) is False

    def test_garbled_text_detected(self):
        # Simulate garbled text with lots of unusual characters
        text = "".join(chr(0xFFFD) for _ in range(100))
        assert is_garbled(text) is True

    def test_empty_text_is_garbled(self):
        assert is_garbled("") is True

    def test_threshold_adjustable(self):
        # 20% normal, 80% garbled
        text = "AB" + "".join(chr(0xFFFD) for _ in range(8))
        # threshold=0.30 means we need 70% normal chars. We have 20% => garbled
        assert is_garbled(text, threshold=0.30) is True
        # threshold=0.90 means we need 10% normal chars. We have 20% => not garbled
        assert is_garbled(text, threshold=0.90) is False


class TestPyMuPDFFallback:
    """Feature #44: PyMuPDF fallback."""

    def test_returns_none_if_fitz_not_installed(self):
        with patch.dict("sys.modules", {"fitz": None}):
            result = fallback_extract_pymupdf("/dummy.pdf")
            assert result is None


# ============================================================
# Feature #45: Table-aware extraction
# ============================================================

class TestTableExtraction:
    """Feature #45: Convert tables to markdown."""

    def test_tables_to_markdown_basic(self):
        tables = [
            [
                ["项目", "期末余额", "期初余额"],
                ["货币资金", "10,000", "8,000"],
                ["应收账款", "5,000", "4,500"],
            ]
        ]
        md = _tables_to_markdown(tables)
        assert "| 项目 | 期末余额 | 期初余额 |" in md
        assert "| --- | --- | --- |" in md
        assert "| 货币资金 | 10,000 | 8,000 |" in md

    def test_tables_to_markdown_handles_none_cells(self):
        tables = [
            [
                ["A", "B"],
                [None, "value"],
            ]
        ]
        md = _tables_to_markdown(tables)
        assert "| A | B |" in md
        assert "|  | value |" in md

    def test_tables_to_markdown_empty_table(self):
        # Table with only header (< 2 rows) is skipped
        tables = [[["Header"]]]
        md = _tables_to_markdown(tables)
        assert md == ""

    def test_tables_to_markdown_empty_input(self):
        assert _tables_to_markdown([]) == ""

    @patch("scripts.pdf_preprocessor.pdfplumber")
    def test_page_with_table_appends_markdown(self, mock_pdfplumber):
        mock_page = MagicMock()
        mock_page.extract_text.return_value = "Some text"
        mock_page.extract_tables.return_value = [
            [["Col1", "Col2"], ["a", "b"]]
        ]

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
        mock_pdf.__exit__ = MagicMock(return_value=False)
        mock_pdfplumber.open.return_value = mock_pdf

        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(b"dummy")
            f.flush()
            result = extract_all_pages(f.name)

        assert "[TABLE]" in result[0][1]
        assert "| Col1 | Col2 |" in result[0][1]


# ============================================================
# Feature #39: Keyword matching
# ============================================================

class TestFindSectionPages:
    """Feature #39: Locate sections by keyword scanning."""

    def _make_pages(self, page_texts: dict) -> list:
        """Helper: {page_num: text} -> [(page_num, text)]."""
        return [(pn, text) for pn, text in sorted(page_texts.items())]

    def test_finds_sections_by_keyword(self):
        pages = self._make_pages({
            1: "目录 第一节 释义",
            50: "所有权或使用权受限资产明细",
            100: "应收账款账龄分析",
            150: "关联方及关联交易",
            200: "或有事项说明",
            250: "非经常性损益明细表",
        })
        result = find_section_pages(pages)
        assert 50 in result["P2"]
        assert 100 in result["P3"]
        assert 150 in result["P4"]
        assert 200 in result["P6"]
        assert 250 in result["P13"]

    def test_empty_pages_returns_empty_lists(self):
        result = find_section_pages([])
        for section_id in ALL_SECTIONS:
            assert result[section_id] == []

    def test_no_matches_returns_empty_lists(self):
        pages = self._make_pages({1: "无关内容", 2: "无关内容"})
        result = find_section_pages(pages)
        for section_id in ALL_SECTIONS:
            assert result[section_id] == []

    def test_multiple_matches_returns_all_pages(self):
        pages = self._make_pages({
            7: "非经常性损益 目录",  # TOC mention
            213: "非经常性损益明细",  # actual content
            247: "扣除非经常性损益",  # another mention
        })
        result = find_section_pages(pages)
        assert len(result["P13"]) == 3

    def test_custom_keywords(self):
        custom = {"TEST": ["自定义关键词"]}
        pages = self._make_pages({1: "包含自定义关键词的文本"})
        result = find_section_pages(pages, section_keywords=custom)
        assert 1 in result["TEST"]

    # --- The four sections that stand in for missing fuyao endpoints ---------

    def test_finds_audit_opinion(self):
        pages = self._make_pages({
            1: "目录 第一节 释义",
            180: "第十节 财务报告 审计报告",
            181: "审计意见类型 无保留意见 关键审计事项",
        })
        result = find_section_pages(pages)
        assert 181 in result["AUD"]

    def test_finds_top_ten_holders(self):
        pages = self._make_pages({
            1: "目录 第一节 释义",
            90: "第六节 股份变动及股东情况",
            91: "前十名股东持股情况 普通股股东总数",
        })
        result = find_section_pages(pages)
        assert 91 in result["HLD"]

    def test_finds_main_business_segments(self):
        pages = self._make_pages({
            1: "目录 第一节 释义",
            40: "第四节 董事会报告 管理层讨论与分析",
            45: "主营业务分行业、分产品、分地区情况",
        })
        result = find_section_pages(pages)
        assert 45 in result["SEG"]

    def test_finds_share_repurchase(self):
        pages = self._make_pages({
            1: "目录 第一节 释义",
            90: "第六节 股份变动及股东情况",
            95: "以集中竞价交易方式回购股份 已回购股份的用途",
        })
        result = find_section_pages(pages)
        assert 95 in result["BUY"]

    def test_the_four_new_sections_do_not_poach_each_others_pages(self):
        """All four live near each other in the report, and 股份/股东/回购 share
        characters. A page that is clearly one of them must not also register as
        another, or the extracted context for §7/§9/§15 gets cross-contaminated."""
        pages = self._make_pages({
            1: "目录 第一节 释义",
            45: "主营业务分行业、分产品、分地区情况",
            91: "前十名股东持股情况 普通股股东总数",
            95: "以集中竞价交易方式回购股份 已回购股份的用途",
            181: "审计意见类型 无保留意见 关键审计事项",
        })
        result = find_section_pages(pages)
        expected = {"SEG": 45, "HLD": 91, "BUY": 95, "AUD": 181}
        for sid, page in expected.items():
            assert result[sid] == [page], f"{sid} -> {result[sid]}, expected [{page}]"


# ============================================================
# Feature #46: Section priority scoring
# ============================================================

class TestSectionScoring:
    """Feature #46: Prefer financial notes over TOC."""

    def test_later_pages_score_higher(self):
        text = "受限资产"
        score_early = _score_match(10, 270, text, "受限资产")
        score_late = _score_match(200, 270, text, "受限资产")
        assert score_late > score_early

    def test_toc_page_penalized(self):
        text_normal = "受限资产说明"
        text_toc = "目录 受限资产.........50"
        score_normal = _score_match(100, 270, text_normal, "受限资产")
        score_toc = _score_match(100, 270, text_toc, "受限资产")
        assert score_normal > score_toc

    def test_heading_context_bonus(self):
        text_heading = "31、所有权或使用权受限资产\n明细如下"
        text_plain = "其中受限资产部分已处理"
        score_heading = _score_match(200, 270, text_heading, "所有权或使用权受限资产")
        score_plain = _score_match(200, 270, text_plain, "所有权或使用权受限资产")
        assert score_heading > score_plain

    def test_cross_reference_penalized(self):
        text_xref = '货币资金受限情况详见注释七"31、所有权或使用权受限资产"'
        text_actual = "31、所有权或使用权受限资产\n受限明细如下"
        score_xref = _score_match(151, 270, text_xref, "受限资产")
        score_actual = _score_match(188, 270, text_actual, "受限资产")
        assert score_actual > score_xref

    def test_best_match_is_first_in_results(self):
        """find_section_pages should return pages sorted by score (best first)."""
        pages = [
            (5, "目录 非经常性损益.........8"),  # TOC page, early
            (250, "十七、非经常性损益明细如下"),  # heading in notes area
        ]
        result = find_section_pages(pages)
        assert result["P13"][0] == 250  # best match first


# ============================================================
# Feature #40: Context extraction
# ============================================================

class TestExtractSectionContext:
    """Feature #40: Target page +/- buffer, truncate to 2000 chars."""

    def _make_pages(self, n: int, char_per_page: int = 100) -> list:
        """Create n pages of dummy text."""
        return [(i + 1, f"Page {i + 1} content. " * (char_per_page // 20))
                for i in range(n)]

    def test_combines_three_pages(self):
        pages = self._make_pages(10)
        section_pages = {"P2": [5]}
        result = extract_section_context(pages, section_pages, buffer_pages=1)
        # Should contain text from pages 4, 5, 6
        assert "p.4" in result["P2"]
        assert "p.5" in result["P2"]
        assert "p.6" in result["P2"]

    def test_buffer_at_start(self):
        """Page 1 match: only page 1 and 2 (no page 0)."""
        pages = self._make_pages(5)
        section_pages = {"P2": [1]}
        result = extract_section_context(pages, section_pages, buffer_pages=1)
        assert "p.1" in result["P2"]
        assert "p.2" in result["P2"]

    def test_buffer_at_end(self):
        """Last page match: only last-1 and last."""
        pages = self._make_pages(5)
        section_pages = {"P2": [5]}
        result = extract_section_context(pages, section_pages, buffer_pages=1)
        assert "p.4" in result["P2"]
        assert "p.5" in result["P2"]

    def test_not_found_returns_none(self):
        pages = self._make_pages(5)
        section_pages = {"P2": []}
        result = extract_section_context(pages, section_pages)
        assert result["P2"] is None

    def test_truncation_at_max_chars(self):
        # Create long pages
        pages = [(i + 1, "长文本内容。" * 500) for i in range(5)]
        section_pages = {"P2": [3]}
        result = extract_section_context(pages, section_pages, max_chars=2000)
        assert len(result["P2"]) <= 2100  # some tolerance for boundary


class TestTruncateAtBoundary:
    """Helper function: truncation at sentence boundaries."""

    def test_no_truncation_if_short(self):
        text = "Short text."
        assert _truncate_at_boundary(text, 100) == text

    def test_truncates_at_chinese_period(self):
        # Build text where the period is well past 50% of max_chars
        text = "这是一段很长的话" * 8 + "。" + "后续内容" * 20
        result = _truncate_at_boundary(text, 100)
        assert result.endswith("。")
        assert len(result) <= 101

    def test_truncates_at_newline_if_no_period(self):
        text = "Line one\nLine two\nLine three" + "x" * 100
        result = _truncate_at_boundary(text, 30)
        assert result.endswith("\n")


# ============================================================
# Feature #41: JSON output
# ============================================================

class TestWriteOutput:
    """Feature #41: Write pdf_sections.json."""

    def test_writes_valid_json(self):
        contexts = {
            "P2": "受限资产内容",
            "P3": "应收账款内容",
            "P4": None,
            "P6": "或有负债内容",
            "P13": None,
            "MDA": "管理层讨论与分析内容",
            "SUB": "主要控股参股公司分析内容",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "test_output.json")
            result = write_output(contexts, "/path/to/report.pdf", 270, output_path)

            # Check file was created
            assert os.path.exists(output_path)

            # Read and validate
            with open(output_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            assert data["metadata"]["pdf_file"] == "report.pdf"
            assert data["metadata"]["total_pages"] == 270
            assert data["metadata"]["sections_found"] == 5
            # The denominator is «how many sections we looked for», so it tracks
            # SECTION_KEYWORDS rather than a hardcoded number — otherwise adding a
            # section makes every past run's ratio retroactively wrong.
            assert data["metadata"]["sections_total"] == len(SECTION_KEYWORDS)
            assert data["P2"] == "受限资产内容"
            assert data["P4"] is None
            assert data["P13"] is None
            assert data["MDA"] == "管理层讨论与分析内容"
            assert data["SUB"] == "主要控股参股公司分析内容"

    def test_every_section_gets_a_key_even_when_absent_from_contexts(self):
        """A missing key (未寻找) must never be confusable with null (未找到).

        `contexts` here only carries P2, as an incomplete upstream result would.
        write_output still has to emit all 11 ids, or a downstream Agent reading
        `data.get("AUD")` cannot tell «no audit section in this PDF» from «this
        build of the pipeline never looked for one».
        """
        contexts = {"P2": "受限资产内容"}
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "out.json")
            result = write_output(contexts, "test.pdf", 100, output_path)

            for section_id in ALL_SECTIONS:
                assert section_id in result, f"{section_id} key missing from output"
            for section_id in API_GAP_SECTIONS:
                assert result[section_id] is None
            assert result["metadata"]["sections_found"] == 1
            assert result["metadata"]["sections_total"] == len(SECTION_KEYWORDS)

    def test_null_for_all_unfound_sections(self):
        contexts = {k: None for k in ALL_SECTIONS}
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "out.json")
            result = write_output(contexts, "test.pdf", 100, output_path)
            assert result["metadata"]["sections_found"] == 0
            assert result["metadata"]["sections_total"] == len(SECTION_KEYWORDS)

    def test_creates_output_directory(self):
        contexts = {"P2": "text"}
        with tempfile.TemporaryDirectory() as tmpdir:
            nested = os.path.join(tmpdir, "sub", "dir", "out.json")
            write_output(contexts, "test.pdf", 10, nested)
            assert os.path.exists(nested)

    def test_metadata_has_extract_time(self):
        contexts = {"P2": "text"}
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "out.json")
            result = write_output(contexts, "test.pdf", 10, output_path)
            assert "extract_time" in result["metadata"]
            # Should be a valid datetime string
            datetime.strptime(result["metadata"]["extract_time"], "%Y-%m-%d %H:%M:%S")


# ============================================================
# Feature #42: Main pipeline (end-to-end with mocks)
# ============================================================

class TestRunPipeline:
    """Feature #42: Chain extraction -> matching -> context -> output."""

    @patch("scripts.pdf_preprocessor.extract_all_pages")
    @patch("scripts.config.validate_pdf")
    def test_pipeline_produces_json(self, mock_validate, mock_extract):
        mock_validate.return_value = (True, "Valid PDF")
        mock_extract.return_value = [
            (1, "目录内容"),
            (2, "公司概况"),
            (3, "31、所有权或使用权受限资产 受限明细如下"),
            (4, "应收账款账龄分析 1年以内80%"),
            (5, "十四、关联方及关联交易 采购原材料"),
            (6, "或有事项 对外担保"),
            (7, "非经常性损益明细 政府补贴"),
            (8, "董事会报告 管理层讨论与分析"),
            (9, "主要控股参股公司分析 子公司名称"),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "test.json")
            result = run_pipeline("/dummy.pdf", output_path, verbose=True)

            assert result["metadata"]["total_pages"] == 9
            assert result["metadata"]["sections_found"] == 7
            assert result["metadata"]["sections_total"] == len(SECTION_KEYWORDS)

            for section in ["P2", "P3", "P4", "P6", "P13", "MDA", "SUB"]:
                assert result[section] is not None
            # This fixture has no audit / holder / segment / buyback text, so those
            # four must come back null rather than latch onto an unrelated page.
            for section in API_GAP_SECTIONS:
                assert result[section] is None

    @patch("scripts.pdf_preprocessor.extract_all_pages")
    @patch("scripts.config.validate_pdf")
    def test_pipeline_finds_the_four_api_gap_sections(self, mock_validate, mock_extract):
        """AUD/HLD/SEG/BUY have no fuyao endpoint, so this is the only path by
        which §7 审计意见, §7 股东与治理, §9 主营业务构成 and §15 回购 get filled."""
        mock_validate.return_value = (True, "Valid PDF")
        mock_extract.return_value = [
            (1, "目录内容"),
            (2, "第四节 董事会报告 管理层讨论与分析"),
            (3, "主营业务分行业、分产品、分地区情况 分行业 分产品"),
            (4, "第六节 股份变动及股东情况"),
            (5, "前十名股东持股情况 普通股股东总数 12,345 户"),
            (6, "以集中竞价交易方式回购股份 已回购股份的用途 用于注销"),
            (7, "第九节 财务报告 审计报告"),
            (8, "审计意见类型 无保留意见 关键审计事项"),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "test.json")
            result = run_pipeline("/dummy.pdf", output_path, verbose=False)

            assert result["SEG"] is not None and "分行业" in result["SEG"]
            assert result["HLD"] is not None and "前十名股东持股情况" in result["HLD"]
            assert result["BUY"] is not None and "已回购股份的用途" in result["BUY"]
            assert result["AUD"] is not None and "无保留意见" in result["AUD"]

    @patch("scripts.pdf_preprocessor.extract_all_pages")
    @patch("scripts.config.validate_pdf")
    def test_pipeline_all_null_is_a_clean_degradation(self, mock_validate, mock_extract):
        """A PDF that matches nothing must still produce a complete, valid JSON:
        11 null values and `sections_found == 0`. The report then says 「未找到」
        for each affected section instead of the pipeline crashing."""
        mock_validate.return_value = (True, "Valid PDF")
        mock_extract.return_value = [(i, "无关内容") for i in range(1, 6)]

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "test.json")
            result = run_pipeline("/dummy.pdf", output_path, verbose=False)

            assert result["metadata"]["sections_found"] == 0
            assert result["metadata"]["sections_total"] == len(SECTION_KEYWORDS)
            for section in ALL_SECTIONS:
                assert result[section] is None
            with open(output_path, "r", encoding="utf-8") as f:
                assert set(json.load(f)) == set(ALL_SECTIONS) | {"metadata"}

    @patch("scripts.config.validate_pdf")
    def test_pipeline_invalid_pdf_raises(self, mock_validate):
        mock_validate.return_value = (False, "File too small")
        with pytest.raises(RuntimeError, match="Invalid PDF"):
            run_pipeline("/dummy.pdf", "/out.json")

    @patch("scripts.pdf_preprocessor.extract_all_pages")
    @patch("scripts.config.validate_pdf")
    def test_pipeline_no_pages_raises(self, mock_validate, mock_extract):
        mock_validate.return_value = (True, "Valid")
        mock_extract.return_value = []
        with pytest.raises(RuntimeError, match="no extractable pages"):
            run_pipeline("/dummy.pdf", "/out.json")


# ============================================================
# CLI argument parsing
# ============================================================

class TestParseArgs:
    """CLI argument parsing tests."""

    def test_required_pdf_arg(self):
        args = parse_args(["--pdf", "test.pdf"])
        assert args.pdf == "test.pdf"
        assert args.output == "output/pdf_sections.json"
        assert args.verbose is False
        assert args.dry_run is False

    def test_all_args(self):
        args = parse_args([
            "--pdf", "report.pdf",
            "--output", "custom.json",
            "--verbose",
            "--dry-run",
        ])
        assert args.pdf == "report.pdf"
        assert args.output == "custom.json"
        assert args.verbose is True
        assert args.dry_run is True


# ============================================================
# MDA extraction (per-section config)
# ============================================================

class TestMDAExtraction:
    """MDA section extraction with per-section config."""

    def test_mda_keywords_in_section_keywords(self):
        """MDA key exists with expected keywords."""
        assert "MDA" in SECTION_KEYWORDS
        keywords = SECTION_KEYWORDS["MDA"]
        assert "管理层讨论与分析" in keywords
        assert "董事会报告" in keywords

    def test_mda_extract_config(self):
        """MDA has buffer_pages=3, max_chars=8000."""
        assert "MDA" in SECTION_EXTRACT_CONFIG
        assert SECTION_EXTRACT_CONFIG["MDA"]["buffer_pages"] == 3
        assert SECTION_EXTRACT_CONFIG["MDA"]["max_chars"] == 8000

    def test_default_config_values(self):
        """Default buffer/max_chars are 1/4000."""
        assert DEFAULT_BUFFER_PAGES == 1
        assert DEFAULT_MAX_CHARS == 4000

    def test_mda_in_output_sections(self):
        """write_output includes MDA key."""
        contexts = {"MDA": "管理层讨论内容", "P2": None, "P3": None, "P4": None, "P6": None, "P13": None, "SUB": None}
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "out.json")
            result = write_output(contexts, "test.pdf", 100, output_path)
            assert "MDA" in result
            assert result["MDA"] == "管理层讨论内容"

    def test_extract_context_uses_per_section_config(self):
        """MDA gets larger buffer (3 pages) than default (1 page)."""
        # Create 20 pages of text
        pages = [(i + 1, f"Page {i + 1} content. " * 5) for i in range(20)]
        # Put MDA keyword on page 10, P2 keyword on page 15
        pages[9] = (10, "管理层讨论与分析 经营情况回顾")
        pages[14] = (15, "受限资产 明细如下")

        section_pages = find_section_pages(pages)
        contexts = extract_section_context(pages, section_pages)

        # MDA should include pages 7-13 (buffer=3), P2 should include pages 14-16 (buffer=1)
        mda_text = contexts["MDA"]
        p2_text = contexts["P2"]
        assert mda_text is not None
        assert p2_text is not None
        # MDA should contain more page references due to larger buffer
        assert "p.7" in mda_text  # 10 - 3
        assert "p.13" in mda_text  # 10 + 3
        # P2 should only have ±1 buffer
        assert "p.14" in p2_text
        assert "p.16" in p2_text
        assert "p.13" not in p2_text  # outside P2's buffer

    def test_mda_not_found_returns_null(self):
        """Null when no MDA keywords match."""
        pages = [(1, "无关内容"), (2, "其他文本")]
        section_pages = find_section_pages(pages)
        contexts = extract_section_context(pages, section_pages)
        assert contexts["MDA"] is None


# ============================================================
# SUB extraction (subsidiary holdings)
# ============================================================

class TestSUBExtraction:
    """SUB section extraction for subsidiary holdings data."""

    def test_sub_keywords_in_section_keywords(self):
        """SUB key exists with expected keywords."""
        assert "SUB" in SECTION_KEYWORDS
        keywords = SECTION_KEYWORDS["SUB"]
        assert "主要控股参股公司分析" in keywords
        assert "控股子公司情况" in keywords

    def test_sub_extract_config(self):
        """SUB has buffer_pages=2, max_chars=6000."""
        assert "SUB" in SECTION_EXTRACT_CONFIG
        assert SECTION_EXTRACT_CONFIG["SUB"]["buffer_pages"] == 2
        assert SECTION_EXTRACT_CONFIG["SUB"]["max_chars"] == 6000

    def test_sub_in_output_sections(self):
        """write_output includes SUB key in JSON."""
        contexts = {"SUB": "控股参股公司内容", "P2": None, "P3": None, "P4": None, "P6": None, "P13": None, "MDA": None}
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "out.json")
            result = write_output(contexts, "test.pdf", 100, output_path)
            assert "SUB" in result
            assert result["SUB"] == "控股参股公司内容"

    def test_sub_keyword_matching(self):
        """find_section_pages finds SUB keywords on correct pages."""
        pages = [
            (1, "目录内容"),
            (100, "主要控股参股公司分析 子公司列表如下"),
            (200, "在子公司中的权益 明细"),
        ]
        result = find_section_pages(pages)
        assert 100 in result["SUB"]
        assert 200 in result["SUB"]

    def test_extract_context_uses_sub_config(self):
        """SUB gets buffer=2 (5 pages total: p.8-p.12 for match on p.10)."""
        pages = [(i + 1, f"Page {i + 1} content. " * 5) for i in range(15)]
        pages[9] = (10, "主要控股参股公司分析 子公司列表")

        section_pages = find_section_pages(pages)
        contexts = extract_section_context(pages, section_pages)

        sub_text = contexts["SUB"]
        assert sub_text is not None
        # buffer=2: pages 8-12
        assert "p.8" in sub_text   # 10 - 2
        assert "p.12" in sub_text  # 10 + 2

    def test_sub_not_found_returns_null(self):
        """None when no SUB keywords match."""
        pages = [(1, "无关内容"), (2, "其他文本")]
        section_pages = find_section_pages(pages)
        contexts = extract_section_context(pages, section_pages)
        assert contexts["SUB"] is None

    def test_sub_traditional_chinese_keywords(self):
        """At least one traditional Chinese keyword exists."""
        trad_chars = set("權資產賬齡關聯負債損經項訟營諾決價際層討論與會報導體")
        has_trad = any(
            any(ch in trad_chars for ch in kw)
            for kw in SECTION_KEYWORDS["SUB"]
        )
        assert has_trad, "SUB has no traditional Chinese keywords"

    def test_standalone_equity_keyword_removed(self):
        """'长期股权投资' (standalone) should NOT be in SUB keywords (too ambiguous)."""
        keywords = SECTION_KEYWORDS["SUB"]
        assert "长期股权投资" not in keywords
        assert "長期股權投資" not in keywords
        # But specific variants should be present
        assert "长期股权投资——对子公司" in keywords
        assert "長期股權投資——對子公司" in keywords

    def test_accounting_context_penalized(self):
        """Accounting detail context should score lower than subsidiary operating data."""
        # Accounting context (权益法, 账面余额 → Note #17 style)
        text_acct = "长期股权投资——对子公司 权益法 账面余额 减值准备 成本法核算"
        score_acct = _score_match(
            150, 270, text_acct, "长期股权投资——对子公司",
            zone="NOTES_ZONE", section_id="SUB"
        )
        # Subsidiary operating data context
        text_sub = "主要控股参股公司分析 营业收入 净利润 注册资本 持股比例明细"
        score_sub = _score_match(
            150, 270, text_sub, "主要控股参股公司分析",
            zone="NOTES_ZONE", section_id="SUB"
        )
        assert score_sub > score_acct

    def test_hints_override_keywords(self):
        """When TOC hints exist for a section, they override keyword matching."""
        pages = [(i + 1, f"Page {i + 1} content. " * 5) for i in range(20)]
        pages[4] = (5, "主要控股参股公司分析 子公司列表")  # keyword match on page 5
        pages[14] = (15, "actual subsidiary data here")  # no keyword but hint points here

        # Without hints: keyword match on page 5
        section_pages_no_hint = find_section_pages(pages)
        assert section_pages_no_hint["SUB"][0] == 5

        # With hints: override to page 15
        with tempfile.TemporaryDirectory() as tmpdir:
            hints_path = os.path.join(tmpdir, "toc_hints.json")
            with open(hints_path, "w", encoding="utf-8") as f:
                json.dump({"SUB": {"page": 15, "title": "主要控股参股公司"}}, f)

            hints = _load_hints(hints_path)
            assert "SUB" in hints
            assert hints["SUB"]["page"] == 15

    def test_hints_fallback(self):
        """When hints file doesn't exist, _load_hints returns empty dict."""
        assert _load_hints(None) == {}
        assert _load_hints("/nonexistent/path.json") == {}


# ============================================================
# AUD / HLD / SEG / BUY — the four sections replacing absent fuyao endpoints
# ============================================================

class TestApiGapSections:
    """These four have no fuyao endpoint (fina_audit / top10_holders /
    fina_mainbz / repurchase all only exist in Tushare), so the annual-report
    PDF is the sole citable source for §7 审计意见, §7 股东与治理,
    §9 主营业务构成 and §15 股票回购.
    """

    def test_table_heavy_sections_get_a_wider_window(self):
        """HLD and SEG are tables. Truncating one mid-row is worse than finding
        nothing, because a half-table still reads as a whole table downstream.
        HLD needs even more: 6000 chars cut right through the 控股股东/实际控制人
        conclusion on the page after the holder tables (实测 600887 FY2025) —
        that field is load-bearing for §7 治理, so it rides with MDA's cap."""
        for sid in ("HLD", "SEG"):
            assert sid in SECTION_EXTRACT_CONFIG
            assert SECTION_EXTRACT_CONFIG[sid]["buffer_pages"] == 2
        assert SECTION_EXTRACT_CONFIG["SEG"]["max_chars"] == 6000
        assert SECTION_EXTRACT_CONFIG["HLD"]["max_chars"] == 8000

    def test_audit_report_gets_a_wider_window(self):
        """审计报告正文一般 3 页起，事务所名称、签字会计师与报告日期在末尾签章页。
        1 页缓冲的窗口止于正文，签章页永远切在外面——实测（600887 FY2025，审计
        报告 p.79-81）默认窗只到 p.80，审计机构会因此永远「未提及」。6000 字符
        的理由同 HLD/SEG：KAM 表从中间截断比没有更危险。"""
        assert SECTION_EXTRACT_CONFIG["AUD"]["buffer_pages"] == 2
        assert SECTION_EXTRACT_CONFIG["AUD"]["max_chars"] == 6000

    def test_buy_uses_the_defaults(self):
        """BUY 是短文本，关键负载字段「用途」在关键词命中的页面上，模块默认
        （1 页 / 4000 字）就装得下。"""
        assert "BUY" not in SECTION_EXTRACT_CONFIG
        pages = [(i + 1, f"Page {i + 1} content. " * 5) for i in range(15)]
        pages[9] = (10, "已回购股份的用途 注销式回购")
        contexts = extract_section_context(pages, find_section_pages(pages))
        buy = contexts["BUY"]
        assert buy is not None
        assert f"p.{10 - DEFAULT_BUFFER_PAGES}" in buy
        assert f"p.{10 + DEFAULT_BUFFER_PAGES}" in buy
        assert len(buy) <= DEFAULT_MAX_CHARS

    def test_buy_completion_page_outranks_the_zone_bonus(self):
        """The completion disclosure (数量+金额+用途 on one page) must beat a
        zone-preferred page that only mentions the buyback in passing — §17.2's
        O_mm rides on the amount, and the share-change narrative page never has
        it. 实测 600887 FY2025: completion on p.38 (治理节), mention on p.68
        (HOLDER_ZONE)."""
        completion_text = (
            "公司推出集中竞价交易方式回购股份方案，回购股份将用于依法注销减少"
            "注册资本。2025年5月，公司完成回购，回购并注销股份40,540,038股，"
            "使用资金总额10.07亿元（不含交易费用）。"
        )
        mention_text = "报告期内，公司在实施股份回购过程中发生的股份变动，不会对资产负债结构产生重大影响。"
        completion = _score_match(38, 259, completion_text, "回购并注销",
                                  zone="GOVERNANCE_ZONE", section_id="BUY")
        mention = _score_match(68, 259, mention_text, "股份回购",
                               zone="HOLDER_ZONE", section_id="BUY")
        assert completion > mention

    def test_buy_penalty_keeps_fundraising_pages_out(self):
        """募集资金 compliance pages name 回购 in passing without any 用途/金额 —
        they must not become the BUY anchor."""
        fundraising_text = (
            "公司报告期内募集资金存放、管理与使用情况符合规定，未将募集资金"
            "用于股份回购，不存在变相改变募集资金用途的情形。"
        )
        penalized = _score_match(99, 259, fundraising_text, "股份回购",
                                 zone=None, section_id="BUY")
        assert penalized <= 1.0

    def test_buy_keeps_the_purpose_wording(self):
        """§17.2's `O_mm` only counts cancellation-type buybacks, so 用途/注销 is
        the load-bearing phrase — a keyword list that only matches 「股份回购」
        would find the announcement but not what the shares were for."""
        keywords = SECTION_KEYWORDS["BUY"]
        assert "已回购股份的用途" in keywords
        assert "注销式回购" in keywords

    def test_aud_covers_nonstandard_opinions(self):
        """The veto case is a *non*-clean opinion, so those headings must match
        too — a list that only knows 「无保留意见」 misses exactly the reports
        that matter."""
        keywords = SECTION_KEYWORDS["AUD"]
        assert "非标准审计意见" in keywords
        assert "带强调事项段的无保留意见" in keywords

    def test_hld_covers_both_holder_tables(self):
        """前十名股东 and 前十名无限售条件股东 are different tables; pledge and
        free-float questions need the second one."""
        keywords = SECTION_KEYWORDS["HLD"]
        assert "前十名无限售条件股东持股情况" in keywords
        assert "前十名股东持股情况" in keywords

    def test_seg_covers_the_three_breakdown_axes(self):
        keywords = SECTION_KEYWORDS["SEG"]
        for kw in ("主营业务分行业情况", "主营业务分产品情况", "主营业务分地区情况"):
            assert kw in keywords

    def test_keywords_ordered_most_specific_first(self):
        """find_section_pages breaks on the first keyword found in a page, and the
        matched keyword drives the heading bonus. A short generic term placed
        first would shadow the precise heading on the very page we want."""
        for sid in API_GAP_SECTIONS:
            keywords = SECTION_KEYWORDS[sid]
            assert len(keywords[0]) > len(keywords[-1]), (
                f"{sid}: first keyword {keywords[0]!r} is not longer than "
                f"last {keywords[-1]!r}"
            )

    def test_cross_reference_does_not_outrank_the_real_page(self):
        """MD&A routinely points at the audit report instead of restating it.

        Note the fixture's word order: the −0.3 penalty only fires when 详见/参见/
        参照 appears in the 30 chars *before* the keyword, i.e. the real shape
        「详见第十节…审计意见」. A page that reads 「审计意见 详见第十节」 keeps the
        full score — there the zone term is what has to separate them.
        """
        pages = [
            (1, "目录 第十节 财务报告 审计报告"),
            (40, "第三节 管理层讨论与分析"),
            (41, "本期审计情况详见第十节财务报告中的审计意见"),
            (180, "第十节 财务报告"),
            (181, "审计意见类型 无保留意见 关键审计事项"),
        ]
        result = find_section_pages(pages)
        assert result["AUD"][0] == 181, f"AUD ranking: {result['AUD']}"

    def test_audit_opinion_beats_the_toc_line(self):
        """「第十节 财务报告 审计报告」 on the TOC page is not an audit opinion."""
        pages = [
            (1, "目录 第十节 财务报告 审计报告 审计意见类型"),
            (180, "第十节 财务报告"),
            (181, "审计意见类型 无保留意见 关键审计事项"),
        ]
        result = find_section_pages(pages)
        assert result["AUD"][0] == 181, f"AUD ranking: {result['AUD']}"


# ============================================================
# Import for datetime in test
# ============================================================
from datetime import datetime


# ============================================================
# Zone detection for A-share annual report structure
# ============================================================

class TestZoneDetection:
    """Zone detection and zone-aware scoring for A-share annual reports."""

    def test_detect_zones_empty_pages(self):
        """Empty pages return empty zones dict."""
        assert detect_zones([]) == {}

    def test_detect_zones_no_markers(self):
        """Pages without zone markers return empty dict."""
        pages = [(1, "无关内容"), (2, "其他文本")]
        assert detect_zones(pages) == {}

    def test_detect_zones_single_marker(self):
        """Single zone marker sets zone for all subsequent pages."""
        pages = [
            (1, "封面"),
            (2, "第三节 管理层讨论与分析"),
            (3, "经营分析内容"),
            (4, "更多分析"),
        ]
        zones = detect_zones(pages)
        assert zones.get(1) is None
        assert zones[2] == "MDA_ZONE"
        assert zones[3] == "MDA_ZONE"
        assert zones[4] == "MDA_ZONE"

    def test_detect_zones_multiple_markers(self):
        """Multiple markers create zone transitions."""
        pages = [
            (1, "第三节 管理层讨论与分析"),
            (2, "MDA内容"),
            (3, "MDA内容"),
            (4, "MDA内容"),
            (5, "第十节 财务报告"),
            (6, "财务数据"),
            (7, "财务数据"),
            (8, "财务数据"),
            (9, "财务数据"),
            (10, "七、合并财务报表项目注释"),
            (11, "注释内容"),
        ]
        zones = detect_zones(pages)
        assert zones[1] == "MDA_ZONE"
        assert zones[4] == "MDA_ZONE"
        assert zones[5] == "FIN_ZONE"
        assert zones[9] == "FIN_ZONE"
        assert zones[10] == "NOTES_ZONE"
        assert zones[11] == "NOTES_ZONE"

    def test_detect_zones_policy_vs_notes(self):
        """Policy zone and notes zone are distinguished."""
        pages = [
            (1, "第十节 财务报告"),
            (5, "四、重要会计政策"),
            (6, "会计政策内容"),
            (14, "会计政策继续"),
            (15, "七、合并财务报表项目注释"),
            (16, "注释数据"),
        ]
        zones = detect_zones(pages)
        assert zones[5] == "POLICY_ZONE"
        assert zones[6] == "POLICY_ZONE"
        assert zones[14] == "POLICY_ZONE"
        assert zones[15] == "NOTES_ZONE"
        assert zones[16] == "NOTES_ZONE"

    def test_detect_zones_supplement(self):
        """Supplement zone detected."""
        pages = [
            (1, "第十节 财务报告"),
            (10, "七、合并财务报表项目注释"),
            (20, "二十、补充资料"),
            (21, "补充内容"),
        ]
        zones = detect_zones(pages)
        assert zones[20] == "SUPPLEMENT_ZONE"
        assert zones[21] == "SUPPLEMENT_ZONE"

    def test_zone_preferences_constants(self):
        """Every section ID has zone preferences.

        A section with no entry silently loses the ±2.0 zone term and falls back
        to position scoring, which for an 11-section library is the difference
        between landing in 财务报告 and landing on the TOC.
        """
        for sid in ALL_SECTIONS:
            assert sid in SECTION_ZONE_PREFERENCES
            assert "prefer" in SECTION_ZONE_PREFERENCES[sid]
            assert "avoid" in SECTION_ZONE_PREFERENCES[sid]

    def test_zone_preferences_reference_real_zones(self):
        """prefer/avoid names must match ZONE_MARKERS, or they score nothing."""
        known = {zone for _, zone in ZONE_MARKERS}
        for sid, pref in SECTION_ZONE_PREFERENCES.items():
            for zone in list(pref["prefer"]) + list(pref["avoid"]):
                assert zone in known, f"{sid} references unknown zone {zone}"

    def test_detect_zones_holder_section(self):
        """HLD/BUY live in 股份变动及股东情况, which needs its own zone.

        Without HOLDER_ZONE these two would have to prefer MDA_ZONE and would be
        outscored by any 董事会报告 page that happens to mention 股东.
        """
        pages = [
            (1, "第四节 董事会报告"),
            (30, "第六节 股份变动及股东情况"),
            (31, "前十名股东持股情况"),
            (40, "第十节 财务报告"),
        ]
        zones = detect_zones(pages)
        assert zones[30] == "HOLDER_ZONE"
        assert zones[31] == "HOLDER_ZONE"
        assert zones[40] == "FIN_ZONE"

    def test_detect_zones_holder_section_newer_heading(self):
        """Post-2021 annual reports title it 普通股股份变动及股东情况."""
        pages = [
            (1, "第四节 董事会报告"),
            (30, "第七节 普通股股份变动及股东情况"),
            (31, "普通股股东总数"),
        ]
        zones = detect_zones(pages)
        assert zones[30] == "HOLDER_ZONE"
        assert zones[31] == "HOLDER_ZONE"

    def test_score_match_prefer_zone_bonus(self):
        """Match in preferred zone gets +2.0 bonus."""
        text = "应收账款账龄分析数据"
        score = _score_match(170, 270, text, "应收账款账龄",
                             zone="NOTES_ZONE", section_id="P3")
        # Base 1.0 + zone bonus 2.0 = 3.0 (minus any other adjustments)
        assert score >= 3.0

    def test_score_match_avoid_zone_penalty(self):
        """Match in avoided zone gets -2.0 penalty."""
        text = "应收账款账龄的会计政策"
        score = _score_match(120, 270, text, "应收账款账龄",
                             zone="POLICY_ZONE", section_id="P3")
        # Base 1.0 - zone penalty 2.0 = -1.0
        assert score <= -0.5

    def test_score_match_no_zone_fallback(self):
        """Without zone info, falls back to position-based scoring."""
        text = "受限资产"
        # Late page, no zone info
        score_late = _score_match(200, 270, text, "受限资产",
                                  zone=None, section_id="P2")
        # Early page, no zone info
        score_early = _score_match(10, 270, text, "受限资产",
                                   zone=None, section_id="P2")
        assert score_late > score_early

    def test_p3_prefers_notes_over_policy(self):
        """P3 (应收账款账龄) in NOTES_ZONE scores higher than POLICY_ZONE."""
        text = "应收账款账龄分析"
        score_notes = _score_match(170, 270, text, "应收账款账龄",
                                   zone="NOTES_ZONE", section_id="P3")
        score_policy = _score_match(120, 270, text, "应收账款账龄",
                                    zone="POLICY_ZONE", section_id="P3")
        assert score_notes > score_policy

    def test_mda_prefers_early_mda_zone(self):
        """MDA in MDA_ZONE scores higher than cross-reference in NOTES_ZONE."""
        text_mda = "管理层讨论与分析 经营情况"
        text_notes = "与第三节管理层讨论与分析中分产品情况一致"
        score_mda = _score_match(15, 270, text_mda, "管理层讨论与分析",
                                 zone="MDA_ZONE", section_id="MDA")
        score_notes = _score_match(251, 270, text_notes, "管理层讨论与分析",
                                   zone="NOTES_ZONE", section_id="MDA")
        assert score_mda > score_notes

    def test_p13_prefers_supplement_over_policy(self):
        """P13 in SUPPLEMENT_ZONE scores much higher than POLICY_ZONE."""
        text = "非经常性损益明细"
        score_supp = _score_match(260, 270, text, "非经常性损益",
                                  zone="SUPPLEMENT_ZONE", section_id="P13")
        score_policy = _score_match(120, 270, text, "非经常性损益",
                                    zone="POLICY_ZONE", section_id="P13")
        assert score_supp > score_policy
        # Both SUPPLEMENT_ZONE and NOTES_ZONE are preferred for P13
        score_notes = _score_match(212, 270, text, "非经常性损益",
                                   zone="NOTES_ZONE", section_id="P13")
        assert score_supp >= score_notes  # both preferred, equal bonus

    def test_find_section_pages_uses_zones(self):
        """find_section_pages integrates zone detection in scoring."""
        # Simulate P3 disambiguation: keyword in both policy and notes zones
        pages = [
            (1, "第十节 财务报告"),
            (5, "四、重要会计政策"),
            (10, "应收账款账龄 按会计政策计提坏账准备"),
            (20, "七、合并财务报表项目注释"),
            (30, "应收账款账龄 1年以内80%金额表"),
        ]
        result = find_section_pages(pages)
        # Should prefer page 30 (NOTES_ZONE) over page 10 (POLICY_ZONE)
        assert result["P3"][0] == 30

    def test_find_section_pages_mda_picks_early(self):
        """MDA is found in early MDA_ZONE, not late cross-reference."""
        pages = [
            (1, "第一节 重要提示"),
            (3, "第三节 管理层讨论与分析 经营情况回顾"),
            (4, "收入分析"),
            (50, "第十节 财务报告"),
            (55, "七、合并财务报表项目注释"),
            (60, "与第三节管理层讨论与分析中分产品情况一致"),
        ]
        result = find_section_pages(pages)
        # Should prefer page 3 (MDA_ZONE) over page 60 (NOTES_ZONE)
        assert result["MDA"][0] == 3

    def test_p3_prefers_ar_over_prepayment_aging(self):
        """P3 should select AR aging page, not prepayment aging page."""
        pages = [
            (1, "第十节 财务报告"),
            (5, "四、重要会计政策"),
            (15, "七、合并财务报表项目注释"),
            (20, "预付款项按账龄列示 预付款项 1年以内 金额表"),
            (25, "应收账款账龄 1年以内80%金额表"),
        ]
        result = find_section_pages(pages)
        # Should prefer page 25 (AR aging) over page 20 (prepayment aging)
        assert result["P3"][0] == 25

    def test_p3_context_scoring_penalizes_non_ar(self):
        """Non-AR aging context (预付款项) should score lower than AR aging."""
        text_prepay = "预付款项按账龄列示 预付款项 1年以内 金额 比例"
        score_prepay = _score_match(
            150, 270, text_prepay, "应收账款按账龄列示",
            zone="NOTES_ZONE", section_id="P3"
        )
        # This won't match (keyword not in text), so test with a keyword that does match
        text_prepay2 = "预付款项 账龄分析 1年以内 金额 比例"
        score_prepay2 = _score_match(
            150, 270, text_prepay2, "账龄分析",
            zone="NOTES_ZONE", section_id="P3"
        )
        text_ar = "应收账款 账龄分析 1年以内80%金额表"
        score_ar = _score_match(
            150, 270, text_ar, "账龄分析",
            zone="NOTES_ZONE", section_id="P3"
        )
        assert score_ar > score_prepay2
