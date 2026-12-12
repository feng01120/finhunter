"""融合引擎：把三路证据折算成 0-100 的风险分与风险等级。

为什么分层而不是简单加权：
- 学术模型给出"整体像不像"的先验，但单模型误报率高，不宜单独用；
- 结构规则锁定"具体哪里不对"，可解释，但阈值依赖经验；
- 勾稽与审计是硬约束——报表本身不平、两表净利润对不上、审计非标，这类信号一旦出现，
  无论模型分数多低都应当直接抬升风险等级。
三层各自封顶后相加，任何一层都无法单独刷满分数，避免单点误判主导结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import config
from . import metrics as M
from .industry import IndustryBench
from .industry_rules import evaluate_industry
from .models import ModelResult, run_all_models
from .normalize import YearPanel
from .rules import RuleHit, evaluate

MODEL_POINTS = {"异常": 10.0, "关注": 5.0, "正常": 0.0, "无法计算": 0.0}


@dataclass
class ScanResult:
    code: str
    name: str
    year: int
    score: float
    level: str
    color: str
    meaning: str
    model_results: list[ModelResult] = field(default_factory=list)
    rule_hits: list[RuleHit] = field(default_factory=list)
    layer_scores: dict[str, float] = field(default_factory=dict)
    category_scores: dict[str, float] = field(default_factory=dict)
    data_completeness: float = 1.0
    notes: list[str] = field(default_factory=list)
    is_fin: bool = False
    industry: str | None = None
    industry_peers: int = 0
    # v2.0：结论可信度与可复算所需的中间量
    confidence: str = "高"
    confidence_reasons: list[str] = field(default_factory=list)
    struct_discount: float = 1.0
    history_years: int = 0

    @property
    def is_financial(self) -> bool:
        return self.is_fin


def assess_confidence(p: YearPanel, prev_found: bool, comp: float,
                     has_bench: bool, history_years: int,
                     industry_known: bool = True) -> tuple[str, list[str]]:
    """给结论标注可信度。

    这不是谦辞，而是可操作的警示：低可信度意味着"分数未必错，但证据链不完整"，
    读者应当先补数据再看结论，而不是直接采信分数。

    industry_known=False 而 has_bench=True 是一种常见情形：已退市公司不在当期全 A
    横截面里，取不到行业分类，同业规则只能退回全市场分位。这种情况比"完全没有基准"
    好，但比"真正同业比较"弱，所以照样扣 1 分，但理由要写清楚。
    """
    reasons: list[str] = []
    pts = 0
    if comp < 0.7:
        reasons.append(f"关键科目覆盖率仅 {comp:.0%}")
        pts += 2
    elif comp < 0.9:
        reasons.append(f"关键科目覆盖率 {comp:.0%}，个别指标为估算")
        pts += 1
    if p.is_financial:
        reasons.append("金融业不适用工商企业规则体系")
        pts += 2
    if not prev_found:
        reasons.append("缺少上年同期，同比类规则与多数模型缺失")
        pts += 1
    if not has_bench:
        reasons.append("未取得同业基准，缺 4 条同业相对规则")
        pts += 1
    elif not industry_known:
        reasons.append("无行业分类（多为已退市），同业规则按全市场分位计算")
        pts += 1
    if history_years < 3:
        reasons.append(f"可用年报仅 {history_years} 期，趋势判断不稳")
        pts += 1

    level = "高" if pts == 0 else ("中" if pts <= 2 else "低")
    return level, reasons


def _band(score: float):
    for threshold, label, color, meaning in config.RISK_BANDS:
        if score >= threshold:
            return label, color, meaning
    return config.RISK_BANDS[-1][1:]


def data_completeness(p: YearPanel) -> float:
    """关键科目覆盖率，用于给结论标注可信度。缺科目越多，分数越应打折看待。"""
    critical = [
        "total_assets", "total_liab", "total_equity", "revenue", "cost",
        "net_profit", "cfo", "ar", "inventory", "current_assets", "current_liab",
    ]
    present = sum(1 for k in critical if p[k] is not None)
    return present / len(critical)


def score_year(ps: list[YearPanel], i: int, bench: IndustryBench | None = None,
               exclude: set[str] | None = None) -> ScanResult:
    cur = ps[i]
    prev = ps[i - 1] if i > 0 else None

    # ---- 第一层：学术模型
    if prev is not None:
        models = run_all_models(cur, prev)
    else:
        from .models import altman_z, sloan_accrual
        models = [altman_z(cur), sloan_accrual(cur)]
    model_pts = sum(MODEL_POINTS.get(m.verdict, 0.0) for m in models)
    model_pts = min(model_pts, config.LAYER_CAPS["model"])

    # ---- 第二层：结构规则（绝对阈值 + 同业相对）
    hits = evaluate(ps, i)
    if bench is not None and bench.loaded:
        hits = hits + evaluate_industry(cur, prev, bench)
    if exclude:
        # 用于"同规则集"对比：某些规则依赖某数据源没有的字段（如审计意见、扣非净利润），
        # 两侧一起剔除，避免把"字段缺失"误读成"造假痕迹变少"。
        hits = [h for h in hits if h.rule_id not in exclude]
    struct_hits = [h for h in hits if h.layer == "structure"]
    artic_hits = [h for h in hits if h.layer == "articulation"]
    struct_pts = min(sum(h.weight for h in struct_hits), config.LAYER_CAPS["structure"])
    artic_pts = min(sum(h.weight for h in artic_hits), config.LAYER_CAPS["articulation"])

    notes: list[str] = []

    # 重大资产重组会让资产规模一年内剧变，此时应收账款、存货等结构占比的跨期比较失去意义。
    # 不做静默修正，而是明确折扣并在报告中说明，保证结论可复核。
    restructuring = False
    discount = 1.0
    if prev is not None:
        ta_g = M.growth(cur["total_assets"], prev["total_assets"])
        if ta_g is not None and abs(ta_g) > 0.30:
            restructuring = True
            discount = 0.6
            struct_pts *= discount
            notes.append(
                f"总资产同比 {ta_g:+.1%}，年内大概率发生重大资产重组/并购或大额减值，"
                "结构类规则的跨期比较已按 6 折处理"
            )

    total = round(model_pts + struct_pts + artic_pts, 1)
    total = max(0.0, min(100.0, total))
    level, color, meaning = _band(total)

    cat: dict[str, float] = {}
    for h in hits:
        cat[h.category] = cat.get(h.category, 0.0) + h.weight

    comp = data_completeness(cur)
    has_bench = bool(bench is not None and bench.loaded and bench.median(None, "gross_margin") is not None)
    ind_known = bool(has_bench and bench.industry(cur.code))
    confidence, conf_reasons = assess_confidence(cur, prev is not None, comp, has_bench, len(ps), ind_known)
    if has_bench and not ind_known:
        notes.append("该股票不在当期全 A 横截面中（多为已退市），同业规则改用全市场分位")
    if comp < 0.8:
        notes.append(f"关键科目覆盖率仅 {comp:.0%}，部分指标无法计算，结论置信度下调")
    if cur.is_financial:
        notes.append("金融业报表科目结构与工商企业差异较大，本引擎的规则体系不适用，结果仅供参考")
    if prev is None:
        notes.append("缺少上年同期数据，依赖同比的规则与模型已跳过")
    imputed = [k for m in models for k in m.imputed]
    if imputed:
        notes.append("以下模型变量因缺数据按中性值填补：" + "、".join(sorted(set(imputed))))

    # 模型分歧提示：应收/存货接近 0 的公司（如高端白酒）会让 Beneish 的比值类指数失真，
    # 出现"单模型异常但整体低分"的情况。这类分歧必须显式说明，而不是让读者自己猜。
    verdicts = {m.verdict for m in models}
    if total < 20 and "异常" in verdicts and "正常" in verdicts:
        notes.append(
            "模型判定存在分歧：部分模型报异常而总分偏低，通常源于科目余额极小导致比值类指数不稳定"
            "（例如应收账款接近 0 时 DSRI 会被放大）。请展开上方模型分项阅读，不要只看判定标签。"
        )

    return ScanResult(
        code=cur.code, name=cur.name or cur.code, year=cur.year,
        score=total, level=level, color=color, meaning=meaning,
        model_results=models, rule_hits=hits,
        layer_scores={"model": round(model_pts, 1), "structure": round(struct_pts, 1),
                      "articulation": round(artic_pts, 1)},
        category_scores={k: round(v, 1) for k, v in cat.items()},
        data_completeness=round(comp, 3), notes=notes, is_fin=cur.is_financial,
        industry=bench.industry(cur.code) if bench and bench.loaded else None,
        industry_peers=bench.peers(bench.industry(cur.code) or "") if bench and bench.loaded else 0,
        confidence=confidence, confidence_reasons=conf_reasons,
        struct_discount=discount, history_years=len(ps),
    )


def scan_series(ps: list[YearPanel], years: list[int] | None = None,
                bench: IndustryBench | None = None) -> list[ScanResult]:
    """对连续年度逐一扫描。"""
    out = []
    for i, p in enumerate(ps):
        if years and p.year not in years:
            continue
        out.append(score_year(ps, i, bench))
    return out
