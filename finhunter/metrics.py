"""指标层：所有比率计算的唯一入口。

原则：
- 所有除法走 safe_div，分母为 0 / None 时返回 None，绝不伪造 0；
- 所有函数只接受 YearPanel，便于单元测试用固定快照构造。
"""

from __future__ import annotations

import math

from .normalize import YearPanel


def safe_div(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    if b == 0 or not math.isfinite(b):
        return None
    v = a / b
    if not math.isfinite(v):
        return None
    return v


def growth(cur: float | None, prev: float | None) -> float | None:
    """同比增长率。基期为负或为 0 时无经济意义，返回 None。"""
    if cur is None or prev is None or prev <= 0:
        return None
    return cur / prev - 1.0


def avg(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return (a + b) / 2.0


# ---------------------------------------------------------------- 盈利能力
def gross_margin(p: YearPanel) -> float | None:
    rev, cost = p["revenue"], p["cost"]
    if rev is None or rev <= 0:
        return None
    if cost is None:
        return p["gross_margin"] / 100.0 if p["gross_margin"] is not None else None
    return (rev - cost) / rev


def net_margin(p: YearPanel) -> float | None:
    return safe_div(p["net_profit"], p["revenue"])


def roe(p: YearPanel) -> float | None:
    return safe_div(p["parent_net_profit"], p["parent_equity"])


def roa(p: YearPanel) -> float | None:
    return safe_div(p["net_profit"], p["total_assets"])


# ---------------------------------------------------------------- 现金流质量
def accrual_ratio(p: YearPanel) -> float | None:
    """Sloan 应计： (净利润 - 经营现金流) / 总资产。"""
    ni, cfo, ta = p["net_profit"], p["cfo"], p["total_assets"]
    if ni is None or cfo is None:
        return None
    return safe_div(ni - cfo, ta)


def ocf_to_ni(p: YearPanel) -> float | None:
    ni, cfo = p["net_profit"], p["cfo"]
    if ni is None or cfo is None or ni <= 0:
        return None
    return cfo / ni


def cash_collection_ratio(p: YearPanel) -> float | None:
    """销售收现比 = 销售商品收到现金 / 营业收入。持续显著低于 1 意味着收入含水分。"""
    return safe_div(p["sales_cash"], p["revenue"])


# ---------------------------------------------------------------- 营运效率
def ar_days(p: YearPanel, prev: YearPanel | None = None) -> float | None:
    ar = p["ar"]
    rev = p["revenue"]
    if prev is not None:
        ar = avg(p["ar"], prev["ar"])
    if ar is None or rev is None or rev <= 0:
        return None
    return ar / rev * 365.0


def inventory_days(p: YearPanel, prev: YearPanel | None = None) -> float | None:
    inv = p["inventory"]
    cost = p["cost"] or p["revenue"]
    if prev is not None:
        inv = avg(p["inventory"], prev["inventory"])
    if inv is None or cost is None or cost <= 0:
        return None
    return inv / cost * 365.0


def asset_turnover(p: YearPanel, prev: YearPanel | None = None) -> float | None:
    ta = p["total_assets"] if prev is None else avg(p["total_assets"], prev["total_assets"])
    return safe_div(p["revenue"], ta)


def depreciation_rate(p: YearPanel) -> float | None:
    """折旧率 = 当期折旧 / (当期折旧 + 期末固定资产原值近似)。Beneish DEPI 用。"""
    dep, fa = p["depreciation"], p["fixed_asset"]
    if dep is None or fa is None:
        return None
    if dep + fa <= 0:
        return None
    return dep / (dep + fa)


def asset_quality_index(p: YearPanel) -> float | None:
    """1 - (流动资产 + 固定资产) / 总资产。数值越高，资产越"软"（越可能是虚构/难验证资产）。"""
    ca, fa, ta = p["current_assets"], p["fixed_asset"], p["total_assets"]
    if ca is None or fa is None or ta is None or ta <= 0:
        return None
    return 1.0 - (ca + fa) / ta


# ---------------------------------------------------------------- 偿债与杠杆
def debt_ratio(p: YearPanel) -> float | None:
    return safe_div(p["total_liab"], p["total_assets"])


def current_ratio(p: YearPanel) -> float | None:
    return safe_div(p["current_assets"], p["current_liab"])


def interest_bearing_debt(p: YearPanel) -> float | None:
    items = ["short_loan", "long_loan", "bond_payable", "noncurrent_liab_1y", "short_fin_payable", "lease_liab"]
    vals = [p[k] for k in items if p[k] is not None]
    if not vals:
        return None
    return sum(vals)


def net_debt(p: YearPanel) -> float | None:
    d, cash = interest_bearing_debt(p), p["cash"]
    if d is None:
        return None
    return d - (cash or 0.0)


def implied_interest_rate(p: YearPanel, prev: YearPanel | None = None) -> float | None:
    """隐含融资成本 = 财务费用 / 平均有息负债。异常低（<1.5%）说明负债可能不存在或利息被资本化。"""
    d = interest_bearing_debt(p)
    if prev is not None:
        d = avg(d, interest_bearing_debt(prev))
    return safe_div(p["finance_exp"], d)


def cash_to_debt(p: YearPanel) -> float | None:
    d = interest_bearing_debt(p)
    if d is None or d <= 0:
        return None
    return safe_div(p["cash"], d)


# ---------------------------------------------------------------- 结构与税
def goodwill_to_equity(p: YearPanel) -> float | None:
    return safe_div(p["goodwill"], p["parent_equity"])


def other_rece_ratio(p: YearPanel) -> float | None:
    return safe_div(p["other_rece"], p["total_assets"])


def cip_to_fixed(p: YearPanel) -> float | None:
    fa = p["fixed_asset"]
    if fa is None or fa <= 0:
        return None
    return safe_div(p["cip"], fa)


def effective_tax_rate(p: YearPanel) -> float | None:
    tp = p["total_profit"]
    if tp is None or tp <= 0:
        return None
    return safe_div(p["income_tax"], tp)


def sgai_ratio(p: YearPanel) -> float | None:
    s, m = p["sale_exp"], p["manage_exp"]
    if s is None and m is None:
        return None
    return safe_div((s or 0.0) + (m or 0.0), p["revenue"])


def minority_profit_share(p: YearPanel) -> float | None:
    return safe_div(p["minority_interest"], p["net_profit"])


def minority_equity_share(p: YearPanel) -> float | None:
    return safe_div(p["minority_equity"], p["total_equity"])


def non_recurring_share(p: YearPanel) -> float | None:
    """非经常性损益占归母净利润比重 = 1 - 扣非净利/归母净利。"""
    pnp, dnp = p["parent_net_profit"], p["deduct_parent_np"]
    if pnp is None or dnp is None or pnp == 0:
        return None
    return 1.0 - dnp / pnp
