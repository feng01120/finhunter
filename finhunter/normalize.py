"""归一化层：把东财字段映射为稳定的标准科目，构建按年度索引的面板。

为什么要这一层：
- 东财字段名会随报表版本变化，把名称收敛到一个内部字典，规则与模型只依赖内部名；
- 原始值是字符串/None/占位符混杂，统一转 float；
- 只保留年报，且按会计年度升序，便于做同比。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------- 字段映射
BALANCE_MAP = {
    "total_assets": "TOTAL_ASSETS",
    "total_liab": "TOTAL_LIABILITIES",
    "total_equity": "TOTAL_EQUITY",
    "parent_equity": "TOTAL_PARENT_EQUITY",
    "minority_equity": "MINORITY_EQUITY",
    "cash": "MONETARYFUNDS",
    "ar": "ACCOUNTS_RECE",
    "note_ar": "NOTE_ACCOUNTS_RECE",
    "inventory": "INVENTORY",
    "current_assets": "TOTAL_CURRENT_ASSETS",
    "current_liab": "TOTAL_CURRENT_LIAB",
    "noncurrent_assets": "TOTAL_NONCURRENT_ASSETS",
    "noncurrent_liab": "TOTAL_NONCURRENT_LIAB",
    "fixed_asset": "FIXED_ASSET",
    "cip": "CIP",
    "goodwill": "GOODWILL",
    "intangible": "INTANGIBLE_ASSET",
    "short_loan": "SHORT_LOAN",
    "long_loan": "LONG_LOAN",
    "bond_payable": "BOND_PAYABLE",
    "noncurrent_liab_1y": "NONCURRENT_LIAB_1YEAR",
    "short_fin_payable": "SHORT_FIN_PAYABLE",
    "other_rece": "OTHER_RECE",
    "other_payable": "OTHER_PAYABLE",
    "prepayment": "PREPAYMENT",
    "accounts_payable": "ACCOUNTS_PAYABLE",
    "surplus_reserve": "SURPLUS_RESERVE",
    "unassign_profit": "UNASSIGN_RPOFIT",
    "share_capital": "SHARE_CAPITAL",
    "capital_reserve": "CAPITAL_RESERVE",
    "contract_liab": "CONTRACT_LIAB",
    "advance_receivables": "ADVANCE_RECEIVABLES",
    "long_equity_invest": "LONG_EQUITY_INVEST",
    "invest_realestate": "INVEST_REALESTATE",
    "trading_finasset": "FVTPL_FINASSET",
    "lease_liab": "LEASE_LIAB",
    "defer_tax_asset": "DEFER_TAX_ASSET",
    "useright_asset": "USERIGHT_ASSET",
    "develop_expense": "DEVELOP_EXPENSE",
}

INCOME_MAP = {
    "revenue": "TOTAL_OPERATE_INCOME",
    "oper_revenue": "OPERATE_INCOME",
    "cost": "OPERATE_COST",
    "total_cost": "TOTAL_OPERATE_COST",
    "sale_exp": "SALE_EXPENSE",
    "manage_exp": "MANAGE_EXPENSE",
    "finance_exp": "FINANCE_EXPENSE",
    "rd_exp": "RESEARCH_EXPENSE",
    "operate_tax_add": "OPERATE_TAX_ADD",
    "operate_profit": "OPERATE_PROFIT",
    "total_profit": "TOTAL_PROFIT",
    "income_tax": "INCOME_TAX",
    "net_profit": "NETPROFIT",
    "parent_net_profit": "PARENT_NETPROFIT",
    "deduct_parent_np": "DEDUCT_PARENT_NETPROFIT",
    "asset_impair": "ASSET_IMPAIRMENT_LOSS",
    "credit_impair": "CREDIT_IMPAIRMENT_LOSS",
    "minority_interest": "MINORITY_INTEREST",
    "invest_income": "INVEST_INCOME",
    "fairvalue_change": "FAIRVALUE_CHANGE_INCOME",
    "other_income": "OTHER_INCOME",
    "interest_income": "FE_INTEREST_INCOME",
    "interest_expense": "FE_INTEREST_EXPENSE",
    "basic_eps": "BASIC_EPS",
}

CASHFLOW_MAP = {
    "cfo": "NETCASH_OPERATE",
    "cfi": "NETCASH_INVEST",
    "cff": "NETCASH_FINANCE",
    "sales_cash": "SALES_SERVICES",
    "buy_cash": "BUY_SERVICES",
    "pay_staff": "PAY_STAFF_CASH",
    "pay_tax": "PAY_ALL_TAX",
    "depreciation": "FA_IR_DEPR",
    "ia_amortize": "IA_AMORTIZE",
    "lpe_amortize": "LPE_AMORTIZE",
    "cce_add": "CCE_ADD",
    "asset_impair_cf": "ASSET_IMPAIRMENT",
    "inventory_reduce": "INVENTORY_REDUCE",
    "operate_rece_reduce": "OPERATE_RECE_REDUCE",
    "operate_payable_add": "OPERATE_PAYABLE_ADD",
    "invest_pay_cash": "INVEST_PAY_CASH",
    "construct_long_asset": "CONSTRUCT_LONG_ASSET",
    "receive_invest_income": "RECEIVE_INVEST_INCOME",
    "assign_dividend": "ASSIGN_DIVIDEND_PORFIT",
    "end_cce": "END_CCE",
    "end_cash": "END_CASH",
    "net_profit_cf": "NETPROFIT",
    "asset_impair_cf2": "ASSET_IMPAIRMENT",
}

MAIN_MAP = {
    "roe": "ROEJQ",
    "gross_margin": "XSMLL",
    "net_margin": "XSJLL",
    "debt_ratio": "ZCFZL",
    "current_ratio": "LD",
    "quick_ratio": "SD",
    "staff_num": "STAFF_NUM",
    "inventory_turnover_days": "CHZZTS",
    "ar_turnover_days": "YSZKZZTS",
    "asset_turnover": "TOAZZL",
    "rd_expend": "RDEXPEND",
    "rd_ratio": "PRATIO",
}

NULL_TOKENS = {"", None, "-", "--", "None", "null", "nan"}


def to_num(v: Any) -> float | None:
    if v in NULL_TOKENS:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


@dataclass
class YearPanel:
    """单一年度的标准化财务快照。"""

    year: int
    code: str
    name: str = ""
    data: dict[str, float | None] = field(default_factory=dict)
    opinion: str = ""
    company_type: str = ""
    is_financial: bool = False

    def __getitem__(self, key: str) -> float | None:
        return self.data.get(key)

    def get(self, key: str, default=None):
        v = self.data.get(key)
        return default if v is None else v


def _map_row(row: dict, mapping: dict[str, str]) -> dict[str, float | None]:
    return {std: to_num(row.get(src)) for std, src in mapping.items()}


def build_panels(code: str, tables: dict[str, list[dict]]) -> list[YearPanel]:
    """四张表的年报行 → 按年度对齐的 YearPanel 列表（升序）。"""
    by_year: dict[int, dict[str, dict]] = {}
    for report, rows in tables.items():
        for r in rows:
            d = (r.get("REPORT_DATE") or "")[:10]
            if not d.endswith("12-31"):
                continue
            y = int(d[:4])
            by_year.setdefault(y, {})[report] = r

    panels: list[YearPanel] = []
    for y in sorted(by_year):
        rowset = by_year[y]
        data: dict[str, float | None] = {}
        for report, mapping in (
            ("balance", BALANCE_MAP),
            ("income", INCOME_MAP),
            ("cashflow", CASHFLOW_MAP),
            ("main", MAIN_MAP),
        ):
            if report in rowset:
                data.update(_map_row(rowset[report], mapping))

        bal = rowset.get("balance", {})
        inc = rowset.get("income", {})
        main_row = rowset.get("main", {})

        # 金融机构（银行/保险/券商）报表科目与工商企业差异极大，单独标记不做同一套规则
        is_fin = (
            data.get("revenue") is None
            and (to_num(inc.get("INTEREST_INCOME")) or 0) > 0
        )
        opinion = (
            bal.get("OPINION_TYPE") or inc.get("OPINION_TYPE")
            or rowset.get("cashflow", {}).get("OPINION_TYPE") or ""
        )
        panels.append(
            YearPanel(
                year=y,
                code=code,
                name=bal.get("SECURITY_NAME_ABBR") or main_row.get("SECURITY_NAME_ABBR") or "",
                data=data,
                opinion=str(opinion),
                company_type=str(bal.get("ORG_TYPE") or ""),
                is_financial=is_fin,
            )
        )
    return panels
