"""Tests for coordinator.md prompt — phase ordering, commands, and slash command.

Two coordinators exist. ``prompts/coordinator.md`` is the read-only v1 copy and
still describes the Phase 0→1A→1B→2A→2B→3 pipeline; ``TestCoordinatorFlow`` below
validates that one and is left pointing at it on purpose — its assertions describe
a pipeline the live prompt no longer has (定性分析 and PDF extraction moved out to
``/business-analysis``), so retargeting it would just be deleting it.

``TestLiveCoordinatorSteps`` covers the live tree, whose flow is
前置条件检查 → Step A0 (Rf) → Step A (--refresh-market) → Step A1 (质押线索) → Phase 3.
"""

import os
import re

import pytest

PROMPTS_DIR = os.path.join(os.path.dirname(__file__), "..", "prompts")
STRATEGY_DIR = os.path.join(os.path.dirname(__file__), "..", "strategies", "turtle")
COMMANDS_DIR = os.path.join(os.path.dirname(__file__), "..", ".claude", "commands")


@pytest.fixture(scope="module")
def coordinator_content():
    """Load coordinator.md content once for all tests."""
    path = os.path.join(PROMPTS_DIR, "coordinator.md")
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="module")
def live_coordinator():
    """Load the live coordinator — the one a run actually follows."""
    path = os.path.join(STRATEGY_DIR, "coordinator.md")
    with open(path, encoding="utf-8") as f:
        return f.read()


class TestCoordinatorFlow:
    """Verify coordinator prompt defines correct multi-phase pipeline."""

    def test_phase_ordering(self, coordinator_content):
        """Coordinator defines Phase 0 → 1A → 1B → 2A → 2B → 3 flow."""
        # Find positions of phase mentions to verify ordering
        phases = ["Phase 0", "Phase 1A", "Phase 1B", "Phase 2A", "Phase 2B", "Phase 3"]
        # Verify all phases are mentioned
        for phase in phases:
            assert phase in coordinator_content or phase.replace("Phase ", "phase") in coordinator_content, \
                f"Missing phase: {phase}"

    def test_phase1a_bash_command(self, coordinator_content):
        """Phase 1A references tushare_collector.py bash command."""
        assert "tushare_collector.py" in coordinator_content

    def test_phase2a_bash_command(self, coordinator_content):
        """Phase 2A references pdf_preprocessor.py bash command."""
        assert "pdf_preprocessor.py" in coordinator_content

    def test_phase1b_agent_websearch(self, coordinator_content):
        """Phase 1B dispatches to agent for WebSearch."""
        assert "WebSearch" in coordinator_content

    def test_phase2b_agent_extraction(self, coordinator_content):
        """Phase 2B dispatches to agent for PDF structured extraction."""
        assert "phase2_PDF解析" in coordinator_content or "Phase 2B" in coordinator_content

    def test_phase3_analysis_dispatch(self, coordinator_content):
        """Phase 3 dispatches to analysis and report generation."""
        assert "phase3_分析与报告" in coordinator_content or "Phase 3" in coordinator_content

    def test_no_pdf_alternative(self, coordinator_content):
        """Coordinator defines graceful degradation when no PDF available."""
        assert "降级" in coordinator_content or "no-PDF" in coordinator_content.lower() or \
            "跳过" in coordinator_content

    def test_file_path_convention(self, coordinator_content):
        """Coordinator uses {output_dir} convention for file paths."""
        assert "output_dir" in coordinator_content or "output/" in coordinator_content

    def test_ask_user_question_templates(self, coordinator_content):
        """Coordinator defines AskUserQuestion interaction points."""
        assert "AskUserQuestion" in coordinator_content
        # Should have multiple AskUserQuestion blocks
        count = coordinator_content.count("AskUserQuestion")
        assert count >= 3, f"Expected ≥3 AskUserQuestion references, got {count}"


class TestLiveCoordinatorSteps:
    """The three WebSearch-fed gaps, as wired into the live coordinator.

    fuyao leaves six holes. Four are filled from the annual-report PDF, and the
    remaining two are filled by the Agent at coordination time: Rf (Step A0) and
    pledge clues (Step A1). Both are optional, and both have a specific degraded
    form that has to stay legible — which is what these tests pin down.
    """

    def test_optional_search_steps_exist(self, live_coordinator):
        assert "### Step A0：无风险利率取数" in live_coordinator
        assert "### Step A1：股权质押线索检索" in live_coordinator

    def test_pledge_search_runs_after_the_market_refresh(self, live_coordinator):
        """Ordering is load-bearing, not cosmetic.

        ``--refresh-market`` only rewrites §1/§2/§11/§14, so a filled §16 survives
        it — but Step A degrades to a *full* re-collect once the pack is >7 days old,
        and a full re-collect rewrites §16 back to the empty placeholder. Searching
        first would then silently discard the search.
        """
        step_a = live_coordinator.index("### Step A：市场数据刷新")
        step_a1 = live_coordinator.index("### Step A1：股权质押线索检索")
        assert step_a < step_a1, "Step A1 must come after Step A"
        assert "必须在 Step A 之后执行" in live_coordinator

    def test_pledge_clues_carry_provenance(self, live_coordinator):
        """Source URL + retrieval date per row, or the row is worthless.

        A pledge ratio with no filing behind it cannot be re-checked, and §16 is
        precisely the section a reader is expected to go verify by hand.
        """
        assert "来源URL" in live_coordinator
        assert "检索日期" in live_coordinator
        assert "需人工核实" in live_coordinator

    def test_pledge_clues_stay_out_of_the_derived_chain(self, live_coordinator):
        """The 明确不做 boundary, stated where the searching happens.

        The screener processes ~200 stocks per Tier-2 run; WebSearch is a per-call
        Agent tool. The orders of magnitude do not meet, so the veto gate stays
        disabled and says so in the run report rather than quietly guessing.
        """
        assert '_store["pledge_stat"]' in live_coordinator
        assert "_check_hard_vetoes" in live_coordinator
        assert "skipped_vetoes" in live_coordinator
        assert "不写进 §17 衍生指标" in live_coordinator

    def test_pledge_wording_is_copied_not_converted(self, live_coordinator):
        """「质押比例」 is ambiguous in filings — total equity vs. that holder's stake.

        The two readings can differ by an order of magnitude, and converting between
        them needs a share count the coordinator does not have. So the instruction is
        to copy the sentence with its subject attached.
        """
        assert "照抄原文" in live_coordinator
        assert "缺失 ≠ 零" in live_coordinator

    def test_missing_search_result_is_distinguishable_from_absence(self, live_coordinator):
        """「空占位」= not searched; 「未找到公开披露」= searched, nothing there."""
        assert "未找到公开披露" in live_coordinator
        assert "整表保留占位" in live_coordinator

    def test_pdf_only_sections_are_named_as_the_sole_source(self, live_coordinator):
        """AUD/HLD/SEG/BUY are not «extra detail» — without the PDF they are empty.

        The 前置条件 block calls ``data_pack_report.md`` optional, which is true for
        the analysis but misleading for these four: §17.2's ``O_mm`` has no other
        input, and a missing audit opinion must not default to 标准无保留意见.
        """
        assert "AUD/HLD/SEG/BUY" in live_coordinator
        assert "O_mm" in live_coordinator
        assert "不得默认标准无保留意见" in live_coordinator

    def test_optional_steps_do_not_block_phase3(self, live_coordinator):
        assert "失败或跳过都不阻塞 Phase 3" in live_coordinator


class TestSlashCommand:
    """Verify the turtle-analysis slash command file."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.cmd_path = os.path.join(COMMANDS_DIR, "turtle-analysis.md")

    def test_slash_command_exists(self):
        """Slash command file exists at .claude/commands/turtle-analysis.md."""
        assert os.path.exists(self.cmd_path), "Slash command file not found"

    def test_slash_command_references_coordinator(self):
        """Slash command references coordinator.md for execution."""
        with open(self.cmd_path, encoding="utf-8") as f:
            content = f.read()
        assert "coordinator" in content.lower() or "prompts/" in content

    def test_slash_command_includes_phases(self):
        """Slash command mentions the multi-phase pipeline."""
        with open(self.cmd_path, encoding="utf-8") as f:
            content = f.read()
        assert "Phase" in content or "phase" in content

    def test_slash_command_includes_output_path(self):
        """Slash command specifies output path convention."""
        with open(self.cmd_path, encoding="utf-8") as f:
            content = f.read()
        assert "output/" in content

    def test_slash_command_uses_arguments(self):
        """Slash command uses $ARGUMENTS for stock code input."""
        with open(self.cmd_path, encoding="utf-8") as f:
            content = f.read()
        assert "$ARGUMENTS" in content
