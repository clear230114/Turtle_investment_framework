"""Turtle Investment Framework - OtherDataMixin.

Data methods: segments, holders, audit, risk-free rate, repurchase, pledge.
A-share only.
"""

import pandas as pd

from config import get_risk_free_meta, get_risk_free_rate
from format_utils import (
    format_header,
    format_number,
    format_plain,
    format_table,
    format_text,
    is_missing,
)


def _now() -> pd.Timestamp:
    """Current time — module-level so tests can freeze it (time-window filters)."""
    return pd.Timestamp.now()


class OtherDataMixin:
    """Mixin providing other data methods for TushareClient."""

    def get_segments(self, ts_code: str) -> str:
        """Section 9: Business segment data from fina_mainbz."""

        lines = [format_header(2, "9. 主营业务构成"), ""]
        try:
            df = self._cached_call("fina_mainbz", ts_code=ts_code, type="P",
                                 fields="ts_code,end_date,bz_item,bz_sales,bz_profit,bz_cost")
        except RuntimeError:
            lines.append("数据缺失 (接口可能无权限)\n")
            return "\n".join(lines)

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        # Get latest period
        if "end_date" in df.columns:
            latest_period = df["end_date"].max()
            df = df[df["end_date"] == latest_period]

        headers = ["业务名称", "营业收入 (百万元)", "营业利润 (百万元)", "毛利率 (%)"]
        rows = []
        for _, r in df.iterrows():
            name = r.get("bz_item", "—")
            rev = r.get("bz_sales", None)
            profit = r.get("bz_profit", None)
            margin = r.get("bz_cost", None)
            # Compute gross margin if both revenue and cost available
            gm = "—"
            if not is_missing(rev) and not is_missing(margin):
                try:
                    gm = f"{(1 - float(margin)/float(rev)) * 100:.1f}"
                except (TypeError, ValueError, ZeroDivisionError):
                    gm = "—"
            rows.append([
                format_text(name),
                format_number(rev),
                format_number(profit),
                gm,
            ])

        table = format_table(headers, rows,
                             alignments=["l", "r", "r", "r"])
        lines.append(table)
        return "\n".join(lines)

    # --- Feature #25: Section 7 (partial) — Top 10 holders + audit ---

    def get_holders(self, ts_code: str) -> str:
        """Section 7 (partial): Top 10 shareholders."""

        lines = [format_header(2, "7. 股东与治理 (部分)"), ""]

        try:
            df = self._cached_call("top10_holders", ts_code=ts_code)
        except RuntimeError:
            lines.append("股东数据缺失\n")
            return "\n".join(lines)

        if df.empty:
            lines.append("股东数据缺失\n")
            return "\n".join(lines)

        # Get latest period
        if "end_date" in df.columns:
            latest = df["end_date"].max()
            df = df[df["end_date"] == latest]

        lines.append(f"*截至 {latest}*\n" if "end_date" in df.columns else "")

        headers = ["序号", "股东名称", "持股数量 (万股)", "持股比例 (%)"]
        rows = []
        for i, (_, r) in enumerate(df.head(10).iterrows(), 1):
            rows.append([
                str(i),
                format_text(r.get("holder_name")),
                format_number(r.get("hold_amount", None), divider=1e4, decimals=2),
                format_plain(r.get("hold_ratio")),
            ])

        table = format_table(headers, rows,
                             alignments=["l", "l", "r", "r"])
        lines.append(table)
        return "\n".join(lines)


    def get_audit(self, ts_code: str) -> str:
        """Audit opinion info."""

        lines = [format_header(3, "审计意见"), ""]
        try:
            df = self._cached_call("fina_audit", ts_code=ts_code,
                                 fields="ts_code,end_date,audit_result,audit_agency,audit_fees")
        except RuntimeError:
            lines.append("审计数据缺失\n")
            return "\n".join(lines)

        if df.empty:
            lines.append("审计数据缺失\n")
            return "\n".join(lines)

        df = df.sort_values("end_date", ascending=False)
        # Store the full sorted (newest-first) audit history for §13 warnings
        # so the assembly step need not re-fetch fina_audit.
        self._store["fina_audit"] = df
        df = df.head(3)
        headers = ["年度", "审计意见", "会计事务所", "审计费用 (万元)"]
        rows = []
        for _, r in df.iterrows():
            _end = r.get("end_date")
            year = str(_end)[:4] if not is_missing(_end) else "—"
            opinion = format_text(r.get("audit_result"))
            agency = format_text(r.get("audit_agency"))
            fees = r.get("audit_fees", None)
            if not is_missing(fees):
                fees_str = f"{float(fees) / 10000:.1f}"
            else:
                fees_str = "—"
            rows.append([year, opinion, agency, fees_str])

        table = format_table(headers, rows, alignments=["l", "l", "l", "r"])
        lines.append(table)
        return "\n".join(lines)

    # --- Feature #84: Section 14 — Risk-free rate ---

    def get_risk_free_rate(self, ts_code: str = "") -> str:
        """Section 14: Risk-free rate (10-year CGB yield, percent).

        The fuyao API exposes no government-bond curve, so this is a configured
        constant — see :func:`config.get_risk_free_rate`. Set
        ``FUYAO_RISK_FREE_RATE`` (e.g. ``1.85``) to override the default.

        ``FUYAO_RISK_FREE_SOURCE`` / ``FUYAO_RISK_FREE_ASOF`` are optional and
        only ever *add* provenance: when both are absent the output is byte-for-byte
        what it was before they existed. When present they turn the row from an
        unattributed assumption into a citable measurement, which is the whole
        point — a number that feeds threshold II, WACC and the DDM should say
        where it came from and as of when.
        """
        lines = [format_header(2, "14. 无风险利率"), ""]

        rate, configured = get_risk_free_rate()
        source_note, as_of = get_risk_free_meta()
        today = _now().strftime("%Y%m%d")
        # Same shape as the old yc_cb frame (trade_date desc + yield in percent),
        # so §17 / valuation_engine read it without knowing the source changed.
        # trade_date is the *quote* date when one was supplied, else today — a
        # consumer comparing it against a price date needs the former, not the
        # moment the script happened to run.
        quote_date = as_of.replace("-", "") if as_of else today
        self._store["risk_free_rate"] = pd.DataFrame(
            [{"trade_date": quote_date, "yield": rate}]
        )

        if source_note:
            source = source_note
        elif configured:
            source = "环境变量 FUYAO_RISK_FREE_RATE"
        else:
            source = "项目默认值"

        if as_of:
            table = format_table(
                ["日期", "10年期国债收益率 (%)", "数据日期", "来源"],
                [[today, f"{rate:.4f}", as_of, source]],
                alignments=["l", "r", "l", "l"],
            )
        else:
            table = format_table(
                ["日期", "10年期国债收益率 (%)", "来源"],
                [[today, f"{rate:.4f}", source]],
                alignments=["l", "r", "l"],
            )
        lines.append(table)
        lines.append("")
        if source_note and as_of:
            lines.append(
                f"*注: fuyao/同花顺接口无国债收益率曲线。此值由 Agent 检索后经 "
                f"FUYAO_RISK_FREE_RATE 写入，来源与数据日期见上表，可按此复核。*"
            )
        elif source_note:
            # A source with no date is weaker than both, but still better than an
            # unattributed number — say which half is missing rather than falling
            # back to calling an attributed value 「假设值」, which the table above
            # would then contradict.
            lines.append(
                "*注: fuyao/同花顺接口无国债收益率曲线。此值由 Agent 检索后经 "
                "FUYAO_RISK_FREE_RATE 写入，来源见上表；FUYAO_RISK_FREE_ASOF 未设，"
                "复核时需自行确认该值的时点。*"
            )
        else:
            lines.append(
                "*注: fuyao/同花顺接口无国债收益率曲线，此处为人工设定的假设值。"
                "如需精确值请查询中债估值中心并设置 FUYAO_RISK_FREE_RATE"
                "（可同时设置 FUYAO_RISK_FREE_SOURCE / FUYAO_RISK_FREE_ASOF 留下来源与日期）。*"
            )
        return "\n".join(lines)


    # --- Feature #85: Section 15 — Share repurchase ---

    def get_repurchase(self, ts_code: str) -> str:
        """Section 15: Share repurchase data from repurchase endpoint."""

        lines = [format_header(2, "15. 股票回购"), ""]
        try:
            df = self._cached_call("repurchase", ts_code=ts_code,
                                 fields="ts_code,ann_date,end_date,proc,exp_date,"
                                        "vol,amount,high_limit,low_limit")
        except RuntimeError:
            lines.append("数据缺失 (接口可能无权限)\n")
            return "\n".join(lines)

        if df.empty:
            lines.append("近3年无回购记录\n")
            return "\n".join(lines)

        # Filter to last 3 years
        three_years_ago = (_now() - pd.DateOffset(years=3)).strftime("%Y%m%d")
        if "ann_date" in df.columns:
            df = df[df["ann_date"] >= three_years_ago].copy()

        if df.empty:
            lines.append("近3年无回购记录\n")
            return "\n".join(lines)

        df = df.sort_values("ann_date", ascending=False)

        # Deduplicate: same repurchase plan appears multiple times at
        # different progress stages (董事会预案→股东大会通过→实施→完成).
        # Keep only one record per (ann_date, amount) pair.
        if "amount" in df.columns:
            df = df.drop_duplicates(subset=["ann_date", "amount"], keep="first")

        # Filter to executed repurchases only (align with dividend
        # div_proc=="实施" filtering).  Fall back to deduped full data
        # if no executed records exist.
        if "proc" in df.columns:
            executed = df[df["proc"].isin(["完成", "实施"])]
            if not executed.empty:
                df = executed

        # Cross-date dedup: same repurchase plan may appear on different
        # announcement dates (progress updates).  Deduplicate by plan identity.
        if all(c in df.columns for c in ["high_limit", "amount", "proc"]):
            completed = df[df["proc"] == "完成"].copy()
            executing = df[df["proc"] == "实施"].copy()
            other = df[~df["proc"].isin(["完成", "实施"])].copy()

            if not completed.empty:
                completed = completed.drop_duplicates(
                    subset=["amount", "high_limit"], keep="first")
            if not executing.empty:
                executing = executing.sort_values("amount", ascending=False)
                executing = executing.drop_duplicates(
                    subset=["high_limit"], keep="first")

            # If a plan already has a 完成 record, drop its 实施 records
            if not completed.empty and not executing.empty:
                completed_limits = set(completed["high_limit"].dropna())
                executing = executing[
                    ~executing["high_limit"].isin(completed_limits)]

            df = pd.concat(
                [completed, executing, other]).sort_values(
                    "ann_date", ascending=False)

        # Store filtered/deduped data for derived metrics (§17.2 O)
        self._store["repurchase"] = df

        headers = ["公告日", "进度", "回购金额 (百万元)", "回购股数 (万股)", "价格下限", "价格上限"]
        rows = []
        total_amount = 0
        for _, r in df.iterrows():
            amt = r.get("amount", None)
            vol = r.get("vol", None)
            if not is_missing(amt):
                total_amount += float(amt)
            rows.append([
                format_text(r.get("ann_date")),
                format_text(r.get("proc")),
                format_number(amt),
                format_number(vol, divider=1e4, decimals=2),
                format_plain(r.get("low_limit")),
                format_plain(r.get("high_limit")),
            ])

        table = format_table(headers, rows,
                             alignments=["l", "l", "r", "r", "r", "r"])
        lines.append(table)
        lines.append("")
        lines.append(f"近3年累计回购金额（已去重/仅完成+实施）: {format_number(total_amount)} {self._unit_label()}")
        years_span = min(3, max(1, len(set(str(r.get("ann_date", ""))[:4] for _, r in df.iterrows()))))
        lines.append(f"年均回购金额: {format_number(total_amount / years_span)} {self._unit_label()}")
        lines.append("")
        lines.append("> ⚠️ 上述金额包含所有用途（注销/员工持股/市值管理）。"
                     "O 仅计入注销型回购，Phase 3 需核实用途后调整。")
        return "\n".join(lines)

    # --- Feature #86: Section 16 — Share pledge statistics ---

    #: §16 has no fuyao endpoint. Rather than printing a bare 「数据缺失」, the
    #: section hands the Agent a shaped slot to fill by WebSearch. The shape is
    #: deliberately the same as §14's provenance table (来源 column) because the
    #: project rule for any non-API value is 来源 + 日期 + 原值.
    #:
    #: The text below must not name the previous provider: ``data_pack_market.md``
    #: is what a reader reconciles numbers against, and the only 数据来源 it may
    #: mention is the live one (guarded by ``test_cites_the_actual_data_source``).
    #: The archaeology — Tushare served this from ``pledge_stat`` — belongs in this
    #: comment and in ``docs/FUYAO_MIGRATION.md``, not in the report.
    _PLEDGE_PLACEHOLDER = (
        "*[§16 待Agent WebSearch补充线索]*\n"
        "\n"
        "数据源无股权质押接口，此处没有结构化数值。\n"
        "由 Agent 检索后按下表填写；未检索或查不到时整表保留占位，不要删除本节。\n"
        "\n"
        "| 项目 | 内容（原文表述） | 来源URL | 检索日期 |\n"
        "|:-----|:---------------|:-------|:--------|\n"
        "| 控股股东质押 | {无 / 有：描述} | {URL} | {YYYY-MM-DD} |\n"
        "| 质押比例线索 | {照抄原文，不做换算} | {URL} | {YYYY-MM-DD} |\n"
        "| 平仓/强制处置风险提示 | {无 / 有：描述} | {URL} | {YYYY-MM-DD} |\n"
        "| 近期解质押/新增质押 | {无 / 有：描述} | {URL} | {YYYY-MM-DD} |\n"
        "\n"
        "⚠️ **需人工核实**：以上为检索线索，不是接口数值。\n"
        "\n"
        "- **口径本身是歧义的**：公告里的「质押比例」既可能指占公司总股本，也可能指占该股东"
        "所持股份。照抄原文表述并连同主语一起记录（谁质押了什么的百分之几），不要自行换算成"
        "统一口径。\n"
        "- **不得进入派生链**：本节内容不写入 §17 衍生指标，不作为选股器否决门的输入。"
        "`screener_core` 的「股权质押比例」否决门保持停用并在运行报告的 `skipped_vetoes` 里列出"
        "——一个诚实的盲点比一个来源不明的数值安全。\n"
        "- **缺失 ≠ 零**：查不到就写「未找到公开披露」，不要写 0%。\n"
    )

    def get_pledge_stat(self, ts_code: str) -> str:
        """Section 16: Share pledge statistics from pledge_stat endpoint.

        fuyao has no such endpoint, so in practice this always renders the
        WebSearch placeholder. The endpoint branch is kept because the seam is
        signature-compatible with Tushare's — if a pledge endpoint ever appears,
        this method starts producing real numbers without further edits.
        """

        lines = [format_header(2, "16. 股权质押"), ""]
        try:
            df = self._cached_call("pledge_stat", ts_code=ts_code,
                                 fields="ts_code,end_date,pledge_count,"
                                        "unrest_pledge,rest_pledge,"
                                        "total_share,pledge_ratio")
        except RuntimeError:
            lines.append(self._PLEDGE_PLACEHOLDER)
            return "\n".join(lines)

        if df.empty:
            lines.append(self._PLEDGE_PLACEHOLDER)
            return "\n".join(lines)

        df = df.sort_values("end_date", ascending=False)
        latest = df.iloc[0]

        table = format_table(
            ["项目", "数值"],
            [
                ["统计日期", format_text(latest.get("end_date"))],
                ["质押笔数", format_plain(latest.get("pledge_count"), decimals=0)],
                ["无限售质押 (万股)", format_number(latest.get("unrest_pledge"), divider=1e4, decimals=2)],
                ["有限售质押 (万股)", format_number(latest.get("rest_pledge"), divider=1e4, decimals=2)],
                ["总股本 (万股)", format_number(latest.get("total_share"), divider=1e4, decimals=2)],
                ["质押比例 (%)", format_plain(latest.get("pledge_ratio"))],
            ],
            alignments=["l", "r"],
        )
        lines.append(table)
        return "\n".join(lines)
