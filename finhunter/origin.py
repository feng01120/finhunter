# -*- coding: utf-8 -*-
"""原报口径：用新浪财经的当期原始年报（未追溯重述）重算分数。

为什么要有这一层：东财 F10 给的是"现在这一版"报表，造假公司被处罚后往往
把历史数据改过（康得新 2017 资产从 343 亿改成 198 亿）。回测因此只能证明
"识别力"。新浪接口保留的是当年披露的原报，用它重算，才能回答"当年能不能
看出来"。
"""

from __future__ import annotations

import os
import re

from . import crosscheck
from .normalize import YearPanel

# 新浪行名 → 内部标准科目。行名先做去序号/去前缀的归一化，再查这张表。
BALANCE_FIELDS = {
    "货币资金": "cash",
    "交易性金融资产": "trading_finasset",
    "应收票据及应收账款": "note_ar",
    "应收账款": "ar",
    "预付款项": "prepayment",
    "其他应收款(合计)": "other_rece",
    "存货": "inventory",
    "流动资产合计": "current_assets",
    "长期股权投资": "long_equity_invest",
    "投资性房地产": "invest_realestate",
    "在建工程(合计)": "cip",
    "固定资产净额": "fixed_asset",
    "固定资产及清理(合计)": "fixed_asset",
    "使用权资产": "useright_asset",
    "无形资产": "intangible",
    "开发支出": "develop_expense",
    "商誉": "goodwill",
    "递延所得税资产": "defer_tax_asset",
    "非流动资产合计": "noncurrent_assets",
    "资产总计": "total_assets",
    "短期借款": "short_loan",
    "应付账款": "accounts_payable",
    "预收款项": "advance_receivables",
    "合同负债": "contract_liab",
    "其他应付款(合计)": "other_payable",
    "一年内到期的非流动负债": "noncurrent_liab_1y",
    "流动负债合计": "current_liab",
    "长期借款": "long_loan",
    "应付债券": "bond_payable",
    "租赁负债": "lease_liab",
    "非流动负债合计": "noncurrent_liab",
    "负债合计": "total_liab",
    "实收资本(或股本)": "share_capital",
    "资本公积": "capital_reserve",
    "盈余公积": "surplus_reserve",
    "未分配利润": "unassign_profit",
    "归属于母公司股东权益合计": "parent_equity",
    "少数股东权益": "minority_equity",
    "所有者权益(或股东权益)合计": "total_equity",
}

INCOME_FIELDS = {
    "营业总收入": "revenue",
    "营业收入": "oper_revenue",
    "营业总成本": "total_cost",
    "营业成本": "cost",
    "营业税金及附加": "operate_tax_add",
    "销售费用": "sale_exp",
    "管理费用": "manage_exp",
    "财务费用": "finance_exp",
    "研发费用": "rd_exp",
    "资产减值损失": "asset_impair",
    "信用减值损失": "credit_impair",
    "投资收益": "invest_income",
    "营业利润": "operate_profit",
    "利润总额": "total_profit",
    "所得税费用": "income_tax",
    "净利润": "net_profit",
    "归属于母公司所有者的净利润": "parent_net_profit",
    "少数股东损益": "minority_interest",
}

CASHFLOW_FIELDS = {
    "销售商品、提供劳务收到的现金": "sales_cash",
    "购买商品、接受劳务支付的现金": "buy_cash",
    "支付给职工以及为职工支付的现金": "pay_staff",
    "支付的各项税费": "pay_tax",
    "经营活动产生的现金流量净额": "cfo",
    "投资活动产生的现金流量净额": "cfi",
    "筹资活动产生的现金流量净额": "cff",
    "购建固定资产、无形资产和其他长期资产所支付的现金": "construct_long_asset",
    "取得投资收益所收到的现金": "receive_invest_income",
    "分配股利、利润或偿付利息所支付的现金": "assign_dividend",
    "固定资产折旧、油气资产折耗、生产性物资折旧": "depreciation",
    "无形资产摊销": "ia_amortize",
    "长期待摊费用摊销": "lpe_amortize",
    "现金及现金等价物净增加额": "cce_add",
    "净利润": "net_profit_cf",
}

_PREFIX = re.compile(r"^(?:[一二三四五六七八九十]+、|[加减][:：]|其中[:：])\s*")


def norm_label(label: str) -> str:
    s = label.strip().replace("\u3000", "")
    for _ in range(3):
        new = _PREFIX.sub("", s)
        if new == s:
            break
        s = new
    return s.strip()


def _num(text: str) -> float | None:
    t = (text or "").strip().replace(",", "").replace("--", "")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def parse_table(text: str, fields: dict[str, str]) -> dict[int, dict[str, float]]:
    """CSV 文本 → {年度: {标准科目: 值}}，只取 12-31 年报列。"""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {}
    header = lines[0].split("\t")
    dates = [h.strip() for h in header[1:]]
    year_col: dict[int, int] = {}
    for idx, d in enumerate(dates):
        if len(d) >= 8 and d.endswith("1231"):
            year_col[int(d[:4])] = idx + 1  # +1：第 0 列是行名

    # 新浪偶尔按"万元"披露，单位行逐列给出，统一折算成元
    scale: dict[int, float] = {}
    if len(lines) > 1 and norm_label(lines[1].split("\t")[0]) == "单位":
        unit_cells = lines[1].split("\t")
        for year, col in year_col.items():
            u = unit_cells[col].strip() if col < len(unit_cells) else ""
            scale[year] = 1e4 if "万" in u else 1.0

    out: dict[int, dict[str, float]] = {}
    seen: set[tuple[int, str]] = set()
    for ln in lines[1:]:
        cells = ln.split("\t")
        key = fields.get(norm_label(cells[0]))
        if not key:
            continue
        for year, col in year_col.items():
            if col >= len(cells):
                continue
            v = _num(cells[col])
            if v is None:
                continue
            v *= scale.get(year, 1.0)
            if (year, key) in seen:  # 行名重复时（如"固定资产净额"与"固定资产及清理合计"）先到先得
                continue
            seen.add((year, key))
            out.setdefault(year, {})[key] = v
    return out


def panels(code: str, cache_dir: str = "data/cache",
           use_cache: bool = True, name: str = "") -> list[YearPanel]:
    """从新浪原报构建按年升序的面板；抓取失败的表跳过，不影响其他年份。"""
    merged: dict[int, dict[str, float]] = {}
    for report, fields in (("balance", BALANCE_FIELDS),
                           ("income", INCOME_FIELDS),
                           ("cashflow", CASHFLOW_FIELDS)):
        path = os.path.join(cache_dir, f"sina_{code}_{report}.csv")
        if not (use_cache and os.path.exists(path) and os.path.getsize(path) > 200):
            try:
                crosscheck.fetch(code, report, cache_dir=cache_dir, use_cache=use_cache)
            except OSError:
                continue
        if not os.path.exists(path):
            continue
        with open(path, encoding="gb18030", errors="replace") as f:
            text = f.read()
        for year, vals in parse_table(text, fields).items():
            merged.setdefault(year, {}).update(vals)

    out: list[YearPanel] = []
    for year in sorted(merged):
        data = merged[year]
        if data.get("total_assets") is None:
            continue
        out.append(YearPanel(year=year, code=code, name=name, data=data,
                             opinion="", company_type="", is_financial=False))
    return out

# 新浪 CSV 不提供的字段：审计意见、扣非归母净利润。依赖它们的两条规则在原报侧
# 结构性地无法触发，做原报/现报对比时必须两侧一起剔除，否则会把"字段缺失"
# 当成"造假痕迹变少"（ART04 权重 15、PRF03 权重 8，足以改变结论）。
UNAVAILABLE_RULES = {"ART04", "PRF03"}
