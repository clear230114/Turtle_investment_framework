"""Static mapping tables: fuyao field names → Tushare column names.

Everything here is data, no logic. Sourced from
``Financial-API-main/docs/api/endpoints-*.md``; see ``docs/FUYAO_MIGRATION.md``
for the per-field justification and the list of Tushare columns that have no
fuyao counterpart.

Naming note: the adapters emit *raw* Tushare column names (``biz_tax_surchg``,
``fin_exp``, ``credit_impa_loss``). The project already renames those to its
internal names after the call — ``financials._INCOME_RENAME`` and
``screener_core._cached_call`` — so reproducing the raw names keeps both
existing rename paths working untouched.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Endpoint paths
# ---------------------------------------------------------------------------

PATH_TICKER_SEARCH = "/api/meta/tickers/search"
PATH_TICKER_LIST = "/api/meta/tickers/list"
PATH_PRICE_SNAPSHOT = "/api/a-share/prices/snapshot"
PATH_PRICE_HISTORICAL = "/api/a-share/prices/historical"
PATH_ADJUSTMENT_FACTORS = "/api/a-share/corporate-actions/adjustment-factors"
PATH_INCOME = "/api/a-share/financials/income-statements"
PATH_BALANCE = "/api/a-share/financials/balance-sheets"
PATH_CASHFLOW = "/api/a-share/financials/cash-flow-statements"
PATH_INDICATORS = "/api/a-share/financials/indicators"
PATH_VALUATIONS = "/api/a-share/valuations/snapshot"
PATH_CALENDAR = "/api/a-share/calendar/trading-days"
PATH_AUCTION_SNAPSHOT = "/api/a-share/auction/snapshot"
PATH_INDEX_CATALOG = "/api/a-share-index/catalog/ths-index-list"
PATH_INDEX_CONSTITUENTS = "/api/a-share-index/constituents/ths-stock-list"

#: Batch ceilings enforced server-side (docs: valuations ≤100 raw tokens).
MAX_VALUATION_BATCH = 100
MAX_AUCTION_BATCH = 100
#: ``prices/historical`` rejects windows wider than 10 years with code 1003.
MAX_HISTORY_YEARS = 10

# ---------------------------------------------------------------------------
# §4.1 Income statement: fuyao item key → Tushare column
# ---------------------------------------------------------------------------

#: 13 of the 23 income-statement line items the project asks for.
#:
#: ``interest_expenses`` is deliberately NOT mapped to ``fin_exp``. 财务费用 is
#: 利息支出 − 利息收入 + 汇兑损益 + 手续费; 利息支出 alone overstates it for any
#: company with meaningful interest income, and the cost-of-debt path divides by
#: it. It is surfaced as its own ``interest_exp`` column instead, so a wrong
#: number never masquerades as ``fin_exp``.
INCOME_MAP = {
    "basic_eps": "basic_eps",
    "operating_income": "revenue",
    "operating_costs": "oper_cost",
    "operating_expenses": "total_cogs",
    "operating_profit": "operate_profit",
    "profit_total": "total_profit",
    "net_profit": "n_income",
    "parent_holder_net_profit": "n_income_attr_p",
    "income_tax_expense": "income_tax",
    "manage_fee": "admin_exp",
    "sales_fee": "sell_exp",
    "research_and_development_expenses": "rd_exp",
    "interest_expenses": "interest_exp",
}

# ---------------------------------------------------------------------------
# §4.2 Balance sheet: fuyao item key → Tushare column
# ---------------------------------------------------------------------------

#: Only 7 of 34. ``holder_equity_total`` INCLUDES minority interest, whereas
#: Tushare's ``total_hldr_eqy_exc_min_int`` excludes it — mapped to
#: ``total_hldr_eqy_inc_min_int`` and to ``total_hldr_eqy_exc_min_int`` only as a
#: documented approximation (see ``adapters._approx_parent_equity``).
BALANCE_MAP = {
    "total_current_assets": "total_cur_assets",
    "non_current_nets_total": "total_nca",
    "assets_total": "total_assets",
    "total_debt": "total_liab",
    "holder_equity_total": "total_hldr_eqy_inc_min_int",
    "cash": "money_cap",
    "accounts_receivable": "accounts_receiv",
}

#: Requested by the project, absent from fuyao. Ranked by downstream damage in
#: ``docs/FUYAO_MIGRATION.md`` §4.2; every one of these becomes an all-NA column.
BALANCE_MISSING = (
    "st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y",
    "goodwill", "inventories", "total_cur_liab", "minority_int",
    "trad_asset", "intan_assets", "r_and_d", "fix_assets", "cip",
    "lt_eqt_invest", "oth_eq_invest", "prepayment", "div_receiv",
    "int_receiv", "oth_receiv", "notes_receiv", "acct_payable",
    "notes_payable", "adv_receipts", "contract_liab", "payroll_payable",
    "taxes_payable", "defer_tax_assets", "defer_tax_liab",
)

# ---------------------------------------------------------------------------
# §4.3 Cash flow: fuyao item key → Tushare column
# ---------------------------------------------------------------------------

#: 5 of 13. The three D&A add-backs (``depr_fa_coga_dpba``,
#: ``amort_intang_assets``, ``lt_amort_deferred_exp``) have no counterpart, so
#: EBITDA and FCFF cannot be rebuilt from the statements — see §4.3.
CASHFLOW_MAP = {
    "act_cash_flow_net": "n_cashflow_act",
    "invest_cash_flow_net": "n_cashflow_inv_act",
    "financing_cash_flow_net": "n_cash_flows_fnc_act",
    "cash_equivalents_net_addition": "n_incr_cash_cash_equ",
    "pay_fixed_assets_etc_cash": "c_pay_acq_const_fiolta",
    "pay_dividends_profits_interest_cash": "c_pay_dist_dpcp_int_exp",
}

CASHFLOW_MISSING = (
    "depr_fa_coga_dpba", "amort_intang_assets", "lt_amort_deferred_exp",
    "c_fr_sale_sg", "c_paid_goods_s", "free_cashflow",
)

# ---------------------------------------------------------------------------
# §4.4 Indicators: fuyao ``index_id`` → Tushare ``fina_indicator`` column
# ---------------------------------------------------------------------------

#: The contract doc (``endpoints-financials.md``) documents the *envelope* of the
#: indicators endpoint but publishes no ``index_id`` dictionary. This catalog was
#: extracted from ``examples/inspirations/02-financial-health/example.html``, the
#: only enumeration of the ids anywhere in the docs repo. It is therefore
#: **incomplete by construction**: unknown ids must WARN once and be ignored,
#: never raise. See ``adapters._indicator_rows``.
#:
#: Keys are grouped by the ``ability`` bucket they arrive in, because ``abilities``
#: is a fixed-order 5-element ARRAY (growth, profitability, solvency, operation,
#: cash-flow) rather than an object — it has to be iterated, not subscripted.
INDEX_ID_MAP = {
    # -- growth 成长能力 ----------------------------------------------------
    "calculate_operating_income_yoy_growth_ratio": "or_yoy",
    "calculate_operating_profit_yoy_growth_ratio": "op_yoy",
    "calculate_parent_holder_net_profit_yoy_growth_ratio": "netprofit_yoy",
    "total_assets_growth_ratio": "assets_yoy",
    # 固定资产投资扩张率. There is no Tushare ``fina_indicator`` counterpart — the
    # closest field, ``fixed_assets_turn``, is 固定资产*周转率*, a different
    # quantity — so this keeps a fuyao-only name. Recorded rather than ignored
    # because the alternative is a 「未收录 index_id」 warning on every run, which
    # trains the reader to skim past the one list that says what the API returned
    # and the adapter dropped. Nothing consumes the column yet; it is additive.
    "fixed_asset_invest_expansion_ratio": "fa_expand_ratio",
    # -- profitability 盈利能力 --------------------------------------------
    "index_weighted_avg_roe": "roe_waa",
    "index_deduct_weighted_avg_roe": "roe_dt",
    "sale_gross_margin": "grossprofit_margin",
    "sale_net_interest_ratio": "netprofit_margin",
    "total_assets_net_ratio": "roa",
    # -- solvency 偿债能力 --------------------------------------------------
    "assets_debt_ratio": "debt_to_assets",
    "current_ratio": "current_ratio",
    "quick_ratio": "quick_ratio",
    "cash_ratio": "cash_ratio",
    "earned_interest_multiple": "ebit_to_interest",
    "long_term_debt_equity_ratio": "longdebt_to_eqt",
    # -- operation 营运能力 -------------------------------------------------
    "total_assets_turnover_ratio": "assets_turn",
    "current_assets_turnover_ratio": "ca_turn",
    "inventory_turnover_ratio": "inv_turn",
    "receive_account_turnover_ratio": "ar_turn",
    # -- cash-flow 现金流量 -------------------------------------------------
    "net_profit_cash_content": "ocf_to_profit",
    "operating_cash_flow_net_divide_income": "ocf_to_or",
    "cash_meet_invest_ratio": "cash_to_invest",
    "cash_operating_index": "cash_op_index",
}

#: Ability buckets in the order fuyao returns them. Used only to validate the
#: array shape in the self-check; the adapter iterates rather than indexes.
ABILITY_ORDER = ("growth", "profitability", "solvency", "operation", "cash-flow")

#: Columns whose values are percentages on BOTH sides (fuyao and Tushare
#: ``fina_indicator`` alike, e.g. ``15.2`` meaning 15.2%), so they pass through
#: unscaled. Listed explicitly so ``fuyao_selfcheck.py`` can assert the magnitude
#: rather than leaving the unit to assumption — a silent ×100 error here would
#: shift every margin and growth rate.
PERCENT_COLUMNS = frozenset({
    "or_yoy", "op_yoy", "netprofit_yoy", "assets_yoy",
    "roe_waa", "roe_dt", "grossprofit_margin", "netprofit_margin", "roa",
    "debt_to_assets",
})

#: ``fina_indicator`` columns the project reads that fuyao cannot supply at all.
#: ``profit_dedt`` is the exception — it is reconstructed in ``derive.py``.
INDICATOR_MISSING = ("ebitda", "fcff", "netdebt", "interestdebt", "bps", "ocfps")

#: Tushare ``report_type`` → fuyao ``report`` quarter suffix. fuyao's indicators
#: endpoint takes ``report=YYYY-N`` where N is 1=Q1, 2=中报, 3=Q3, 4=年报.
QUARTER_SUFFIX = {"0331": 1, "0630": 2, "0930": 3, "1231": 4}

# ---------------------------------------------------------------------------
# §5 Unit contract
# ---------------------------------------------------------------------------

#: fuyao value ÷ factor = Tushare value. Only these four differ; every statement
#: line item is 元 on both sides and passes through untouched.
#:
#: * ``vol``      fuyao 股 → Tushare 手 (1 手 = 100 股)
#: * ``amount``   fuyao 元 → Tushare 千元
#: * ``total_mv`` derived 元 → Tushare 万元
#: * ``circ_mv``  derived 元 → Tushare 万元
#: * ``total_share`` / ``float_share`` derived 股 → Tushare 万股
UNIT_FACTORS = {
    "vol": 100.0,
    "amount": 1000.0,
    "total_mv": 10000.0,
    "circ_mv": 10000.0,
    "total_share": 10000.0,
    "float_share": 10000.0,
}

# ---------------------------------------------------------------------------
# Expected output columns per Tushare ``api_name``
# ---------------------------------------------------------------------------
#
# Every adapter runs its frame through ``convert.ensure_columns`` with the list
# below, and the six unsupported apis return ``convert.empty_frame`` of the same
# list. That is what keeps ``df["goodwill"]`` from raising ``KeyError`` in the
# ~40 places that index columns directly: the column is always present, just NA.

_INCOME_COLUMNS = (
    "ts_code", "end_date", "ann_date", "f_ann_date", "report_type", "comp_type",
    "basic_eps", "diluted_eps", "revenue", "oper_cost", "total_cogs",
    "biz_tax_surchg", "sell_exp", "admin_exp", "rd_exp", "fin_exp",
    "interest_exp", "assets_impair_loss", "credit_impa_loss",
    "fv_value_chg_gain", "invest_income", "asset_disp_income", "oth_income",
    "operate_profit", "non_oper_income", "non_oper_exp", "total_profit",
    "income_tax", "n_income", "n_income_attr_p", "minority_gain",
)

_BALANCE_COLUMNS = (
    ("ts_code", "end_date", "ann_date", "report_type", "comp_type",
     "total_cur_assets", "total_nca", "total_assets", "total_liab",
     "total_hldr_eqy_inc_min_int", "total_hldr_eqy_exc_min_int",
     "money_cap", "accounts_receiv")
    + BALANCE_MISSING
)

_CASHFLOW_COLUMNS = (
    ("ts_code", "end_date", "ann_date", "report_type", "comp_type",
     "n_cashflow_act", "n_cashflow_inv_act", "n_cash_flows_fnc_act",
     "n_incr_cash_cash_equ", "c_pay_acq_const_fiolta",
     "c_pay_dist_dpcp_int_exp")
    + CASHFLOW_MISSING
)

_INDICATOR_COLUMNS = (
    ("ts_code", "end_date", "profit_dedt")
    + tuple(dict.fromkeys(INDEX_ID_MAP.values()))
    + INDICATOR_MISSING
)

EXPECTED_COLUMNS = {
    # -- supported ---------------------------------------------------------
    "stock_basic": ("ts_code", "symbol", "name", "area", "industry", "market",
                    "exchange", "curr_type", "list_status", "list_date",
                    "fullname", "enname", "cnspell", "is_hs"),
    "daily_basic": ("ts_code", "trade_date", "close", "pe", "pe_ttm", "pb",
                    "ps", "ps_ttm", "dv_ratio", "dv_ttm", "total_share",
                    "float_share", "free_share", "total_mv", "circ_mv",
                    "turnover_rate", "turnover_rate_f", "volume_ratio", "bps"),
    "daily": ("ts_code", "trade_date", "open", "high", "low", "close",
              "pre_close", "change", "pct_chg", "vol", "amount"),
    "weekly": ("ts_code", "trade_date", "open", "high", "low", "close",
               "pre_close", "change", "pct_chg", "vol", "amount"),
    "income": _INCOME_COLUMNS,
    "balancesheet": _BALANCE_COLUMNS,
    "cashflow": _CASHFLOW_COLUMNS,
    "fina_indicator": _INDICATOR_COLUMNS,
    "dividend": ("ts_code", "end_date", "ann_date", "div_proc", "stk_div",
                 "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
                 "record_date", "ex_date", "pay_date", "base_share",
                 "_derived_end_date"),
    "trade_cal": ("exchange", "cal_date", "is_open", "pretrade_date"),
    # -- unsupported: empty frame, correct columns -------------------------
    "fina_mainbz": ("ts_code", "end_date", "bz_item", "bz_sales", "bz_profit",
                    "bz_cost", "curr_type", "update_flag"),
    "top10_holders": ("ts_code", "ann_date", "end_date", "holder_name",
                      "hold_amount", "hold_ratio"),
    "fina_audit": ("ts_code", "ann_date", "end_date", "audit_result",
                   "audit_fees", "audit_agency", "audit_sign"),
    "pledge_stat": ("ts_code", "end_date", "pledge_count", "unrest_pledge",
                    "rest_pledge", "total_share", "pledge_ratio"),
    "repurchase": ("ts_code", "ann_date", "end_date", "proc", "exp_date",
                   "vol", "amount", "high_limit", "low_limit"),
    "yc_cb": ("ts_code", "trade_date", "curve_type", "curve_term", "yield"),
}

#: ``income``/``balancesheet``/``cashflow`` also answer to the VIP api names the
#: old client auto-upgraded to (``_VIP_MAP``). Routing them to the same adapter
#: means no call site has to learn that VIP no longer exists.
VIP_ALIASES = {
    "income_vip": "income",
    "balancesheet_vip": "balancesheet",
    "cashflow_vip": "cashflow",
    "fina_indicator_vip": "fina_indicator",
    "daily_basic_vip": "daily_basic",
    "dividend_vip": "dividend",
}
