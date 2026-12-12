"""规则层：30 条可解释红旗规则。

每条规则是一个纯函数 fn(panels, i) -> RuleHit | None：
- panels 是按年度升序的 YearPanel 列表，i 是待评估年度下标；
- 返回 None 表示未触发；触发则返回证据字典，报告里原样展示，保证"每个结论都能回溯到原始数字"。

规则设计遵循三条原则：
1. 只看相对量（比率、增速差、结构占比），不看绝对规模，避免大小公司不可比；
2. 需要连续多年成立的规则一律要求"连续"，单年波动不作为结论；
3. 银行/保险/券商（is_financial）不参与工商企业规则，避免科目错配。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from . import metrics as M
from .normalize import YearPanel


@dataclass
class RuleHit:
    rule_id: str
    name: str
    category: str
    layer: str          # structure / articulation
    weight: float
    detail: str
    evidence: dict[str, object] = field(default_factory=dict)
    advice: str = ""


@dataclass
class Rule:
    rule_id: str
    name: str
    category: str
    layer: str
    weight: float
    fn: Callable[[list[YearPanel], int], RuleHit | None]


# ---------------------------------------------------------------- 工具
def _g(p: YearPanel, k: str) -> float | None:
    return p[k]


def _sum(*vals):
    if any(v is None for v in vals):
        return None
    return sum(vals)


def _fmt_yi(v: float | None) -> str:
    return "—" if v is None else f"{v / 1e8:,.2f} 亿元"


def _fmt_pct(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v * 100:.{digits}f}%"


def _hit(rid, name, cat, layer, weight, detail, evidence, advice) -> RuleHit:
    return RuleHit(rid, name, cat, layer, weight, detail, evidence, advice)


# ---------------------------------------------------------------- A. 现金与债务
def r_cash_high_debt(ps, i):
    p = ps[i]
    ta, cash, debt = _g(p, "total_assets"), _g(p, "cash"), M.interest_bearing_debt(p)
    if None in (ta, cash, debt) or ta <= 0 or debt <= 0:
        return None
    cash_ratio, debt_ratio = cash / ta, debt / ta
    cash_cover = cash / debt
    if cash_ratio > 0.15 and debt_ratio > 0.25 and cash_cover > 0.6:
        return _hit("CASH01", "存贷双高", "现金与债务", "structure", 9.0,
                    f"账面货币资金占总资产 {_fmt_pct(cash_ratio)}、有息负债占 {_fmt_pct(debt_ratio)}，"
                    f"货币资金可覆盖有息负债 {cash_cover:.2f} 倍，却仍在承担大额利息支出",
                    {"货币资金": _fmt_yi(cash), "有息负债": _fmt_yi(debt),
                     "货币资金/总资产": _fmt_pct(cash_ratio), "有息负债/总资产": _fmt_pct(debt_ratio),
                     "现金/有息负债": round(cash_cover, 2)},
                    "核对货币资金受限情况与银行函证，确认是否存在被大股东占用或虚构")
    return None


def r_implied_rate(ps, i):
    """【v2.0 已停用】融资成本异常偏低。

    规则审计结果：在 73 个回测年度里命中 2 次，全部是规范公司（格力 2022、万华 2022），
    对造假样本零命中。原因是真实的存贷双高公司通常按市场利率付息，反而不会触发；
    而低利率更常见的解释是票据贴现、政策性贷款或负债科目分类差异。
    保留函数作为研究参考，但不再进入打分，避免用 7 分权重制造噪声。
    """
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    rate = M.implied_interest_rate(p, prev)
    debt = M.interest_bearing_debt(p)
    ta = _g(p, "total_assets")
    if rate is None or debt is None or ta is None or ta <= 0:
        return None
    if rate < 0.02 and debt / ta > 0.20:
        return _hit("CASH02", "融资成本异常偏低", "现金与债务", "structure", 7.0,
                    f"有息负债占总资产 {_fmt_pct(debt / ta)}，但财务费用/平均有息负债仅 {_fmt_pct(rate)}，"
                    "低于同期 LPR 水平，负债真实性存疑",
                    {"隐含融资成本": _fmt_pct(rate), "有息负债": _fmt_yi(debt),
                     "财务费用": _fmt_yi(_g(p, "finance_exp"))},
                    "核查借款合同与利息资本化政策，确认负债是否为关联方过桥或虚增")
    return None


def r_liquidity_gap(ps, i):
    """短期偿债缺口。

    负营运资金本身不是罪：零售、公用事业靠占用上下游资金经营，是商业模式而非风险。
    真正的缺口要同时满足"现金盖不住短期债务"和"一年经营现金流也盖不住流动负债"——
    后者才说明公司没有自我修复能力。
    """
    p = ps[i]
    cash, short_debt, cr = _g(p, "cash"), _sum(_g(p, "short_loan"), _g(p, "noncurrent_liab_1y")), M.current_ratio(p)
    cfo, cl = _g(p, "cfo"), _g(p, "current_liab")
    if None in (cash, short_debt, cr):
        return None
    cfo_cover = M.safe_div(cfo, cl)
    if cfo_cover is None or cfo_cover >= 0.30:
        return None
    if cash < short_debt and cr < 1.0:
        return _hit("CASH03", "短期偿债缺口", "现金与债务", "structure", 3.0,
                    f"货币资金 {_fmt_yi(cash)} 不足以覆盖短期有息负债 {_fmt_yi(short_debt)}，"
                    f"流动比率 {cr:.2f} < 1，且经营现金流仅能覆盖流动负债的 {cfo_cover:.0%}",
                    {"货币资金": _fmt_yi(cash), "短期有息负债": _fmt_yi(short_debt),
                     "流动比率": round(cr, 2), "经营现金流/流动负债": round(cfo_cover, 2)},
                    "关注是否存在债务违约风险与持续经营疑虑")
    return None


def r_cash_yield(ps, i):
    """货币资金收益率。真实存款必然产生利息；账面巨款却不生息，是最硬的造假痕迹之一。"""
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    cash, ii, ta = _g(p, "cash"), _g(p, "interest_income"), _g(p, "total_assets")
    if cash is None or ii is None or ta is None or ta <= 0 or cash <= 0:
        return None
    avg_cash = M.avg(cash, _g(prev, "cash")) if prev is not None else cash
    if avg_cash is None or avg_cash <= 0:
        return None
    yield_rate = ii / avg_cash
    cash_ratio = cash / ta
    debt = M.interest_bearing_debt(p) or 0.0
    # 核心逻辑是"借贵钱、存贱钱"：账上有巨款却仍在大额举债付息，才说明这笔存款可能不真实。
    # 无有息负债的公司（如茅台）低存款收益率属于资金归集与存款结构问题，不能据此判定造假。
    if yield_rate < 0.010 and cash_ratio > 0.15 and debt / ta > 0.10:
        return _hit("CASH04", "货币资金收益率异常偏低", "现金与债务", "structure", 8.0,
                    f"账面货币资金占总资产 {_fmt_pct(cash_ratio)}，但利息收入/平均货币资金仅 "
                    f"{_fmt_pct(yield_rate)}，远低于同期存款利率——账上的钱可能根本不存在",
                    {"货币资金": _fmt_yi(cash), "货币资金/总资产": _fmt_pct(cash_ratio),
                     "利息收入": _fmt_yi(ii), "隐含存款收益率": _fmt_pct(yield_rate)},
                    "调取银行对账单与函证回函，核查是否存在定期存款质押、大股东资金归集或虚构余额")
    return None


# ---------------------------------------------------------------- B. 收入质量
def r_ar_growth(ps, i):
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    if prev is None:
        return None
    ar_g, rev_g = M.growth(_g(p, "ar"), _g(prev, "ar")), M.growth(_g(p, "revenue"), _g(prev, "revenue"))
    ar_ratio = M.safe_div(_g(p, "ar"), _g(p, "revenue"))
    if None in (ar_g, rev_g, ar_ratio):
        return None
    if ar_g - rev_g > 0.30 and ar_ratio > 0.15:
        return _hit("REV01", "应收账款增速远超营收", "收入质量", "structure", 8.0,
                    f"应收账款同比 {_fmt_pct(ar_g)}，营收同比 {_fmt_pct(rev_g)}，"
                    f"缺口 {_fmt_pct(ar_g - rev_g)}；应收账款/营收 {_fmt_pct(ar_ratio)}",
                    {"应收账款同比": _fmt_pct(ar_g), "营收同比": _fmt_pct(rev_g),
                     "应收账款": _fmt_yi(_g(p, "ar")), "应收账款/营收": _fmt_pct(ar_ratio)},
                    "核查前五大欠款方是否为关联方、账龄结构与坏账计提比例")
    return None


def r_ar_days_up(ps, i):
    if i < 1:
        return None
    p, prev = ps[i], ps[i - 1]
    d1, d0 = M.ar_days(p, prev), M.ar_days(prev)
    if d1 is None or d0 is None or d0 <= 0:
        return None
    if d1 > d0 * 1.30 and d1 - d0 > 20:
        return _hit("REV02", "应收周转显著恶化", "收入质量", "structure", 5.0,
                    f"应收账款周转天数由 {d0:.0f} 天升至 {d1:.0f} 天，回款效率下降 {((d1 / d0 - 1) * 100):.0f}%",
                    {"期初周转天数": round(d0, 1), "期末周转天数": round(d1, 1)},
                    "结合账龄结构与坏账准备计提比例，判断是否通过放宽信用政策虚增收入")
    return None


def r_cash_collection(ps, i):
    """销售收现比持续偏低。

    低收现比有两种完全不同的来源：票据结算（银行承兑汇票也是钱）和收入不实。
    区分它们靠的是利润的现金含量——票据最终会贴现回款，虚构收入不会。
    因此要求同时满足 CFO/净利润 < 1.0，把"收现比低但现金流健康"的公司排除掉。
    """
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    if prev is None:
        return None
    c1, c0 = M.cash_collection_ratio(p), M.cash_collection_ratio(prev)
    if c1 is None or c0 is None:
        return None
    ocf_ni = M.ocf_to_ni(p)
    if ocf_ni is None or ocf_ni >= 1.0:
        return None
    if c1 < 0.85 and c0 < 0.85:
        return _hit("REV03", "销售收现比持续偏低", "收入质量", "structure", 6.0,
                    f"连续两年销售商品收到现金/营业收入为 {c0:.2f}、{c1:.2f}，"
                    f"且经营现金流仅相当于净利润的 {ocf_ni:.2f} 倍，收入未转化为现金",
                    {"上期收现比": round(c0, 3), "本期收现比": round(c1, 3),
                     "经营现金流/净利润": round(ocf_ni, 2),
                     "销售收现": _fmt_yi(_g(p, "sales_cash")), "营业收入": _fmt_yi(_g(p, "revenue"))},
                    "比对增值税申报表与银行流水，验证收入是否真实发生")
    return None


def r_ocf_ni(ps, i):
    if i < 2:
        return None
    ratios = [M.ocf_to_ni(ps[j]) for j in (i - 2, i - 1, i)]
    if any(r is None for r in ratios):
        return None
    if all(r < 0.5 for r in ratios):
        return _hit("REV04", "净利润长期无现金流支撑", "收入质量", "structure", 8.0,
                    "连续三年经营现金流/净利润 < 0.5（{:.2f}、{:.2f}、{:.2f}），利润停留在账面上".format(*ratios),
                    {"近三年CFO/净利润": [round(r, 3) for r in ratios],
                     "本年净利润": _fmt_yi(_g(ps[i], "net_profit")),
                     "本年经营现金流": _fmt_yi(_g(ps[i], "cfo"))},
                    "重点核查是否存在提前确认收入、虚构销售或应收款项无法回收")
    return None


# ---------------------------------------------------------------- C. 存货与资产
def r_inventory_growth(ps, i):
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    if prev is None:
        return None
    inv_g, rev_g = M.growth(_g(p, "inventory"), _g(prev, "inventory")), M.growth(_g(p, "revenue"), _g(prev, "revenue"))
    inv_ratio = M.safe_div(_g(p, "inventory"), _g(p, "total_assets"))
    if None in (inv_g, rev_g, inv_ratio):
        return None
    if inv_g - rev_g > 0.30 and inv_ratio > 0.20:
        return _hit("AST01", "存货增速远超营收", "存货与资产", "structure", 8.0,
                    f"存货同比 {_fmt_pct(inv_g)}，营收同比 {_fmt_pct(rev_g)}；"
                    f"存货占总资产 {_fmt_pct(inv_ratio)}，存货是最难验证的资产科目",
                    {"存货同比": _fmt_pct(inv_g), "营收同比": _fmt_pct(rev_g),
                     "存货": _fmt_yi(_g(p, "inventory")), "存货/总资产": _fmt_pct(inv_ratio)},
                    "要求提供存货明细、盘点记录与跌价准备测试；农林牧渔类尤其需要实地核查")
    return None


def r_inventory_days(ps, i):
    if i < 1:
        return None
    p, prev = ps[i], ps[i - 1]
    d1, d0 = M.inventory_days(p, prev), M.inventory_days(prev)
    if d1 is None or d0 is None or d0 <= 0:
        return None
    if d1 > d0 * 1.50 and d1 - d0 > 30:
        return _hit("AST02", "存货周转天数大幅拉长", "存货与资产", "structure", 6.0,
                    f"存货周转天数由 {d0:.0f} 天升至 {d1:.0f} 天（+{((d1 / d0 - 1) * 100):.0f}%），存货积压或计价异常",
                    {"期初周转天数": round(d0, 1), "期末周转天数": round(d1, 1)},
                    "关注存货可变现净值测试与跌价准备是否充分")
    return None


def r_soft_asset(ps, i):
    p = ps[i]
    ta = _g(p, "total_assets")
    soft = _sum(_g(p, "inventory") or 0, _g(p, "ar") or 0, _g(p, "other_rece") or 0,
                _g(p, "goodwill") or 0, _g(p, "develop_expense") or 0)
    if ta is None or soft is None or ta <= 0:
        return None
    ratio = soft / ta
    if ratio > 0.50:
        return _hit("AST03", "资产结构偏软", "存货与资产", "structure", 5.0,
                    f"存货+应收+其他应收+商誉+开发支出合计占总资产 {_fmt_pct(ratio)}，"
                    "可验证性弱的资产占比过高",
                    {"软资产合计": _fmt_yi(soft), "占总资产": _fmt_pct(ratio)},
                    "对软资产逐项做减值测试，评估净资产的可信度")
    return None


def r_other_rece(ps, i):
    p = ps[i]
    ratio = M.other_rece_ratio(p)
    if ratio is None:
        return None
    if ratio > 0.05 and (_g(p, "other_rece") or 0) > 5e7:
        return _hit("AST04", "其他应收款异常", "存货与资产", "structure", 6.0,
                    f"其他应收款占总资产 {_fmt_pct(ratio)}（> 5%），通常指向关联方资金占用或非经营性往来",
                    {"其他应收款": _fmt_yi(_g(p, "other_rece")), "占总资产": _fmt_pct(ratio)},
                    "穿透核查其他应收款对手方，确认是否构成大股东非经营性资金占用")
    return None


def r_cip_stuck(ps, i):
    """【v2.0 已合并】在建工程占比过高。

    与 OTH05（在建工程占总资产）测的是同一件事，只是分母不同，同时启用等于
    对同一现象重复计分。保留 OTH05（分母为总资产，与资本化风险更直接相关），
    本函数不再进入规则表。
    """
    p = ps[i]
    ratio = M.cip_to_fixed(p)
    if ratio is None:
        return None
    if ratio > 0.50 and (_g(p, "cip") or 0) > 5e8:
        return _hit("AST05", "在建工程占比过高", "存货与资产", "structure", 5.0,
                    f"在建工程/固定资产 = {ratio:.2f}（> 0.5），长期挂账的在建工程是利润调节与资金体外循环的常见通道",
                    {"在建工程": _fmt_yi(_g(p, "cip")), "固定资产": _fmt_yi(_g(p, "fixed_asset"))},
                    "核查在建工程转固时点、供应商是否关联方、工程进度与付款是否匹配")
    return None


def r_goodwill(ps, i):
    p = ps[i]
    ratio = M.goodwill_to_equity(p)
    if ratio is None:
        return None
    if ratio > 0.25 and (_g(p, "goodwill") or 0) > 1e8:
        return _hit("AST06", "商誉占净资产过高", "存货与资产", "structure", 6.0,
                    f"商誉/归母净资产 = {_fmt_pct(ratio)}（> 25%），存在集中计提减值调节利润的空间",
                    {"商誉": _fmt_yi(_g(p, "goodwill")), "归母净资产": _fmt_yi(_g(p, "parent_equity"))},
                    "关注商誉减值测试的关键假设与业绩承诺完成情况")
    return None


def r_prepayment(ps, i):
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    pre, rev = _g(p, "prepayment"), _g(p, "revenue")
    if pre is None or rev is None or rev <= 0:
        return None
    ratio = pre / rev
    g = M.growth(pre, _g(prev, "prepayment")) if prev else None
    if ratio > 0.10 and (g is None or g > 0.50) and pre > 1e8:
        return _hit("AST07", "预付款项异常膨胀", "存货与资产", "structure", 5.0,
                    f"预付款项/营业收入 = {_fmt_pct(ratio)}，同比 {_fmt_pct(g)}，"
                    "预付款是资金流出的隐蔽通道",
                    {"预付款项": _fmt_yi(pre), "占营收": _fmt_pct(ratio), "同比": _fmt_pct(g)},
                    "核查预付款对手方资质、合同真实性以及是否最终回流至关联方")
    return None


# ---------------------------------------------------------------- D. 利润结构
def r_gross_margin_jump(ps, i):
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    if prev is None:
        return None
    gm1, gm0 = M.gross_margin(p), M.gross_margin(prev)
    rev_g = M.growth(_g(p, "revenue"), _g(prev, "revenue"))
    if None in (gm1, gm0, rev_g):
        return None
    if gm1 - gm0 > 0.05 and rev_g < 0.10:
        return _hit("PRF01", "毛利率逆势跳升", "利润结构", "structure", 6.0,
                    f"营收同比 {_fmt_pct(rev_g)}，毛利率却从 {_fmt_pct(gm0)} 升至 {_fmt_pct(gm1)}，"
                    "缺乏规模效应支撑的毛利率提升往往来自成本少计或收入虚增",
                    {"上期毛利率": _fmt_pct(gm0), "本期毛利率": _fmt_pct(gm1), "营收同比": _fmt_pct(rev_g)},
                    "拆分产品结构与单位成本，核对主要原材料采购价格与同行业毛利率")
    return None


def r_tax_rate(ps, i):
    p = ps[i]
    rate = M.effective_tax_rate(p)
    tp = _g(p, "total_profit")
    if rate is None or tp is None or tp <= 0:
        return None
    if rate < 0.05 or rate > 0.40:
        return _hit("PRF02", "有效税率异常", "利润结构", "structure", 5.0,
                    f"所得税费用/利润总额 = {_fmt_pct(rate)}，偏离 25% 法定税率与常见优惠区间",
                    {"利润总额": _fmt_yi(tp), "所得税费用": _fmt_yi(_g(p, "income_tax")), "有效税率": _fmt_pct(rate)},
                    "核查税收优惠资质、递延所得税资产确认依据，排除为匹配利润而倒算所得税")
    return None


def r_nonrecurring(ps, i):
    p = ps[i]
    share = M.non_recurring_share(p)
    if share is None:
        return None
    if share > 0.50:
        return _hit("PRF03", "利润高度依赖非经常性损益", "利润结构", "structure", 4.0,
                    f"非经常性损益占归母净利润 {_fmt_pct(share)}（> 50%），主业盈利能力薄弱",
                    {"归母净利润": _fmt_yi(_g(p, "parent_net_profit")),
                     "扣非净利润": _fmt_yi(_g(p, "deduct_parent_np")), "非经常性占比": _fmt_pct(share)},
                    "剔除非经常性损益后重估估值，警惕通过资产处置、政府补助美化报表")
    return None


def r_minority_mismatch(ps, i):
    p = ps[i]
    mp, me = M.minority_profit_share(p), M.minority_equity_share(p)
    if mp is None or me is None:
        return None
    if abs(mp - me) > 0.25:
        return _hit("PRF04", "少数股东损益与权益错配", "利润结构", "structure", 6.0,
                    f"少数股东享有权益 {_fmt_pct(me)}，却分走净利润 {_fmt_pct(mp)}，"
                    "两者严重不匹配，常见于通过少数股东输送或转移利润",
                    {"少数股东权益占比": _fmt_pct(me), "少数股东损益占比": _fmt_pct(mp)},
                    "核查主要非全资子公司的持股比例与实际经营业绩")
    return None


def r_finance_burden(ps, i):
    p = ps[i]
    fe, rev, cfo = _g(p, "finance_exp"), _g(p, "revenue"), _g(p, "cfo")
    if fe is None or rev is None or rev <= 0 or cfo is None:
        return None
    ratio = fe / rev
    if ratio > 0.05 and cfo < 0:
        return _hit("PRF05", "财务费用侵蚀且现金流为负", "利润结构", "structure", 5.0,
                    f"财务费用/营业收入 = {_fmt_pct(ratio)}，同时经营现金流为 {_fmt_yi(cfo)}",
                    {"财务费用": _fmt_yi(fe), "占营收": _fmt_pct(ratio), "经营现金流": _fmt_yi(cfo)},
                    "高利息负担叠加经营失血，需评估持续经营能力与债务重组风险")
    return None


# ---------------------------------------------------------------- E. 勾稽与审计
def r_balance_identity(ps, i):
    p = ps[i]
    ta, tl, te = _g(p, "total_assets"), _g(p, "total_liab"), _g(p, "total_equity")
    if None in (ta, tl, te) or ta <= 0:
        return None
    gap = abs(ta - (tl + te))
    if gap / ta > 0.001:
        return _hit("ART01", "资产负债表不平", "勾稽关系", "articulation", 10.0,
                    f"资产总计 {_fmt_yi(ta)} ≠ 负债 {_fmt_yi(tl)} + 所有者权益 {_fmt_yi(te)}，"
                    f"差额 {gap / 1e8:,.4f} 亿元，占比 {gap / ta * 100:.4f}%",
                    {"资产总计": _fmt_yi(ta), "负债合计": _fmt_yi(tl), "所有者权益合计": _fmt_yi(te),
                     "不平衡额": _fmt_yi(gap)},
                    "报表本身必须平衡，不平通常意味着数据源口径差异或科目重分类未同步")
    return None


def r_ni_mismatch(ps, i):
    p = ps[i]
    ni_is, ni_cf = _g(p, "net_profit"), _g(p, "net_profit_cf")
    if ni_is is None or ni_cf is None:
        return None
    denom = max(abs(ni_is), 1e6)
    gap = abs(ni_is - ni_cf)
    if gap / denom > 0.02:
        return _hit("ART02", "两表净利润不一致", "勾稽关系", "articulation", 8.0,
                    f"利润表净利润 {_fmt_yi(ni_is)} 与现金流量表补充资料净利润 {_fmt_yi(ni_cf)} "
                    f"相差 {_fmt_yi(gap)}",
                    {"利润表净利润": _fmt_yi(ni_is), "现金流量表净利润": _fmt_yi(ni_cf)},
                    "两张表的净利润必须一致，不一致说明勾稽被破坏或存在追溯调整")
    return None


def r_re_equity(ps, i):
    p = ps[i]
    parts = _sum(_g(p, "surplus_reserve") or 0, _g(p, "unassign_profit") or 0,
                 _g(p, "share_capital") or 0, _g(p, "capital_reserve") or 0)
    pe = _g(p, "parent_equity")
    if parts is None or pe is None or pe <= 0:
        return None
    gap = abs(parts - pe)
    if gap / pe > 0.10:
        return _hit("ART03", "权益内部结构不匹配", "勾稽关系", "articulation", 5.0,
                    f"实收资本+资本公积+盈余公积+未分配利润 = {_fmt_yi(parts)}，"
                    f"与归母权益 {_fmt_yi(pe)} 相差 {_fmt_pct(gap / pe)}",
                    {"四项合计": _fmt_yi(parts), "归母权益": _fmt_yi(pe)},
                    "差异可能来自其他综合收益、库存股或永续债分类，需核对所有者权益变动表")
    return None


def r_opinion(ps, i):
    p = ps[i]
    op = (p.opinion or "").strip()
    if not op:
        return None
    # 注意："标准无保留意见" 里也含 "保留" 二字，必须先排除"无保留"，
    # 否则会把全部公司误判为非标意见。
    is_clean = "无保留" in op
    severe = ("无法表示" in op) or ("否定" in op) or (("保留" in op) and not is_clean)
    soft = ("强调" in op) or ("持续经营" in op)
    if not (severe or soft):
        return None
    weight = 15.0 if severe else 6.0
    return _hit("ART04", "非标准审计意见", "勾稽关系", "articulation", weight,
                f"审计意见为「{op}」，注册会计师已对报表整体或特定事项出具保留意见",
                {"审计意见类型": op},
                "非标意见是最直接的风险信号，须逐字阅读审计报告中的「形成保留意见的基础」段落")


def r_negative_equity(ps, i):
    p = ps[i]
    pe = _g(p, "parent_equity")
    if pe is None:
        return None
    if pe < 0:
        return _hit("ART05", "归母净资产为负", "勾稽关系", "articulation", 10.0,
                    f"归属于母公司所有者权益为 {_fmt_yi(pe)}，已资不抵债",
                    {"归母净资产": _fmt_yi(pe)},
                    "触及退市风险警示条件，需评估持续经营假设是否仍成立")
    return None


# ---------------------------------------------------------------- F. 其他
def r_revenue_up_profit_down(ps, i):
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    if prev is None:
        return None
    rg = M.growth(_g(p, "revenue"), _g(prev, "revenue"))
    pg = M.growth(_g(p, "net_profit"), _g(prev, "net_profit"))
    if rg is None or pg is None:
        return None
    if rg > 0.20 and pg < 0:
        return _hit("OTH01", "增收不增利", "其他", "structure", 4.0,
                    f"营收同比 {_fmt_pct(rg)}，净利润同比 {_fmt_pct(pg)}，规模扩张未转化为利润",
                    {"营收同比": _fmt_pct(rg), "净利润同比": _fmt_pct(pg)},
                    "判断是否为低价抢单、成本失控或费用前置")
    return None


def r_high_leverage(ps, i):
    p = ps[i]
    dr = M.debt_ratio(p)
    if dr is None:
        return None
    if dr > 0.80:
        return _hit("OTH02", "资产负债率过高", "其他", "structure", 5.0,
                    f"资产负债率 {_fmt_pct(dr)}（> 80%），财务弹性接近极限",
                    {"资产负债率": _fmt_pct(dr)},
                    "关注债务到期结构与再融资能力")
    return None


def r_rd_capitalized(ps, i):
    p = ps[i]
    dev, rd = _g(p, "develop_expense"), _g(p, "rd_exp")
    ta = _g(p, "total_assets")
    if dev is None or rd is None or ta is None or rd <= 0 or dev < 5e7:
        return None
    if dev / ta < 0.01:  # 金额相对资产规模不重大，不构成风险信号
        return None
    ratio = dev / rd
    if ratio > 0.50:
        return _hit("OTH03", "研发支出资本化比例过高", "其他", "structure", 4.0,
                    f"开发支出/研发费用 = {_fmt_pct(ratio)}，资本化率偏高会推迟费用确认、虚增当期利润",
                    {"开发支出": _fmt_yi(dev), "研发费用": _fmt_yi(rd)},
                    "核查资本化条件是否满足，对比同行业资本化政策")
    return None


def r_other_payable(ps, i):
    p = ps[i]
    op, ta = _g(p, "other_payable"), _g(p, "total_assets")
    if op is None or ta is None or ta <= 0:
        return None
    ratio = op / ta
    if ratio > 0.10:
        return _hit("OTH04", "其他应付款占比过高", "其他", "structure", 5.0,
                    f"其他应付款占总资产 {_fmt_pct(ratio)}，可能隐藏关联方资金拆借",
                    {"其他应付款": _fmt_yi(op), "占总资产": _fmt_pct(ratio)},
                    "穿透核查其他应付款对象与形成原因")
    return None


def r_ar_level(ps, i):
    """应收账款绝对水平异常。两票制、渠道压货、虚构客户都会把应收账款推到高位。

    高应收本身可能是行业属性（政府客户、工程类商业模式），所以必须叠加"还在恶化"
    ——应收增速明显快于营收增速。一直高且稳定的是生意模式，突然变高的是账。
    """
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    ar, rev, ta = _g(p, "ar"), _g(p, "revenue"), _g(p, "total_assets")
    if None in (ar, rev, ta) or rev <= 0 or ta <= 0 or ar <= 0:
        return None
    days = M.ar_days(p, prev)
    if days is None or days <= 120 or ar / ta <= 0.20:
        return None
    g_ar = M.growth(ar, _g(prev, "ar")) if prev is not None else None
    g_rev = M.growth(rev, _g(prev, "revenue")) if prev is not None else None
    if g_ar is not None and g_rev is not None and g_ar - g_rev < 0.10:
        return None
    return _hit("REV05", "应收账款绝对水平过高", "收入质量", "structure", 6.0,
                f"应收账款周转天数 {days:.0f} 天（> 120 天），应收账款占总资产 {_fmt_pct(ar / ta)}，"
                f"相当于 {ar / rev:.2f} 年的营业收入沉淀在应收款里",
                {"应收账款": _fmt_yi(ar), "周转天数": round(days, 1),
                 "应收账款/营收": round(ar / rev, 3), "占总资产": _fmt_pct(ar / ta),
                 "应收同比": _fmt_pct(g_ar) if g_ar is not None else "—",
                 "营收同比": _fmt_pct(g_rev) if g_rev is not None else "—"},
                "核查账龄结构、坏账准备计提比例，以及前五大客户是否与公司存在关联关系")


def r_inventory_days_abs(ps, i):
    p, prev = ps[i], ps[i - 1] if i > 0 else None
    days = M.inventory_days(p, prev)
    if days is None or days <= 730:
        return None
    # 存货周转慢本身有行业属性（白酒陈酿、房地产、造船），单独看会误伤。
    # 只有同时满足"存货占比高 + 毛利率低 + 利润没现金流支撑"三个条件，才构成异常。
    inv_ratio = M.safe_div(_g(p, "inventory"), _g(p, "total_assets")) or 0.0
    gm = M.gross_margin(p)
    ocf_ni = M.ocf_to_ni(p)
    if inv_ratio <= 0.30 or gm is None or gm >= 0.40 or ocf_ni is None or ocf_ni >= 0.80:
        return None
    return _hit("AST08", "存货周转超两年", "存货与资产", "structure", 7.0,
                f"存货周转天数 {days:.0f} 天（> 730 天），存货变现能力存疑，跌价风险被低估",
                {"存货周转天数": round(days, 1), "存货": _fmt_yi(_g(p, "inventory"))},
                "要求提供存货库龄表与可变现净值测试，警惕以存货科目消化虚构资产")


def r_cip_ratio(ps, i):
    """在建工程占总资产过高。

    重资产扩张型公司（化工、电力）常年高在建工程，但它们的经营现金流能覆盖资本开支，
    这类"扩张"与"以工程名义转出资金"是两件事。因此叠加一条豁免：
    现金流足以自我造血（CFO/净利润 ≥ 1）且占比未极端（< 30%）时不计分。
    """
    p = ps[i]
    cip, ta = _g(p, "cip"), _g(p, "total_assets")
    if cip is None or ta is None or ta <= 0:
        return None
    ratio = cip / ta
    if ratio <= 0.15:
        return None
    ocf_ni = M.ocf_to_ni(p)
    if ratio < 0.30 and ocf_ni is not None and ocf_ni >= 1.0:
        return None
    return _hit("OTH05", "在建工程占总资产过高", "其他", "structure", 5.0,
                f"在建工程占总资产 {_fmt_pct(ratio)}（> 15%），长期不转固的在建工程是资金体外循环的常见出口",
                {"在建工程": _fmt_yi(cip), "占总资产": _fmt_pct(ratio),
                 "经营现金流/净利润": round(ocf_ni, 2) if ocf_ni is not None else "—"},
                "核查工程进度、承建方背景与付款对象，确认是否存在通过虚增工程造价转移资金")


# ---------------------------------------------------------------- 规则表
RULES: list[Rule] = [
    # A 现金与债务
    Rule("CASH01", "存贷双高", "现金与债务", "structure", 9.0, r_cash_high_debt),
    # CASH02 已停用：见 r_implied_rate 的说明（零命中造假样本，仅误伤规范公司）
    Rule("CASH03", "短期偿债缺口", "现金与债务", "structure", 3.0, r_liquidity_gap),
    Rule("CASH04", "货币资金收益率异常偏低", "现金与债务", "structure", 8.0, r_cash_yield),
    # B 收入质量
    Rule("REV01", "应收账款增速远超营收", "收入质量", "structure", 8.0, r_ar_growth),
    Rule("REV02", "应收周转显著恶化", "收入质量", "structure", 5.0, r_ar_days_up),
    Rule("REV03", "销售收现比持续偏低", "收入质量", "structure", 6.0, r_cash_collection),
    Rule("REV04", "净利润长期无现金流支撑", "收入质量", "structure", 8.0, r_ocf_ni),
    Rule("REV05", "应收账款绝对水平过高", "收入质量", "structure", 6.0, r_ar_level),
    # C 存货与资产
    Rule("AST01", "存货增速远超营收", "存货与资产", "structure", 8.0, r_inventory_growth),
    Rule("AST02", "存货周转天数大幅拉长", "存货与资产", "structure", 6.0, r_inventory_days),
    Rule("AST03", "资产结构偏软", "存货与资产", "structure", 5.0, r_soft_asset),
    Rule("AST04", "其他应收款异常", "存货与资产", "structure", 6.0, r_other_rece),
    # AST05 已合并进 OTH05：同一现象（在建工程）不重复计分
    Rule("AST06", "商誉占净资产过高", "存货与资产", "structure", 6.0, r_goodwill),
    Rule("AST07", "预付款项异常膨胀", "存货与资产", "structure", 5.0, r_prepayment),
    Rule("AST08", "存货周转超两年", "存货与资产", "structure", 7.0, r_inventory_days_abs),
    # D 利润结构
    Rule("PRF01", "毛利率逆势跳升", "利润结构", "structure", 6.0, r_gross_margin_jump),
    Rule("PRF02", "有效税率异常", "利润结构", "structure", 5.0, r_tax_rate),
    Rule("PRF03", "利润依赖非经常性损益", "利润结构", "structure", 4.0, r_nonrecurring),
    Rule("PRF04", "少数股东损益与权益错配", "利润结构", "structure", 6.0, r_minority_mismatch),
    Rule("PRF05", "财务费用侵蚀且现金流为负", "利润结构", "structure", 5.0, r_finance_burden),
    # E 勾稽与审计
    Rule("ART01", "资产负债表不平", "勾稽关系", "articulation", 10.0, r_balance_identity),
    Rule("ART02", "两表净利润不一致", "勾稽关系", "articulation", 8.0, r_ni_mismatch),
    Rule("ART03", "权益内部结构不匹配", "勾稽关系", "articulation", 6.0, r_re_equity),
    Rule("ART04", "非标准审计意见", "勾稽关系", "articulation", 15.0, r_opinion),
    Rule("ART05", "归母净资产为负", "勾稽关系", "articulation", 10.0, r_negative_equity),
    # F 其他
    Rule("OTH01", "增收不增利", "其他", "structure", 4.0, r_revenue_up_profit_down),
    Rule("OTH02", "资产负债率过高", "其他", "structure", 5.0, r_high_leverage),
    Rule("OTH03", "研发资本化比例过高", "其他", "structure", 4.0, r_rd_capitalized),
    Rule("OTH04", "其他应付款占比过高", "其他", "structure", 5.0, r_other_payable),
    Rule("OTH05", "在建工程占总资产过高", "其他", "structure", 5.0, r_cip_ratio),
]

CATEGORIES = ["现金与债务", "收入质量", "存货与资产", "利润结构", "勾稽关系", "其他"]

# 每条规则一句话的"为什么"——供 `finhunter rules --id` 与文档使用。
# 这里写的是经济逻辑，不是阈值；阈值看函数实现，报告里会连证据一起给出。
RULE_NOTES = {
    "CASH01": "账上趴着大额现金却仍在高息举债，正常经营不会这么干：要么钱被占用，要么钱不存在。",
    "CASH03": "短期债务超过可动用流动资产，且经营现金流盖不住流动负债——负营运资金可以是商业模式，失去自我修复能力才是问题。",
    "CASH04": "存款必然生息。账面巨款几乎不产生利息，是\"钱不存在\"最硬的旁证；要求同时有有息负债，避免误伤资金归集型公司。",
    "REV01": "应收账款增速远超营收，等于把未来几年的收入提前记账，或把货赊给了付不出钱的人。",
    "REV02": "应收周转天数明显拉长，回款变慢；若同时营收还在涨，说明销售靠放宽信用换来的。",
    "REV03": "卖出去的商品没换回现金，收现比长期偏低；叠加现金流验证，排除票据结算的正常情形。",
    "REV04": "连续多年净利润没有经营现金流支撑，利润只停留在账面，是虚增收入最典型的痕迹。",
    "REV05": "应收绝对水平过高且还在恶化（增速快于营收），收入质量与坏账风险同时存疑。",
    "AST01": "存货增速远超营收，货越堆越多卖不动，存货是最容易藏虚增资产的科目。",
    "AST02": "存货周转天数大幅拉长，积压或计价异常，跌价准备很可能提得不够。",
    "AST03": "存货、应收、其他应收、商誉、开发支出合计占比过高，这些科目最难验证，净资产可信度低。",
    "AST04": "其他应收款异常膨胀，常被用来给关联方输血或藏匿资金占用。",
    "AST06": "商誉占净资产过高，一旦减值净资产瞬间缩水，也常被用来掩盖收购溢价。",
    "AST07": "预付款项异常膨胀，可能是把钱付给了关联方或虚构的供应商。",
    "AST08": "存货周转超过两年，变现能力存疑；同时要求毛利率低、现金流差，排除白酒陈酿等正常慢周转。",
    "PRF01": "营收下滑而毛利率跳升，缺乏规模效应支撑的毛利改善，通常来自成本少计或收入虚增。",
    "PRF02": "有效税率明显偏离法定税率且无合理解释，可能通过调节递延所得税或跨期确认利润。",
    "PRF03": "利润主要靠政府补助、资产处置等非经常性损益，主业并不赚钱，持续性存疑。",
    "PRF04": "少数股东损益与少数股东权益不匹配，可能通过子公司股权结构转移利润或隐藏亏损。",
    "PRF05": "利息负担吃掉利润，同时经营现金流为负，偿债能力与持续经营同时亮红灯。",
    "ART01": "资产 ≠ 负债 + 权益，报表本身不平，任何后续分析都失去基础。",
    "ART02": "利润表净利润与现金流量表补充资料净利润不一致，说明两套账的口径对不上。",
    "ART03": "盈余公积、未分配利润与净利润的累积关系对不上，可能存在跨期调节。",
    "ART04": "非标准审计意见是会计师给出的最直接警告，权重最高的单条证据。",
    "ART05": "归母净资产为负，资不抵债，退市与重组风险已经现实化。",
    "OTH01": "营收增长而利润下降，增收不增利，说明增长是靠降价或让利换来的。",
    "OTH02": "资产负债率过高，财务弹性耗尽，任何外部冲击都可能触发流动性危机。",
    "OTH03": "研发支出资本化比例过高，把费用挪到资产里，当期利润被美化。",
    "OTH04": "其他应付款占比过高，可能是关联方资金拆借或体外循环的通道。",
    "OTH05": "在建工程占总资产过高且长期不转固，利息资本化与资金体外循环的常见藏身处；现金流健康的扩张期公司豁免。",
}


def evaluate(ps: list[YearPanel], i: int) -> list[RuleHit]:
    hits: list[RuleHit] = []
    if ps[i].is_financial:
        return hits
    for rule in RULES:
        try:
            h = rule.fn(ps, i)
        except Exception:  # noqa: BLE001 - 单条规则异常不应中断整体评估
            h = None
        if h:
            hits.append(h)
    return hits
