"""Turtle Investment Framework - FinancialsMixin.

Financial statement get_* methods: basic info, market data, income, balance sheet,
cashflow, dividends, weekly prices, financial indicators. A-share only.
"""

import pandas as pd

from format_utils import (DASH, format_header, format_number, format_plain,
                          format_table, format_text, is_missing)
from fuyao import derive


def _date_cell(value) -> str:
    """Render a date column value, or 「—」 when it is absent.

    Not ``str(value or "—")``: the adapters fill unsourced columns with ``pd.NA``,
    and ``bool(pd.NA)`` raises ``TypeError: boolean value of NA is ambiguous`` —
    so the short form would abort the whole section rather than print a dash.
    A float ``nan`` is the other trap: it is *truthy*, so the same short form
    would print the literal string "nan".

    §6's 登记日 hits both cases on every real run, because the ex-dividend event
    feed carries no record date.
    """
    return format_text(value)


def _extreme_at(df, value_col: str, date_col: str, *, mode: str = "max"):
    """``(极值, 发生日期)`` for one column, tolerant of an all-missing column.

    Returns ``(None, None)`` when nothing is comparable. The obvious spelling,
    ``df.loc[df[col].idxmax(), date_col]``, has three separate failure modes on a
    column the API could not supply:

    * ``Series.idxmax`` over all-NA returns ``nan`` on pandas 2 (with a
      ``FutureWarning``) and **raises ``ValueError``** on pandas 3 — so the same
      code breaks differently on the two runtimes this project runs on.
    * ``df.loc[nan, date_col]`` then raises ``KeyError: nan``.
    * ``assemble_data_pack`` wraps each section in ``except Exception``, so that
      ``KeyError`` never reaches a traceback: it is written into the document as
      「数据获取失败: nan」 and the *entire* §2/§11 section disappears. One
      unavailable column should cost one cell, not a section.

    ``to_numeric(errors="coerce")`` first because the NA-filled columns arrive as
    ``object`` dtype, where ``.idxmax()`` compares strings against floats.
    """
    if value_col not in df.columns or date_col not in df.columns:
        return None, None
    series = pd.to_numeric(df[value_col], errors="coerce").dropna()
    if series.empty:
        return None, None
    idx = series.idxmax() if mode == "max" else series.idxmin()
    return series.loc[idx], df.loc[idx, date_col]


def _value_at_date(value, date, decimals: int = 2) -> str:
    """``"15.83 (20160914)"`` — the value, with the date it occurred on.

    Falls back to the bare number when the date is missing, and to 「—」 when the
    value is. The date is deliberately *not* required: a high with no known date is
    still a usable high.
    """
    if is_missing(value):
        return format_plain(value, decimals=decimals)
    shown = format_plain(value, decimals=decimals)
    return f"{shown} ({date})" if not is_missing(date) else shown


def _pct_change(numerator, denominator, decimals: int = 1) -> str:
    """``(num / den - 1) * 100`` as a percent string, or 「—」.

    Guards both missing operands and ``den == 0``. Zero is not hypothetical:
    a suspended or newly-listed name can carry a 0 low, and the unguarded form
    raises ``ZeroDivisionError`` for a Python float or yields ``inf`` for numpy —
    which then renders as the literal 「inf%」.
    """
    if is_missing(numerator) or is_missing(denominator):
        return DASH
    try:
        num, den = float(numerator), float(denominator)
    except (TypeError, ValueError):
        return DASH
    if den == 0 or num != num or den != den:
        return DASH
    return f"{(num / den - 1) * 100:.{decimals}f}%"


def _drawdown_pct(latest, peak, decimals: int = 1) -> str:
    """``(1 - latest / peak) * 100`` — distance *below* a peak, as a percent.

    Same guards as :func:`_pct_change`; kept separate so the two call sites read
    as what they mean instead of as a sign trick.
    """
    if is_missing(latest) or is_missing(peak):
        return DASH
    try:
        num, den = float(latest), float(peak)
    except (TypeError, ValueError):
        return DASH
    if den == 0 or num != num or den != den:
        return DASH
    return f"{(1 - num / den) * 100:.{decimals}f}%"


class FinancialsMixin:
    """Mixin providing financial statement methods for TushareClient."""

    # --- Feature #14: Section 1 — Basic company info ---

    def get_basic_info(self, ts_code: str) -> str:
        """Section 1: Basic company info from stock_basic + daily_basic."""

        basic = self._cached_basic_call("stock_basic", ts_code=ts_code,
                                       fields="ts_code,name,industry,area,market,exchange,list_date,fullname")
        if basic.empty:
            return format_header(2, "1. 基本信息") + "\n\n数据缺失\n"

        row = basic.iloc[0]

        # Get latest daily_basic for valuation
        daily = self._safe_call("daily_basic", ts_code=ts_code,
                                fields="ts_code,trade_date,close,pe_ttm,pb,total_mv,circ_mv,total_share,float_share")
        val_rows = []
        if not daily.empty:
            # Broker VIP relays may return rows oldest-first; enforce newest-first
            # so iloc[0] (and every downstream _store["basic_info"] consumer) is the latest.
            if "trade_date" in daily.columns:
                daily = daily.sort_values("trade_date", ascending=False).reset_index(drop=True)
            self._store["basic_info"] = daily
            d = daily.iloc[0]
            val_rows = [
                ["当前价格", format_plain(d.get("close"))],
                ["PE (TTM)", format_plain(d.get("pe_ttm"))],
                ["PB", format_plain(d.get("pb"))],
                ["总市值 (万元)", format_number(d.get('total_mv', None), divider=1, decimals=2)],
                ["流通市值 (万元)", format_number(d.get('circ_mv', None), divider=1, decimals=2)],
            ]

        lines = [format_header(2, "1. 基本信息"), ""]
        info_table = format_table(
            ["项目", "内容"],
            [
                ["股票代码", format_text(row.get("ts_code"))],
                ["公司名称", format_text(row.get("name"))],
                ["全称", format_text(row.get("fullname"))],
                ["行业", format_text(row.get("industry"))],
                ["地区", format_text(row.get("area"))],
                ["交易所", format_text(row.get("exchange"))],
                ["上市日期", format_text(row.get("list_date"))],
            ] + val_rows,
            alignments=["l", "r"],
        )
        lines.append(info_table)
        return "\n".join(lines)



    # --- Feature #15: Section 2 — Market data ---

    def get_market_data(self, ts_code: str) -> str:
        """Section 2: Current price and 52-week range."""

        today = pd.Timestamp.now().strftime("%Y%m%d")
        year_ago = (pd.Timestamp.now() - pd.DateOffset(years=1)).strftime("%Y%m%d")

        df = self._safe_call("daily", ts_code=ts_code,
                             start_date=year_ago, end_date=today,
                             fields="ts_code,trade_date,open,high,low,close,vol,amount")
        lines = [format_header(2, "2. 市场行情"), ""]

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        # Broker VIP relays may return rows oldest-first; enforce newest-first
        if "trade_date" in df.columns:
            df = df.sort_values("trade_date", ascending=False).reset_index(drop=True)
        latest_close = df.iloc[0]["close"]
        high_52w, high_date = _extreme_at(df, "high", "trade_date", mode="max")
        low_52w, low_date = _extreme_at(df, "low", "trade_date", mode="min")
        avg_vol = pd.to_numeric(df["vol"], errors="coerce").mean() \
            if "vol" in df.columns else None

        table = format_table(
            ["指标", "数值"],
            [
                ["最新收盘价", format_plain(latest_close)],
                ["52周最高", _value_at_date(high_52w, high_date)],
                ["52周最低", _value_at_date(low_52w, low_date)],
                ["52周涨跌幅", (_pct_change(latest_close, low_52w) + " (自低点)")
                 if not is_missing(low_52w) and not is_missing(latest_close) else DASH],
                ["日均成交量 (手)", format_number(avg_vol, divider=1, decimals=0)],
            ],
            alignments=["l", "r"],
        )
        lines.append(table)
        return "\n".join(lines)



    # --- Feature #16: Section 3 — Consolidated income statement ---

    def get_income(self, ts_code: str, report_type: str = "1") -> str:
        """Section 3: Five-year consolidated income statement."""

        df = self._cached_call("income", ts_code=ts_code,
                             report_type=report_type,
                             fields="ts_code,end_date,report_type,"
                                    "revenue,oper_cost,biz_tax_surchg,"
                                    "sell_exp,admin_exp,rd_exp,fin_exp,"
                                    "assets_impair_loss,credit_impa_loss,"
                                    "fv_value_chg_gain,invest_income,asset_disp_income,"
                                    "operate_profit,non_oper_income,non_oper_exp,"
                                    "total_profit,income_tax,"
                                    "n_income,n_income_attr_p,minority_gain,"
                                    "basic_eps,diluted_eps,dt_eps")
        # Map Tushare API field names → project internal names
        _INCOME_RENAME = {
            "biz_tax_surchg": "biz_tax_surch",
            "fin_exp": "finance_exp",
            "credit_impa_loss": "credit_impair_loss",
        }
        if not df.empty:
            df.rename(columns=_INCOME_RENAME, inplace=True)
        section_label = "3P. 母公司利润表" if report_type == "6" else "3. 合并利润表"
        lines = [format_header(2, section_label), ""]

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        df, years = self._prepare_display_periods(df)

        # Store for derived metrics
        store_key = "income_parent" if report_type == "6" else "income"
        self._store[store_key] = df
        self._store[store_key + "_years"] = years

        if not years:
            lines.append("无年报数据\n")
            return "\n".join(lines)

        fields = [
            ("营业收入", "revenue"),
            ("营业成本", "oper_cost"),
            ("税金及附加", "biz_tax_surch"),
            ("销售费用", "sell_exp"),
            ("管理费用", "admin_exp"),
            ("研发费用", "rd_exp"),
            ("财务费用", "finance_exp"),
            ("资产减值损失", "assets_impair_loss"),
            ("信用减值损失", "credit_impair_loss"),
            ("公允价值变动收益", "fv_value_chg_gain"),
            ("投资收益", "invest_income"),
            ("资产处置收益", "asset_disp_income"),
            ("营业利润", "operate_profit"),
            ("营业外收入", "non_oper_income"),
            ("营业外支出", "non_oper_exp"),
            ("利润总额", "total_profit"),
            ("所得税费用", "income_tax"),
            ("净利润", "n_income"),
            ("归母净利润", "n_income_attr_p"),
            ("少数股东损益", "minority_gain"),
            ("基本EPS", "basic_eps"),
            ("稀释EPS", "diluted_eps"),
        ]

        if report_type == "6":
            _exclude = {"minority_gain", "basic_eps", "diluted_eps", "credit_impair_loss"}
            fields = [(label, col) for label, col in fields if col not in _exclude]

        headers = ["项目 (百万元)"] + years
        rows = []
        for label, col in fields:
            row = [label]
            for _, r in df.iterrows():
                val = r.get(col)
                if col in ("basic_eps", "diluted_eps", "dt_eps"):
                    row.append(format_plain(val))
                else:
                    row.append(format_number(val))
            rows.append(row)

        table = format_table(headers, rows,
                             alignments=["l"] + ["r"] * len(years))
        lines.append(table)
        lines.append("")
        lines.append("*单位: 百万元 (原始数据 / 1,000,000), EPS为元/股*")
        return "\n".join(lines)



    # --- Feature #17: Section 3P — Parent company income ---

    def get_income_parent(self, ts_code: str) -> str:
        """Section 3P: Five-year parent-company income statement."""
        return self.get_income(ts_code, report_type="6")

    # --- Feature #18: Section 4 — Consolidated balance sheet ---

    def get_balance_sheet(self, ts_code: str, report_type: str = "1") -> str:
        """Section 4: Five-year consolidated balance sheet."""

        df = self._cached_call("balancesheet", ts_code=ts_code,
                             report_type=report_type,
                             fields="ts_code,end_date,report_type,"
                                    "money_cap,trad_asset,notes_receiv,"
                                    "accounts_receiv,oth_receiv,inventories,"
                                    "oth_cur_assets,total_cur_assets,"
                                    "lt_eqt_invest,fix_assets,cip,"
                                    "intang_assets,goodwill,total_assets,"
                                    "st_borr,notes_payable,acct_payable,"
                                    "contract_liab,adv_receipts,"
                                    "payroll_payable,taxes_payable,oth_payable,"
                                    "non_cur_liab_due_1y,oth_cur_liab,"
                                    "total_cur_liab,lt_borr,bond_payable,"
                                    "lt_payable,lease_liab,provisions,defer_inc_non_cur_liab,"
                                    "total_liab,defer_tax_assets,defer_tax_liab,"
                                    "total_hldr_eqy_exc_min_int,minority_int")
        section_label = "4P. 母公司资产负债表" if report_type == "6" else "4. 合并资产负债表"
        lines = [format_header(2, section_label), ""]

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        df, years = self._prepare_display_periods(df)

        # Store for derived metrics
        store_key = "balance_sheet_parent" if report_type == "6" else "balance_sheet"
        self._store[store_key] = df
        self._store[store_key + "_years"] = years

        if not years:
            lines.append("无年报数据\n")
            return "\n".join(lines)

        fields = [
            ("货币资金", "money_cap"),
            ("交易性金融资产", "trad_asset"),
            ("应收票据", "notes_receiv"),
            ("应收账款", "accounts_receiv"),
            ("其他应收款", "oth_receiv"),
            ("存货", "inventories"),
            ("其他流动资产", "oth_cur_assets"),
            ("流动资产合计", "total_cur_assets"),
            ("长期股权投资", "lt_eqt_invest"),
            ("固定资产", "fix_assets"),
            ("在建工程", "cip"),
            ("无形资产", "intang_assets"),
            ("商誉", "goodwill"),
            ("总资产", "total_assets"),
            ("短期借款", "st_borr"),
            ("应付票据", "notes_payable"),
            ("应付账款", "acct_payable"),
            ("合同负债", "contract_liab"),
            ("预收款项", "adv_receipts"),
            ("应付职工薪酬", "payroll_payable"),
            ("应交税费", "taxes_payable"),
            ("其他应付款", "oth_payable"),
            ("一年内到期非流动负债", "non_cur_liab_due_1y"),
            ("其他流动负债", "oth_cur_liab"),
            ("流动负债合计", "total_cur_liab"),
            ("长期借款", "lt_borr"),
            ("应付债券", "bond_payable"),
            ("长期应付款", "lt_payable"),
            ("租赁负债", "lease_liab"),
            ("预计负债", "provisions"),
            ("递延收益", "defer_inc_non_cur_liab"),
            ("总负债", "total_liab"),
            ("递延所得税资产", "defer_tax_assets"),
            ("递延所得税负债", "defer_tax_liab"),
            ("归母所有者权益", "total_hldr_eqy_exc_min_int"),
            ("少数股东权益", "minority_int"),
        ]

        # Feature #81: For parent company, use subset of fields
        if report_type == "6":
            fields = [
                ("货币资金", "money_cap"),
                ("长期股权投资", "lt_eqt_invest"),
                ("总资产", "total_assets"),
                ("短期借款", "st_borr"),
                ("长期借款", "lt_borr"),
                ("应付债券", "bond_payable"),
                ("一年内到期非流动负债", "non_cur_liab_due_1y"),
                ("总负债", "total_liab"),
                ("归母权益", "total_hldr_eqy_exc_min_int"),
            ]

        headers = ["项目 (百万元)"] + years
        rows = []
        for label, col in fields:
            row = [label]
            for _, r in df.iterrows():
                row.append(format_number(r.get(col)))
            rows.append(row)

        table = format_table(headers, rows,
                             alignments=["l"] + ["r"] * len(years))
        lines.append(table)
        lines.append("")
        lines.append("*单位: 百万元*")
        return "\n".join(lines)



    # --- Feature #19: Section 4P — Parent company balance sheet ---

    def get_balance_sheet_parent(self, ts_code: str) -> str:
        """Section 4P: Five-year parent-company balance sheet."""
        return self.get_balance_sheet(ts_code, report_type="6")

    # --- Feature #20: Section 5 — Cash flow statement ---

    def get_cashflow(self, ts_code: str) -> str:
        """Section 5: Five-year cash flow statement with FCF calculation."""

        df = self._cached_call("cashflow", ts_code=ts_code,
                             report_type="1",
                             fields="ts_code,end_date,report_type,"
                                    "n_cashflow_act,n_cashflow_inv_act,"
                                    "n_cash_flows_fnc_act,c_pay_acq_const_fiolta,"
                                    "depr_fa_coga_dpba,amort_intang_assets,"
                                    "lt_amort_deferred_exp,"
                                    "c_pay_dist_dpcp_int_exp,"
                                    "c_pay_to_staff,c_paid_for_taxes,"
                                    "n_recp_disp_fiolta,receiv_tax_refund,"
                                    "c_recp_return_invest")
        lines = [format_header(2, "5. 现金流量表"), ""]

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        df, years = self._prepare_display_periods(df)

        # Store for derived metrics
        self._store["cashflow"] = df
        self._store["cashflow_years"] = years

        if not years:
            lines.append("无年报数据\n")
            return "\n".join(lines)

        headers = ["项目 (百万元)"] + years
        rows = []

        simple_fields = [
            ("经营活动现金流 (OCF)", "n_cashflow_act"),
            ("投资活动现金流", "n_cashflow_inv_act"),
            ("筹资活动现金流", "n_cash_flows_fnc_act"),
            ("资本支出(购建固定资产等)", "c_pay_acq_const_fiolta"),
            ("支付给职工现金", "c_pay_to_staff"),
            ("支付的各项税费", "c_paid_for_taxes"),
            ("处置固定资产收回现金", "n_recp_disp_fiolta"),
            ("收到税费返还", "receiv_tax_refund"),
            ("取得投资收益收到现金", "c_recp_return_invest"),
            ("分配股利偿付利息", "c_pay_dist_dpcp_int_exp"),
        ]
        for label, col in simple_fields:
            row = [label]
            for _, r in df.iterrows():
                row.append(format_number(r.get(col)))
            rows.append(row)

        # D&A = 固定资产折旧 + 无形资产摊销 + 长期待摊费用摊销
        da_row = ["折旧与摊销 (D&A)"]
        for _, r in df.iterrows():
            depr = r.get("depr_fa_coga_dpba")
            amort_intang = r.get("amort_intang_assets")
            amort_deferred = r.get("lt_amort_deferred_exp")
            vals = [v for v in [depr, amort_intang, amort_deferred]
                    if not is_missing(v)]
            if vals:
                da_row.append(format_number(sum(float(v) for v in vals)))
            else:
                da_row.append("—")
        rows.append(da_row)

        # FCF = OCF - |Capex| (values are in raw yuan, format_number divides by 1e6)
        fcf_row = ["自由现金流 (FCF)"]
        for _, r in df.iterrows():
            ocf = r.get("n_cashflow_act")
            capex = r.get("c_pay_acq_const_fiolta")
            if not is_missing(ocf) and not is_missing(capex):
                fcf = float(ocf) - abs(float(capex))
                fcf_row.append(format_number(fcf))
            else:
                fcf_row.append("—")
        rows.append(fcf_row)

        table = format_table(headers, rows,
                             alignments=["l"] + ["r"] * len(years))
        lines.append(table)
        lines.append("")
        lines.append("*单位: 百万元; FCF = OCF - |Capex|*")
        return "\n".join(lines)



    # --- Feature #21: Section 6 — Dividend history ---

    def get_dividends(self, ts_code: str) -> str:
        """Section 6: Dividend history.

        The source has no dividend endpoint — the rows are rebuilt from the
        ex-dividend event feed, one row per event, with the report period inferred
        from the ex-date (see ``fuyao.adapters.adapt_dividend``). Two consequences
        shape this section:

        Events are **aggregated** per report period rather than de-duplicated. The
        old ``drop_duplicates(subset=["end_date"])`` was there to drop Tushare's
        预案/实施 stage rows for one period; against an event feed it silently
        discards the second payment of an interim-plus-final payer.

        The 总分红 column is an **estimate**. Without ``base_share`` the distributed
        amount is not observable, so it is 每股分红 × 该期加权平均股数, the share count
        being ``归母净利润 ÷ 基本每股收益`` for the same period — the right base for
        that period's dividend, but a weighted average rather than the record-date
        count. 分红率 (§17.1) does not use it: a ratio of two per-share figures needs
        no share count at all.
        """

        df = self._cached_call("dividend", ts_code=ts_code,
                             fields="ts_code,end_date,ann_date,div_proc,"
                                    "stk_div,cash_div_tax,record_date,"
                                    "ex_date,_derived_end_date")
        lines = [format_header(2, "6. 分红历史"), ""]

        if df.empty:
            lines.append("暂无分红数据\n")
            return "\n".join(lines)

        # Filter for completed dividends
        df = df[df["div_proc"] == "实施"].copy()
        df = df.sort_values("end_date", ascending=False)
        # Limit by year count (not row count) — a company may pay multiple dividends per year
        df["_year"] = df["end_date"].astype(str).str[:4]
        top_years = df["_year"].drop_duplicates().head(5).tolist()
        df = df[df["_year"].isin(top_years)].drop(columns=["_year"])

        # Store the un-aggregated events: §17.1 sums per year itself, and a
        # consumer wanting the latest single payment needs the event, not a total.
        self._store["dividends"] = df

        if df.empty:
            lines.append("暂无已实施分红\n")
            return "\n".join(lines)

        eps_by_year, profit_by_year = self._annual_per_share_lookups()

        headers = ["年度", "每股现金分红(税前)", "每股送股", "登记日", "除权日",
                   "总分红 (百万元, 估算)"]
        rows = []
        derived_period = False
        for year, group in self._group_dividends_by_period(df):
            cash_div = group["cash_div"]
            stk_div = group["stk_div"]
            shares = derive.total_share_from_eps(
                profit_by_year.get(year), eps_by_year.get(year))
            total_div = None if shares is None else cash_div * shares
            derived_period = derived_period or group["derived_period"]
            rows.append([
                year if group["events"] == 1 else f"{year} ({group['events']}次)",
                f"{cash_div:.4f}",
                f"{stk_div:.2f}" if stk_div else "—",
                group["record_date"],
                group["ex_date"],
                "—" if total_div is None else format_number(total_div),
            ])

        table = format_table(headers, rows,
                             alignments=["l", "r", "r", "l", "l", "r"])
        lines.append(table)
        lines.append("")
        lines.append("> 总分红 = 每股现金分红 × 该期加权平均股数（归母净利润÷基本每股收益）"
                     "推算，数据源无分红基数股本；分红率见 §17.1，按每股口径计算，不受此估算影响。")
        if derived_period:
            lines.append("> 报告期由除权除息日推断（1-8月→上年年报，9-12月→当年中报），"
                         "个别年份归属可能与年报口径不一致。")
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _group_dividends_by_period(df):
        """Aggregate one-row-per-event dividends into one row per report period.

        Yields ``(year, {...})`` newest year first. Cash and stock dividends are
        summed; the dates shown are the most recent event's, since a period with
        two payments has two of each and the latest is the one a reader is
        checking against a price chart.
        """
        out = []
        for year in dict.fromkeys(df["end_date"].astype(str).str[:4]):
            g = df[df["end_date"].astype(str).str[:4] == year]
            cash = pd.to_numeric(g.get("cash_div_tax"), errors="coerce").fillna(0).sum()
            stk = pd.to_numeric(g.get("stk_div"), errors="coerce").fillna(0).sum()
            latest = g.iloc[0]
            derived = bool(g.get("_derived_end_date", pd.Series([False])).any())
            out.append((year, {
                "cash_div": float(cash),
                "stk_div": float(stk),
                "record_date": _date_cell(latest.get("record_date")),
                "ex_date": _date_cell(latest.get("ex_date")),
                "events": int(len(g)),
                "derived_period": derived,
            }))
        return out

    def _annual_per_share_lookups(self):
        """``({year: basic_eps}, {year: n_income_attr_p})`` from the stored income.

        Returns empty dicts when §3 has not run — ``get_dividends`` is callable on
        its own, and a missing 总分红 column is a better outcome than an exception.
        """
        eps_by_year: dict[str, float | None] = {}
        profit_by_year: dict[str, float | None] = {}
        income_df = self._get_annual_df("income")
        if income_df.empty:
            return eps_by_year, profit_by_year
        for _, r in income_df.iterrows():
            year = str(r["end_date"])[:4]
            eps_by_year[year] = self._safe_float(r.get("basic_eps"))
            profit_by_year[year] = self._safe_float(r.get("n_income_attr_p"))
        return eps_by_year, profit_by_year

    # --- Feature #22: Section 11 + Appendix A — 10-year weekly prices ---

    def get_weekly_prices(self, ts_code: str) -> str:
        """Section 11 + Appendix A: 10-year weekly price history."""

        today = pd.Timestamp.now().strftime("%Y%m%d")
        ten_years_ago = (pd.Timestamp.now() - pd.DateOffset(years=10)).strftime("%Y%m%d")

        df = self._cached_call("weekly", ts_code=ts_code,
                             start_date=ten_years_ago, end_date=today,
                             fields="ts_code,trade_date,open,high,low,close,vol,amount")
        lines = [format_header(2, "11. 十年周线行情"), ""]

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        df = df.sort_values("trade_date", ascending=True)

        # Store for derived metrics
        self._store["weekly_prices"] = df

        # 10-year summary
        high_10y, high_date = _extreme_at(df, "high", "trade_date", mode="max")
        low_10y, low_date = _extreme_at(df, "low", "trade_date", mode="min")
        latest_close = df.iloc[-1]["close"]

        summary_table = format_table(
            ["指标", "数值"],
            [
                ["10年最高", _value_at_date(high_10y, high_date)],
                ["10年最低", _value_at_date(low_10y, low_date)],
                ["最新收盘", format_plain(latest_close)],
                # 回撤 is 「how far below the high」, i.e. the negation of the
                # high→latest change, so the sign is flipped rather than the
                # operands swapped.
                ["距最高回撤", _drawdown_pct(latest_close, high_10y)],
                ["距最低涨幅", _pct_change(latest_close, low_10y)],
            ],
            alignments=["l", "r"],
        )
        lines.append(summary_table)
        lines.append("")

        # Annual summary
        df["year"] = df["trade_date"].str[:4]
        annual = df.groupby("year").agg(
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            avg_vol=("vol", "mean"),
        ).reset_index()
        annual = annual.sort_values("year", ascending=False)

        lines.append(format_header(3, "年度行情汇总"))
        lines.append("")
        annual_table = format_table(
            ["年度", "最高", "最低", "年末收盘", "周均成交量(手)"],
            [[
                format_text(r["year"]),
                format_plain(r["high"]),
                format_plain(r["low"]),
                format_plain(r["close"]),
                format_number(r["avg_vol"], divider=1, decimals=0),
            ] for _, r in annual.iterrows()],
            alignments=["l", "r", "r", "r", "r"],
        )
        lines.append(annual_table)
        return "\n".join(lines)



    # --- Feature #23: Section 12 — Financial indicators ---

    def get_fina_indicators(self, ts_code: str) -> str:
        """Section 12: Key financial indicators from fina_indicator/hk_fina_indicator/us_fina_indicator."""

        df = self._cached_call("fina_indicator", ts_code=ts_code,
                             fields="ts_code,end_date,roe,roe_waa,"
                                    "grossprofit_margin,netprofit_margin,"
                                    "rd_exp,current_ratio,quick_ratio,"
                                    "assets_turn,debt_to_assets,"
                                    "revenue_yoy,netprofit_yoy,"
                                    "ocfps,bps,profit_dedt,"
                                    "ebitda,fcff,netdebt,interestdebt")
        lines = [format_header(2, "12. 关键财务指标"), ""]

        if df.empty:
            lines.append("数据缺失\n")
            return "\n".join(lines)

        df, years = self._prepare_display_periods(df)

        # Store for derived metrics
        self._store["fina_indicators"] = df
        self._store["fina_indicators_years"] = years

        if not years:
            lines.append("无年报数据\n")
            return "\n".join(lines)

        pct_fields = [
            ("ROE (%)", "roe"),
            ("加权ROE (%)", "roe_waa"),
            ("毛利率 (%)", "grossprofit_margin"),
            ("净利率 (%)", "netprofit_margin"),
            ("资产负债率 (%)", "debt_to_assets"),
        ]
        ratio_fields = [
            ("流动比率", "current_ratio"),
            ("速动比率", "quick_ratio"),
            ("总资产周转率", "assets_turn"),
        ]
        growth_fields = [
            ("营收同比增长率 (%)", "revenue_yoy"),
            ("净利润同比增长率 (%)", "netprofit_yoy"),
        ]
        per_share_fields = [
            ("每股经营现金流", "ocfps"),
            ("每股净资产", "bps"),
        ]

        headers = ["指标"] + years
        rows = []
        for label, col in pct_fields:
            row = [label]
            for _, r in df.iterrows():
                val = r.get(col)
                row.append(format_plain(val))
            rows.append(row)
        for label, col in ratio_fields:
            row = [label]
            for _, r in df.iterrows():
                val = r.get(col)
                row.append(format_plain(val))
            rows.append(row)
        for label, col in growth_fields:
            row = [label]
            for _, r in df.iterrows():
                val = r.get(col)
                row.append(format_plain(val))
            rows.append(row)
        for label, col in per_share_fields:
            row = [label]
            for _, r in df.iterrows():
                val = r.get(col)
                row.append(format_plain(val))
            rows.append(row)
        # Quality: 扣非净利润 (in millions)
        profit_dedt_row = ["扣非净利润 (百万元)"]
        for _, r in df.iterrows():
            val = r.get("profit_dedt")
            profit_dedt_row.append(format_number(val))
        rows.append(profit_dedt_row)

        table = format_table(headers, rows,
                             alignments=["l"] + ["r"] * len(years))
        lines.append(table)
        return "\n".join(lines)



    # --- Feature #24: Section 9 — Business segments ---

