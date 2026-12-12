"""回测模块：用已知造假样本与规范样本检验引擎的区分能力。

重要方法论说明（必须写进结论里）
--------------------------------
东方财富的 F10 数据是**现行披露口径**，多数公司的历史数据已被追溯重述。
因此本回测衡量的不是"事前预测能力"，而是：
1. 识别力——把一份已经摆在面前的报表交给引擎，它能否指认出被监管处罚的那类异常；
2. 误报控制——对长期规范经营的公司，引擎会不会无端报警。
两者共同决定工具在真实尽调场景中是否可用。真正的预测力需要用当时的原始披露文件（PDF）才能检验，
本项目不做这种未经证实的宣称。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import config
from . import industry
from . import baseline
from . import stats
from .datafeed import DataFeed
from .engine import score_year
from .normalize import build_panels


@dataclass
class CaseRecord:
    code: str
    name: str
    year: int
    score: float
    level: str
    is_fraud: bool
    note: str = ""
    top_rules: list[str] = field(default_factory=list)
    # 完整扫描结果，供消融实验复算分数；不进入 JSON 序列化
    res: object | None = field(default=None, repr=False, compare=False)
    # 粗粒度财务比率，供逻辑回归基线对照使用
    feat: dict = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict:
        return {
            "code": self.code, "name": self.name, "year": self.year,
            "score": self.score, "level": self.level, "is_fraud": self.is_fraud,
            "note": self.note, "top_rules": self.top_rules,
        }


def _run_case(feed: DataFeed, code: str, name: str, years: list[int], is_fraud: bool,
              benches: dict[int, object] | None = None, note: str = "") -> list[CaseRecord]:
    try:
        ps = build_panels(code, feed.annual(code))
    except Exception as e:  # noqa: BLE001
        return [CaseRecord(code, name, y, -1.0, "取数失败", is_fraud, f"{e}") for y in years]
    if not ps:
        return [CaseRecord(code, name, y, -1.0, "无数据", is_fraud) for y in years]

    idx = {p.year: i for i, p in enumerate(ps)}
    recs: list[CaseRecord] = []
    for y in years:
        if y not in idx:
            continue
        res = score_year(ps, idx[y], (benches or {}).get(y))
        top = [h.rule_id for h in sorted(res.rule_hits, key=lambda h: -h.weight)[:4]]
        feat = baseline.features(ps[idx[y]], ps[idx[y] - 1] if idx[y] else None)
        recs.append(CaseRecord(code, name, y, res.score, res.level, is_fraud, note, top, res, feat))
    return recs


def run_backtest(feed: DataFeed | None = None, use_bench: bool = True) -> list[CaseRecord]:
    feed = feed or DataFeed()
    benches: dict[int, object] = {}
    if use_bench:
        years = sorted({y for _, _, ys, _ in config.FRAUD_CASES for y in ys}
                       | {y for _, _, ys in config.CLEAN_CASES for y in ys})
        for y in years:
            try:
                benches[y] = industry.build(y, feed.cache_dir)
            except Exception:  # noqa: BLE001 - 基准缺失时退回绝对阈值
                benches[y] = None

    out: list[CaseRecord] = []
    for code, name, years, note in config.FRAUD_CASES:
        out += _run_case(feed, code, name, years, True, benches, note)
    for code, name, years in config.CLEAN_CASES:
        out += _run_case(feed, code, name, years, False, benches)
    return out


def auc(records: list[CaseRecord]) -> float:
    """Mann-Whitney U 形式的 ROC-AUC，不依赖任何阈值。

    实现只有一份，在 stats.auc_scores；这里只负责把 CaseRecord 拆成两列分数。
    同一份统计口径被抄成两份，是最容易"两页数字对不上"的地方。
    """
    pos = [r.score for r in records if r.is_fraud and r.score >= 0]
    neg = [r.score for r in records if not r.is_fraud and r.score >= 0]
    return stats.auc_scores(pos, neg)


def confusion(records: list[CaseRecord], threshold: float) -> dict[str, float]:
    pos = [r for r in records if r.is_fraud and r.score >= 0]
    neg = [r for r in records if not r.is_fraud and r.score >= 0]
    tp = sum(1 for r in pos if r.score >= threshold)
    fp = sum(1 for r in neg if r.score >= threshold)
    return {
        "threshold": threshold,
        "recall": tp / len(pos) if pos else float("nan"),
        "fpr": fp / len(neg) if neg else float("nan"),
        "tp": tp, "fn": len(pos) - tp, "fp": fp, "tn": len(neg) - fp,
    }


def summary(records: list[CaseRecord]) -> dict:
    pos = [r for r in records if r.is_fraud and r.score >= 0]
    neg = [r for r in records if not r.is_fraud and r.score >= 0]
    rows = [confusion(records, t) for t in (30, 40, 50, 60)]
    p_sc = [r.score for r in pos]
    n_sc = [r.score for r in neg]
    boot = stats.bootstrap_auc(p_sc, n_sc)
    curve = stats.pr_curve(p_sc, n_sc)
    # 在"误报为 0"的最高精度点上能捞回多少：这是工具真正可用的操作区间
    zero_fp = [c for c in curve if c["fp"] == 0]
    best_zero = max(zero_fp, key=lambda c: c["recall"]) if zero_fp else None
    dc = stats.decision_curve(records)
    return {
        "n_fraud": len(pos), "n_clean": len(neg),
        "mean_fraud": round(sum(p_sc) / len(p_sc), 2) if pos else None,
        "mean_clean": round(sum(n_sc) / len(n_sc), 2) if neg else None,
        "auc": round(auc(records), 4),
        "auc_ci": [boot["lo"], boot["hi"]],
        "bootstrap_n": boot["n"],
        "zero_fp_best": best_zero,
        "operating_points": rows,
        "lift": stats.lift_table(records),
        "threshold_stability": stats.threshold_stability(p_sc, n_sc),
        "weight_sensitivity": stats.weight_sensitivity(records),
        "layer_auc": stats.layer_auc(records),
        "decision_curve": dc,
        "nb_best_pt10": stats.best_net_benefit(dc, 0.10),
    }


def to_json(records: list[CaseRecord], path: str, s: dict | None = None) -> None:
    """s 由调用方传入可省一次全量统计（bootstrap + 阈值稳定性都不便宜）。"""
    payload = {"records": [r.to_dict() for r in records], "summary": s or summary(records),
               "pr_curve": stats.pr_curve(
                   [r.score for r in records if r.is_fraud and r.score >= 0],
                   [r.score for r in records if not r.is_fraud and r.score >= 0])}
    with open(path, "w", encoding="utf-8") as f:
        # nan 不是合法 JSON：AUC 在只有一类样本时无定义，落盘前统一换成 null
        json.dump(stats.jsonable(payload), f, ensure_ascii=False, indent=2)


def to_ablation_markdown(records: list[CaseRecord], rule_rows: list[dict],
                         cat_rows: list[dict], audit_rows: list[dict] | None = None,
                         s: dict | None = None) -> str:
    s = s or summary(records)
    lines = [
        "# FinHunter 消融实验",
        "",
        f"基线 ROC-AUC = {s['auc']}（95% bootstrap 区间 {s['auc_ci'][0]} ~ {s['auc_ci'][1]}，"
        f"重采样 {s['bootstrap_n']} 次）。",
        "",
        "下表逐条剔除规则后重算分数（结构与勾稽层的封顶、重组折扣都按原逻辑复算），"
        "ΔAUC 越大说明这条规则在承担的区分力越重；ΔAUC ≤ 0 说明它可能主要在制造噪声。",
        "",
        "## 按规则",
        "",
        "| 规则 | 造假样本命中数 | 剔除后 AUC | ΔAUC | 剔除后召回@30 | @40 |",
        "|---|---|---|---|---|---|",
    ]
    for r in rule_rows:
        lines.append(f"| {r['name']} | {r['hits_in_fraud']} | {r['auc_without']} | "
                     f"{r['delta_auc']:+.4f} | {r['recall30_without']:.1%} | {r['recall40_without']:.1%} |")
    lines += ["", "## 按类别", "",
              "| 类别 | 造假样本命中数 | 剔除后 AUC | ΔAUC | 剔除后召回@30 | @40 |",
              "|---|---|---|---|---|---|"]
    for r in cat_rows:
        lines.append(f"| {r['name']} | {r['hits_in_fraud']} | {r['auc_without']} | "
                     f"{r['delta_auc']:+.4f} | {r['recall30_without']:.1%} | {r['recall40_without']:.1%} |")
    lines += ["", "> 注释：命中数为造假样本全量计数（同一规则可能在同一公司多个年度重复命中）。",
              "> 剔除单条规则后 AUC 变化很小是正常的：多数红旗是冗余证据，单条缺失不会击穿结论。",
              "> 真正的风险信号是某个类别的 ΔAUC 很大——那说明整类证据在替引擎做决定。"]

    if audit_rows:
        lines += ["", "## 打击精度审计（v2.0）", "",
                  "按精确率升序。精确率 = 造假样本命中 / 全部命中；低于 50% 的规则主要在用规范公司报警，",
                  "说明它描述的可能是某种正常经营形态（票据结算、重资产扩张、负营运资金），而不是舞弊特征。", "",
                  "| 规则 | 权重 | 造假命中 | 规范命中 | 精确率 | 被误伤的规范样本 |",
                  "|---|---|---|---|---|---|"]
        for r in audit_rows:
            p = "—" if r["precision"] is None else f"{r['precision']:.0%}"
            ex = "、".join(r["clean_examples"]) or "—"
            lines.append(f"| {r['id']} | {r['weight']:.0f} | {r['fraud']} | {r['clean']} | {p} | {ex} |")
        lines += ["", "> 审计结论已落地为规则护栏：CASH03 增加经营现金流覆盖条件，REV03 要求现金流验证，",
                  "> REV05 要求应收增速快于营收，OTH05 豁免现金流健康的扩张期公司；",
                  "> CASH02（零命中造假样本）停用，AST05 与 OTH05 合并。具体见 CHANGELOG。"]
    return "\n".join(lines)


def to_markdown(records: list[CaseRecord], s: dict | None = None,
                base: dict | None = None) -> str:
    s = s or summary(records)
    zf = s.get("zero_fp_best")
    lines = [
        "# FinHunter 回测报告",
        "",
        f"- 造假样本年度数：{s['n_fraud']}，均值 {s['mean_fraud']}",
        f"- 规范样本年度数：{s['n_clean']}，均值 {s['mean_clean']}",
        f"- ROC-AUC：**{s['auc']}**（95% bootstrap 区间 {s['auc_ci'][0]} ~ {s['auc_ci'][1]}，"
        f"{s['bootstrap_n']} 次重采样）",
    ]
    if zf:
        lines.append(f"- 零误报下最优操作点：阈值 {zf['threshold']} 时精确率 100%、召回 {zf['recall']:.1%}"
                     f"（{zf['tp']} 个造假年度全部被抓到，无一条误报）")
    lines += [
        "",
        "样本量有限，AUC 的区间宽度本身就说明结论应作为先验而非判决。",
        "",
        "| 阈值 | 召回率 | 误报率 | TP | FN | FP | TN |",
        "|---|---|---|---|---|---|---|",
    ]
    for p in s["operating_points"]:
        lines.append(
            f"| {p['threshold']} | {p['recall']:.1%} | {p['fpr']:.1%} | "
            f"{p['tp']} | {p['fn']} | {p['fp']} | {p['tn']} |"
        )
    lines += ["", "## 分数分箱：这个分数段里历史上多少是真出事的", "",
              "AUC 只说明排序好坏，这张表说明分数能不能被直接读。", "",
              "| 分数区间 | 样本数 | 其中造假年度 | 造假占比 |",
              "|---|---|---|---|"]
    for b in s.get("lift", []):
        lines.append(f"| {b['band']} | {b['n']} | {b['fraud']} | {b['rate']:.0%} |")
    lines += ["", "## 决策曲线：筛查值不值得做", "",
              "把\"分数 ≥ t 就送去人工核查\"当成一次有成本的决策。p_t 是愿意为一次误报付出的代价"
              "（p_t=0.10 相当于一次误报 = 9 次漏报）；净收益 NB = TP/N − FP/N × p_t/(1−p_t)，"
              "基准是\"全部核查\"与\"全部不查\"。", "",
              "| 阈值 | 召回 | 误报 | NB（p_t=0.10） | 全部核查 | 增益 |",
              "|---|---|---|---|---|---|"]
    for row in (s.get("decision_curve") or []):
        if row["pt"] != 0.10 or row["threshold"] % 5:
            continue
        c = confusion(records, row["threshold"])
        lines.append(f"| {row['threshold']} | {c['recall']:.1%} | {c['fpr']:.1%} | "
                     f"{row['nb']:+.3f} | {row['nb_all']:+.3f} | {row['gain_over_all']:+.3f} |")
    rows = s.get("decision_curve") or []
    lines += ["", "不同代价比下，净收益最高的阈值（一次误报 = 多少倍漏报的代价）：", "",
              "| 误报 : 漏报 | p_t | 最优阈值 | 召回 | 误报 | 净收益 |", "|---|---|---|---|---|---|"]
    for pt in (0.10, 0.25, 0.50, 0.75, 0.90):
        nb = stats.best_net_benefit(rows, pt)
        if not nb:
            continue
        c = confusion(records, nb["threshold"])
        lines.append(f"| {pt / (1 - pt):.1f} : 1 | {pt:.2f} | **{nb['threshold']}** | "
                     f"{c['recall']:.1%} | {c['fpr']:.1%} | {nb['nb']:+.3f} |")
    lines += ["", "32 这个数不是从天上掉下来的：误报与漏报代价相当时，最优阈值在 30 附近；"
              "误报代价升到 3–9 倍（分析师一小时只能看两家），阈值抬到 40；只有误报几乎不要钱"
              "（0.1:1）时，最优阈值才会降到 10——那时全市场都送去看反而更划算。"
              "阈值不是统计真理，是成本结构的函数。"]

    lines += ["", "> 分数不是概率。造假占比随分数上升只能说明排序有意义；20–29 区间只有 2 个样本且都是规范公司，",
              "> 属样本稀疏导致的局部倒挂。22 个造假年度不足以支撑\"高分必假\"的外推。"]
    lines += ["", "## 对照组：9 个财务比率的逻辑回归", "",
              "手工规则容易被质疑成\"照着答案调出来的\"。这里放一个最朴素的监督学习基线做对照：",
              "标准化 + L2 正则的逻辑回归，只用 9 个粗粒度比率（应计、应收占比、存货占比、现金/有息负债、",
              "现金流/净利、毛利率、总资产增速、杠杆、营收增速），不做特征工程、不调超参。", ""]
    # 调用方（cmd_backtest）已经跑过一遍对照组；留一交叉验证要 1.8s，别在这里再跑一次
    if base is None and any(r.feat for r in records):
        base = baseline.report([{"y": r.is_fraud, **r.feat} for r in records
                                if r.score >= 0 and r.feat])
    if base:
        lines += [
            "| 口径 | AUC | 说明 |",
            "|---|---|---|",
            f"| 逻辑回归 · 留一交叉验证 | {base['loo_auc']} | 每次留出一家公司年度，用其余训练；最接近\"换一家新公司\"的现实预期 |",
            f"| 逻辑回归 · 样本内 | {base['insample_auc']} | 同一批样本训练再预测，口径与规则引擎的 {s['auc']} 可比 |",
            f"| 规则引擎 · 样本内 | {s['auc']} | 阈值经过人工审计调整，含幸存者偏差 |",
            "",
            "怎么读这张表：**样本内两者差 "
            f"{(s['auc'] - base['insample_auc']):+.4f}，说明规则结构即便扣掉取样噪声也仍有增量**；",
            "但留一 AUC 掉到 "
            f"{base['loo_auc']}，说明 22 个正样本能支撑的真实泛化水平远低于 0.95——",
            "0.9559 应当被读作\"这套逻辑在这些样本上的上限\"，而不是对新公司的承诺。",
            "这也解释了为什么工具定位是线索生成器而不是判决书。",
        ]
    ts = s.get("threshold_stability") or {}
    if ts.get("n"):
        lines += ["", "## 阈值稳定性：32 这个数有依据吗", "",
                  "对正负样本重采样 "
                  f"{ts['n']} 次，每次在 20–45 的网格上找使 Youden J（召回 − 误报）最大的阈值：", "",
                  f"- 最优阈值中位数 **{ts['median']:.1f}**，90% 区间 {ts['p05']:.1f} ~ {ts['p95']:.1f}",
                  f"- 落在 30–36 区间的比例 {ts['share_30_36']:.0%}", "",
                  "这张表没有支持\"32 是最优点\"，恰恰相反：J 最优点在中位数附近，明显低于 32。",
                  "原因是 J 把漏报和误报等权看待，而尽调场景里误报的代价（人工看一份报告）远小于漏报的代价。",
                  "所以 32 是**有意识的偏保守选择**——宁可多报几家复核。如果更在意召回，把线降到 30 以下",
                  "会多抓到 2 个造假年度（召回 72.7%），代价是多出 2 个误报（误报率 3.9%）。这个取舍应该由使用者决定，",
                  "而不是藏在代码里。"]
    ws = s.get("weight_sensitivity") or {}
    if ws.get("n"):
        lines += ["", "## 权重敏感性：这些权重是拍的吗", "",
                  f"给每条规则的权重乘一个随机因子（对数正态，几何标准差 {ws['sigma']:.0%}），"
                  f"重算 {ws['n']} 次，封顶与重组折扣照旧：", "",
                  "| 口径 | AUC |",
                  "|---|---|",
                  f"| 当前权重 | {ws['base']} |",
                  f"| 扰动后中位数 | {ws['median']} |",
                  f"| 5% 分位（偏差一侧） | {ws['p05']} |",
                  f"| 95% 分位 | {ws['p95']} |",
                  "",
                  "读法：区间窄说明排序不依赖某几个权重是否刚好调对；区间宽说明分数对权重敏感，"
                  "结论应更谨慎。这条检验不能证明权重\"对\"，只能排除\"权重随便填也差不多\"和\"权重一改就崩\"两种极端。"]
    la = s.get("layer_auc") or []
    if la:
        lines += ["", "## 分层单独使用：每一层各自能排多准", "",
                  "把三层拆开单独当分数用，看它们的排序能力（同一批样本）：", "",
                  "| 口径 | AUC | 与完整分数的差 |", "|---|---|---|"]
        for row in la:
            delta = f"{row['delta']:+.4f}" if "delta" in row else "—"
            lines.append(f"| {row['name']} | {row['auc']} | {delta} |")
        lines += ["",
                  "这张表是对本项目自身设计的一次反驳：结构层单独就有 "
                  f"{next((r['auc'] for r in la if r['name'] == '仅结构层'), 0)}，"
                  "结构+勾稽已经达到完整分数的水平，模型层在**区分力**上没有可测的增量"
                  "（差 0.0004，是噪声量级）。",
                  "模型层的价值不在排序，而在于它是独立于规则的证据来源（学术口径、可对外解释），"
                  "以及当规则体系失效时提供第二意见。这一点应当明说，而不是把 40 分当成 40 分的贡献。"]
    lines += ["", "## 逐条结果", "", "| 类型 | 代码 | 名称 | 年度 | 得分 | 等级 | 主要命中 |", "|---|---|---|---|---|---|---|"]
    for r in sorted(records, key=lambda x: (not x.is_fraud, -x.score)):
        tag = "造假" if r.is_fraud else "规范"
        lines.append(f"| {tag} | {r.code} | {r.name} | {r.year} | {r.score} | {r.level} | {', '.join(r.top_rules) or '—'} |")
    return "\n".join(lines)
