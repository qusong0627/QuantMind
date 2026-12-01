"""财报多源接入层：东财（主源）/ baostock（PIT 校验）/ QMT（存量对账）。

统一输出：``{"balance"|"income"|"cashflow": DataFrame(index=report_date,
columns=QDB字段 + notice_date)}``，金额单位=元，报告期=YYYYMMDD，公告日=YYYYMMDD。

字段映射只覆盖 QuantDB 现有列；未映射的列留空（由 coverage 报告显式列出）。
"""

from __future__ import annotations

import pandas as pd

# ---- QuantDB 列 ← 东财列 -------------------------------------------------
BALANCE_MAP = {
    "cash_equivalents": "MONETARYFUNDS",
    "account_receivable": "ACCOUNTS_RECE",
    "bill_receivable": "BILLS_RECE",
    "advance_payment": "PREPAYMENT",
    "int_rcv": "INTEREST_RECE",
    "other_receivable": "OTHER_RECE",
    "inventories": "INVENTORY",
    "other_current_assets": "CURRENT_ASSET_OTHER",
    "total_current_assets": "TOTAL_CURRENT_ASSETS",
    "fix_assets": "FIXED_ASSET",
    "constru_in_process": "CIP",
    "intang_assets": "INTANGIBLE_ASSET",
    "goodwill": "GOODWILL",
    "long_deferred_expense": "LONG_PREPAY_EXPENSE",
    "deferred_tax_assets": "DEFER_TAX_ASSET",
    "total_non_current_assets": "TOTAL_NONCURRENT_ASSETS",
    "tot_assets": "TOTAL_ASSETS",
    "shortterm_loan": "SHORT_LOAN",
    "notes_payable": "NOTE_PAYABLE",
    "accounts_payable": "ACCOUNTS_PAYABLE",
    "advance_peceipts": "ADVANCE_RECEIVABLES",
    "taxes_surcharges_payable": "TAX_PAYABLE",
    "other_payable": "OTHER_PAYABLE",
    "non_current_liability_in_one_year": "NONCURRENT_LIAB_1YEAR",
    "total_current_liability": "TOTAL_CURRENT_LIAB",
    "long_term_loans": "LONG_LOAN",
    "bonds_payable": "BOND_PAYABLE",
    "deferred_tax_liab": "DEFER_TAX_LIAB",
    "non_current_liabilities": "TOTAL_NONCURRENT_LIAB",
    "tot_liab": "TOTAL_LIABILITIES",
    "cap_stk": "SHARE_CAPITAL",
    "cap_rsrv": "CAPITAL_RESERVE",
    "surplus_rsrv": "SURPLUS_RESERVE",
    "undistributed_profit": "UNASSIGN_RPOFIT",
    "tot_shrhldr_eqy_excl_min_int": "TOTAL_PARENT_EQUITY",
    "minority_int": "MINORITY_EQUITY",
    "total_equity": "TOTAL_EQUITY",
    "tot_liab_shrhldr_eqy": "TOTAL_LIAB_EQUITY",
    "trading_financial_assets": "FVTPL_FINASSET",
    "available_for_sale_financial_assets": "AVAILABLE_SALE_FINASSET",
    "held_to_maturity_investments": "HOLD_MATURITY_INVEST",
    "long_term_equity_investments": "LONG_EQUITY_INVEST",
    "investment_property": "INVEST_REALESTATE",
    "trading_financial_liabilities": "FVTPL_FINLIAB",
    "employee_payable": "STAFF_SALARY_PAYABLE",
    "interest_payable": "INTEREST_PAYABLE",
    "dividend_payable": "DIVIDEND_PAYABLE",
    "treasury_stock": "TREASURY_SHARES",
    "deferred_income": "DEFER_INCOME",
}

INCOME_MAP = {
    "revenue": "TOTAL_OPERATE_INCOME",
    "research_expenses": "RESEARCH_EXPENSE",
    "oper_profit": "OPERATE_PROFIT",
    "net_profit_excl_min_int_inc": "PARENT_NETPROFIT",
    "deducted_net_profit": "DEDUCT_PARENT_NETPROFIT",
    "other_income": "OTHER_INCOME",
    "asset_disposal_income": "ASSET_DISPOSAL_INCOME",
    "continuing_operations_net_profit": "CONTINUED_NETPROFIT",
    "discontinued_operations_net_profit": "DISCONTINUED_NETPROFIT",
    "interest_expense": "INTEREST_EXPENSE",
    "interest_income": "INTEREST_INCOME",
}

CASHFLOW_MAP = {
    "goods_sale_and_service_render_cash": "SALES_SERVICES",
    "other_cash_recp_ral_oper_act": "RECEIVE_OTHER_OPERATE",
    "stot_cash_inflows_oper_act": "TOTAL_OPERATE_INFLOW",
    "goods_and_services_cash_paid": "BUY_SERVICES",
    "cash_pay_beh_empl": "PAY_STAFF_CASH",
    "pay_all_typ_tax": "PAY_ALL_TAX",
    "other_cash_pay_ral_oper_act": "PAY_OTHER_OPERATE",
    "stot_cash_outflows_oper_act": "TOTAL_OPERATE_OUTFLOW",
    "net_cash_flows_oper_act": "NETCASH_OPERATE",
    "cash_recp_disp_withdrwl_invest": "WITHDRAW_INVEST",
    "cash_recp_return_invest": "RECEIVE_INVEST_INCOME",
    "stot_cash_inflows_inv_act": "TOTAL_INVEST_INFLOW",
    "cash_pay_acq_const_fiolta": "CONSTRUCT_LONG_ASSET",
    "cash_paid_for_investments": "INVEST_PAY_CASH",
    "stot_cash_outflows_inv_act": "TOTAL_INVEST_OUTFLOW",
    "net_cash_flows_inv_act": "NETCASH_INVEST",
    "cash_recp_cap_contrib": "ACCEPT_INVEST_CASH",
    "cash_recp_borrow": "RECEIVE_LOAN_CASH",
    "stot_cash_inflows_fnc_act": "TOTAL_FINANCE_INFLOW",
    "cash_prepay_amt_borr": "PAY_DEBT_CASH",
    "cash_pay_dist_dpcp_int_exp": "ASSIGN_DIVIDEND_PORFIT",
    "stot_cash_outflows_fnc_act": "TOTAL_FINANCE_OUTFLOW",
    "net_cash_flows_fnc_act": "NETCASH_FINANCE",
    "eff_fx_flu_cash": "EFFECT_EXCHANGE",
    "net_incr_cash_cash_equ": "CASH_EQUIVALENT_INC",
    "cash_cash_equ_beg_period": "BEGIN_CASH_EQUIVALENT",
    "cash_cash_equ_end_period": "END_CASH_EQUIVALENT",
    "tax_refund_received": "RECEIVE_TAX_REFUND",
    "net_profit_adj": "NETPROFIT_ADJUST",
    "asset_impairment_provision": "ASSET_IMPAIRMENT",
    "fixed_asset_depreciation": "FA_DEPRECIATION",
    "intangible_asset_amortization": "IA_AMORTIZE",
    "fair_value_change_loss": "FAIRVALUE_CHANGE",
    "investment_loss": "INVEST_LOSS",
    "deferred_tax_asset_decrease": "DEFER_TAX_ASSET_DEC",
    "deferred_tax_liability_increase": "DEFER_TAX_LIAB_INC",
    "inventory_decrease": "INVENTORY_DEC",
    "operating_receivables_decrease": "OPERATE_RECEIVE_DEC",
    "operating_payables_increase": "OPERATE_PAYABLE_INC",
}

SHEET_MAP = {"balance": BALANCE_MAP, "income": INCOME_MAP, "cashflow": CASHFLOW_MAP}
EM_FETCHERS = {
    "balance": "stock_balance_sheet_by_report_em",
    "income": "stock_profit_sheet_by_report_em",
    "cashflow": "stock_cash_flow_sheet_by_report_em",
}
EM_SYMBOL = {"SH": "SH", "SZ": "SZ", "BJ": "BJ"}


def em_symbol(symbol: str) -> str:
    """``600519.SH`` → ``SH600519``。"""
    code, _, market = str(symbol).partition(".")
    return f"{EM_SYMBOL.get(market.upper(), market.upper())}{code}"


def _normalize_dates(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, errors="coerce").dt.strftime("%Y%m%d")


EM_BASE = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/"
EM_KIND = {"balance": "zcfzb", "income": "lrb", "cashflow": "xjllb"}


def _map_em_frame(raw: pd.DataFrame, table: str) -> pd.DataFrame:
    mapping = SHEET_MAP[table]
    out = pd.DataFrame(
        {
            "report_date": _normalize_dates(raw["REPORT_DATE"]),
            "notice_date": _normalize_dates(raw["NOTICE_DATE"]),
        }
    )
    for qdb_col, em_col in mapping.items():
        out[qdb_col] = pd.to_numeric(raw[em_col], errors="coerce") if em_col in raw.columns else float("nan")
    # 银行/保险/券商：营业总收入常为空，退回「营业收入」
    if table == "income" and "OPERATE_INCOME" in raw.columns:
        out["revenue"] = out["revenue"].fillna(pd.to_numeric(raw["OPERATE_INCOME"], errors="coerce"))
    out = out.dropna(subset=["report_date"]).sort_values(["report_date", "notice_date"])
    return out.drop_duplicates(subset=["report_date"], keep="first").reset_index(drop=True)


def fetch_em_fast(symbol: str, table: str, start: str = "", end: str = "", timeout: float = 30.0) -> pd.DataFrame:
    """东财三表（快路径）：日期列表 + 每 5 个报告期一批（接口硬上限 5/请求）。"""
    import importlib

    import akshare as ak
    import requests

    module = importlib.import_module(ak.stock_balance_sheet_by_report_em.__module__)
    em_code = em_symbol(symbol)
    company_type = module._stock_balance_sheet_by_report_ctype_em(em_code)
    kind = EM_KIND[table]
    dates_resp = requests.get(
        EM_BASE + f"{kind}DateAjaxNew",
        params={"companyType": company_type, "reportDateType": "0", "code": em_code},
        timeout=timeout,
    ).json()
    rows = dates_resp.get("data") or []
    raw_dates = [str(row.get("REPORT_DATE") if isinstance(row, dict) else row)[:10] for row in rows]
    raw_dates = [d for d in raw_dates if d and d != "None"]
    # 过滤用紧凑格式，发送用 EM 需要的 YYYY-MM-DD
    pairs = [(d, d[:4] + d[5:7] + d[8:10]) for d in raw_dates]
    if start:
        pairs = [p for p in pairs if p[1] >= start]
    if end:
        pairs = [p for p in pairs if p[1] <= end]
    if not pairs:
        return pd.DataFrame()
    send_dates = [p[0] for p in pairs]

    frames = []
    for i in range(0, len(send_dates), 5):
        chunk = send_dates[i : i + 5]
        payload = requests.get(
            EM_BASE + f"{kind}AjaxNew",
            params={
                "companyType": company_type,
                "reportDateType": "0",
                "reportType": "1",
                "code": em_code,
                "dates": ",".join(chunk),
            },
            timeout=timeout,
        ).json()
        raw = pd.DataFrame(payload.get("data") or [])
        if len(raw):
            frames.append(_map_em_frame(raw, table))
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True).drop_duplicates(subset=["report_date"], keep="first")


def fetch_em(symbol: str, table: str) -> pd.DataFrame:
    """东财三表 → QDB 列（report_date / notice_date 为 YYYYMMDD）。"""
    import akshare as ak

    fetcher = getattr(ak, EM_FETCHERS[table])
    raw = fetcher(symbol=em_symbol(symbol))
    return _map_em_frame(raw, table)


def fetch_baostock_pit(symbol: str, year: str, quarter: int) -> str | None:
    """baostock 公告日（PIT 交叉校验）。"""
    import baostock as bs

    code = ("sh." if symbol.endswith(".SH") else "sz.") + symbol.split(".")[0]
    rs = bs.query_profit_data(code=code, year=year, quarter=quarter)
    while rs.error_code == "0" and rs.next():
        row = rs.get_row_data()
        if row[1]:
            return row[1].replace("-", "")
    return None


def coverage_report(table: str, frame: pd.DataFrame, start: str = "20100101", end: str = "20151231") -> dict:
    """某表在区间内的字段覆盖率（非空比例）。"""
    sub = frame[(frame.report_date >= start) & (frame.report_date <= end)]
    cols = [c for c in frame.columns if c not in ("report_date", "notice_date")]
    if not len(sub):
        return {"rows": 0, "fields": {}}
    return {
        "rows": int(len(sub)),
        "fields": {c: round(float(sub[c].notna().mean()), 3) for c in cols},
    }
