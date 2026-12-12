"""同业相对规则：把"绝对数值大不大"升级为"相对同行排第几"。

这几条规则的存在意义，是补上绝对阈值最大的漏洞——行业不可比。
所有规则都要求同时满足"相对异常"和"绝对异常"两个条件，
只看分位不看绝对值会误伤行业龙头（龙头本来就在 95 分位）。
"""

from __future__ import annotations

from . import metrics as M
from .industry import IndustryBench
from .normalize import YearPanel
from .rules import RuleHit, _fmt_pct, _hit

# 供 `finhunter rules` 与文档使用的元数据；权重必须与下方 _hit 调用保持一致（有测试守着）。
INDUSTRY_RULE_META = [
    ("IND01", "毛利率跃升至同业高位", 6.0),
    ("IND02", "净利率高于同业但无现金流", 6.0),
    ("IND03", "增速领先同业但回款跟不上", 5.0),
    ("IND04", "利润现金含量显著低于同业", 5.0),
]


def evaluate_industry(cur: YearPanel, prev: YearPanel | None, bench: IndustryBench) -> list[RuleHit]:
    if not bench.loaded or cur.is_financial:
        return []
    ind = bench.industry(cur.code)
    scope = ind or "全市场"
    hits: list[RuleHit] = []

    # IND01 毛利率显著高于同业，且这个优势是"最近才出现的"
    # 只比同业不比自身会误伤茅台这类长期高毛利的真龙头——
    # 真正可疑的是"超额毛利在一年内突然出现"，那意味着成本口径或收入口径被改动过。
    gm = M.gross_margin(cur)
    gm_prev = M.gross_margin(prev) if prev is not None else None
    med_gm = bench.median(ind, "gross_margin")
    pct_gm = bench.percentile(ind, "gross_margin", None if gm is None else gm * 100)
    if gm is not None and gm_prev is not None and med_gm is not None and pct_gm is not None:
        gap = gm * 100 - med_gm
        jump = gm - gm_prev
        if gap > 15 and pct_gm >= 90 and jump > 0.05:
            hits.append(_hit(
                "IND01", "毛利率跃升至同业高位", "同业相对", "structure", 6.0,
                f"毛利率由 {_fmt_pct(gm_prev)} 升至 {_fmt_pct(gm)}（+{jump * 100:.1f} pct），"
                f"高出{scope}中位数 {gap:.1f} 个百分点，位于第 {pct_gm:.0f} 百分位",
                {"本公司毛利率": _fmt_pct(gm), "上年毛利率": _fmt_pct(gm_prev),
                 "基准中位数": f"{med_gm:.1f}%", "基准分位": f"{pct_gm:.0f}%",
                 "基准范围": f"{scope}（{bench.peers(ind) if ind else len(bench.market.get('gross_margin', []))} 家）"},
                "要求拆分产品结构、单位成本与主要客户，说明毛利率跃升的来源；"
                "一年内跑赢全行业的产品结构变化通常需要强证据支撑",
            ))

    # IND02 净利率高且利润没有现金流支撑
    nm = M.net_margin(cur)
    med_nm = bench.median(ind, "net_margin")
    ocf_ni = M.ocf_to_ni(cur)
    if nm is not None and med_nm is not None and ocf_ni is not None:
        gap = nm * 100 - med_nm
        if gap > 10 and ocf_ni < 0.5:
            hits.append(_hit(
                "IND02", "净利率高于同业但无现金流", "同业相对", "structure", 6.0,
                f"净利率 {_fmt_pct(nm)} 高出{scope}中位数 {gap:.1f} 个百分点，"
                f"但经营现金流/净利润仅 {ocf_ni:.2f}，超额利润没有现金落地",
                {"本公司净利率": _fmt_pct(nm), "基准中位数": f"{med_nm:.1f}%",
                 "经营现金流/净利润": f"{ocf_ni:.2f}", "基准范围": scope},
                "高利润率必须由现金回款验证；利润高而现金差，是虚增收入最典型的组合",
            ))

    # IND03 营收增速冲到行业顶端，但收现比偏低
    rev_g = M.growth(cur["revenue"], prev["revenue"]) if prev else None
    pct_rg = bench.percentile(ind, "rev_growth", None if rev_g is None else rev_g * 100)
    collect = M.cash_collection_ratio(cur)
    if rev_g is not None and pct_rg is not None and collect is not None:
        if pct_rg >= 95 and rev_g > 0.30 and collect < 0.90:
            hits.append(_hit(
                "IND03", "增速领先同业但回款跟不上", "同业相对", "structure", 5.0,
                f"营收同比 {_fmt_pct(rev_g)}，位于{scope}第 {pct_rg:.0f} 百分位，"
                f"但销售商品收到现金/营业收入仅 {collect:.2f}",
                {"营收同比": _fmt_pct(rev_g), "基准分位": f"{pct_rg:.0f}%",
                 "销售收现比": f"{collect:.2f}", "基准范围": scope},
                "核对大客户合同、发货记录与回款流水，确认高增长是否由放宽信用政策或虚构交易支撑",
            ))

    # IND04 利润的现金含量在同行里垫底
    if cur["cfo"] is not None and cur["net_profit"] and cur["net_profit"] > 0:
        ratio = cur["cfo"] / cur["net_profit"]
        med_ocf = bench.median(ind, "ocf_to_eps")
        if med_ocf is not None and ratio < 0.3 and ratio < med_ocf * 0.4:
            hits.append(_hit(
                "IND04", "利润现金含量显著低于同业", "同业相对", "structure", 5.0,
                f"经营现金流/净利润 = {ratio:.2f}，{scope}中位数为 {med_ocf:.2f}，"
                "利润的现金含量在同行中处于明显劣势",
                {"经营现金流/净利润": f"{ratio:.2f}", "基准中位数": f"{med_ocf:.2f}",
                 "基准范围": scope},
                "同业普遍能把利润转化为现金，本公司不能，说明收入确认或回款环节存在特殊安排",
            ))

    return hits
