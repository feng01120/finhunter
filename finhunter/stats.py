"""统计工具：把回测从"一个 AUC 数字"升级为带不确定性的结论。

为什么需要这个
--------------
73 个公司年度、22 个正样本，AUC 差 0.02 很可能只是抽样噪声。只报点估计会
诱导读者过度解读；这里用 bootstrap 给出置信区间，用 PR 曲线说明高精度区间
的可用性，再用消融实验回答"哪条规则真在起作用"。

所有函数都是纯函数、可设定随机种子，保证同一份回测数据得到同一份结论。
"""

from __future__ import annotations

import math
import random

from . import config
from .engine import ScanResult


def _auc_scores(pos: list[float], neg: list[float]) -> float:
    if not pos or not neg:
        return float("nan")
    wins = 0.0
    for p in pos:
        for n in neg:
            if p > n:
                wins += 1.0
            elif p == n:
                wins += 0.5
    return wins / (len(pos) * len(neg))


def bootstrap_auc(pos: list[float], neg: list[float], n: int = 2000,
                  seed: int = 42, alpha: float = 0.05) -> dict:
    """对正负样本分别有放回重采样，给出 AUC 的百分位置信区间。

    注意：这是对"已有样本"的不确定性刻画，不是对未来样本的泛化保证。
    """
    if not pos or not neg:
        return {"auc": float("nan"), "lo": float("nan"), "hi": float("nan"), "n": n}
    rng = random.Random(seed)
    vals: list[float] = []
    for _ in range(n):
        p = [rng.choice(pos) for _ in pos]
        q = [rng.choice(neg) for _ in neg]
        vals.append(_auc_scores(p, q))
    vals.sort()
    lo = vals[max(0, int(math.floor(alpha / 2 * n)) - 1)]
    hi = vals[min(n - 1, int(math.ceil((1 - alpha / 2) * n)) - 1)]
    return {"auc": round(_auc_scores(pos, neg), 4), "lo": round(lo, 4),
            "hi": round(hi, 4), "n": n, "seed": seed}


def pr_curve(pos: list[float], neg: list[float]) -> list[dict]:
    """每个出现过的分数作为阈值时的精确率/召回率。

    在高精度区间（误报为 0）能捞回多少造假样本，是尽调工具最实用的指标——
    没人愿意为了一条线索翻 60 家公司。
    """
    if not pos or not neg:
        return []
    points = []
    for t in sorted({round(s, 1) for s in pos + neg}, reverse=True):
        tp = sum(1 for p in pos if p >= t)
        fp = sum(1 for n in neg if n >= t)
        if tp == 0:
            continue
        points.append({
            "threshold": t,
            "precision": round(tp / (tp + fp), 4),
            "recall": round(tp / len(pos), 4),
            "tp": tp, "fp": fp,
        })
    return points


def rule_audit(records: list) -> list[dict]:
    """逐条规则的"打击精度"审计：它在造假样本里命中几次，在规范样本里又误伤几次。

    一条规则如果主要命中规范公司，说明它的阈值描述的不是舞弊特征，
    而是某种正常经营形态（例如零售的负营运资金、票据结算导致的低收现比）。
    这类规则要么加护栏，要么降权，不能靠"看着像"留在体系里。
    """
    usable = [r for r in records if getattr(r, "res", None) is not None and r.score >= 0]
    stats: dict[str, dict] = {}
    for r in usable:
        for h in r.res.rule_hits:
            s = stats.setdefault(h.rule_id, {
                "id": h.rule_id, "name": h.name, "category": h.category,
                "weight": h.weight, "fraud": 0, "clean": 0, "clean_examples": [],
            })
            if r.is_fraud:
                s["fraud"] += 1
            else:
                s["clean"] += 1
                if len(s["clean_examples"]) < 3:
                    s["clean_examples"].append(f"{r.name}{r.year}")
    rows = list(stats.values())
    for s in rows:
        total = s["fraud"] + s["clean"]
        s["precision"] = round(s["fraud"] / total, 3) if total else None
        s["total"] = total
    rows.sort(key=lambda x: ((x["precision"] if x["precision"] is not None else 1), -x["total"]))
    return rows


def lift_table(records: list, edges: list[int] | None = None) -> list[dict]:
    """按分数分箱统计造假占比，用来检查"分数越高、造假比例越高"是否单调。

    AUC 只关心排序，不关心分数是否可解读。分箱表回答的是另一个问题：
    说"75 分"时，这个分数段里历史上真有问题的比例是多少？如果某一段的造假
    比例反而低于更低的段，说明权重堆叠出了非线性，分级阈值应重新核对。
    """
    edges = edges or [0, 10, 20, 30, 40, 50, 60, 101]
    usable = [r for r in records if getattr(r, "score", -1) >= 0]
    rows = []
    for lo, hi in zip(edges, edges[1:]):
        bucket = [r for r in usable if lo <= r.score < hi]
        if not bucket:
            continue
        fraud = sum(1 for r in bucket if r.is_fraud)
        rows.append({
            "band": f"{lo}–{hi - 1}" if hi <= 100 else f"{lo}+",
            "n": len(bucket),
            "fraud": fraud,
            "rate": round(fraud / len(bucket), 3),
        })
    return rows


def threshold_stability(pos: list[float], neg: list[float], n: int = 1000, seed: int = 42,
                        lo: float = 20.0, hi: float = 45.0, step: float = 0.5) -> dict:
    """阈值到底该定在哪？重采样看它的波动范围。

    对正负样本各有放回重采样，在每一份重采样里找使 Youden J（召回 − 误报）最大的阈值，
    得到一个阈值的经验分布。如果这个分布很宽，说明"最优阈值"只是这 73 个样本的产物，
    把分级线钉死在某一个数上没有意义；如果分布集中在 32–36，那么 32 这个取法就有据可依。
    """
    if not pos or not neg:
        return {"n": 0}
    rng = random.Random(seed)
    grid = [round(lo + i * step, 1) for i in range(int((hi - lo) / step) + 1)]
    best: list[float] = []
    for _ in range(n):
        p = [rng.choice(pos) for _ in pos]
        q = [rng.choice(neg) for _ in neg]
        top_t, top_j = grid[0], -2.0
        for t in grid:
            tpr = sum(1 for s in p if s >= t) / len(p)
            fpr = sum(1 for s in q if s >= t) / len(q)
            j = tpr - fpr
            if j > top_j:
                top_t, top_j = t, j
        best.append(top_t)
    best.sort()
    return {
        "n": n,
        "median": best[len(best) // 2],
        "p05": best[int(0.05 * n)],
        "p95": best[min(n - 1, int(0.95 * n))],
        "share_30_36": round(sum(1 for t in best if 30 <= t <= 36) / n, 3),
    }


def weight_sensitivity(records: list, n: int = 300, sigma: float = 0.3, seed: int = 42) -> dict:
    """权重是不是拍出来的？把每条规则的权重随机上下浮动，看 AUC 会不会塌。

    每轮给每条规则抽一个 lognormal 乘数（中位数 1，几何标准差 sigma），按引擎同样的
    封顶与折扣逻辑重算分数，再算 AUC。如果 90% 区间很窄，说明结论不依赖具体权重；
    如果很宽，说明这套分数对权重选择敏感，应当明说。
    """
    usable = [r for r in records if getattr(r, "res", None) is not None and r.score >= 0]
    if not usable:
        return {"n": 0}
    pos = [r for r in usable if r.is_fraud]
    neg = [r for r in usable if not r.is_fraud]
    if not pos or not neg:
        return {"n": 0}
    rng = random.Random(seed)
    base = _auc_scores([r.score for r in pos], [r.score for r in neg])
    vals = []
    for _ in range(n):
        factor: dict[str, float] = {}
        p_scores, n_scores = [], []
        for r in usable:
            struct_raw = 0.0
            artic_raw = 0.0
            for h in r.res.rule_hits:
                if h.rule_id not in factor:
                    factor[h.rule_id] = math.exp(rng.gauss(0.0, sigma))
                w = h.weight * factor[h.rule_id]
                if h.layer == "structure":
                    struct_raw += w
                else:
                    artic_raw += w
            total = (r.res.layer_scores.get("model", 0.0)
                     + min(struct_raw, config.LAYER_CAPS["structure"]) * r.res.struct_discount
                     + min(artic_raw, config.LAYER_CAPS["articulation"]))
            total = max(0.0, min(100.0, total))
            (p_scores if r.is_fraud else n_scores).append(total)
        vals.append(_auc_scores(p_scores, n_scores))
    vals.sort()
    return {
        "n": n,
        "sigma": sigma,
        "base": round(base, 4),
        "median": round(vals[len(vals) // 2], 4),
        "p05": round(vals[int(0.05 * n)], 4),
        "p95": round(vals[min(n - 1, int(0.95 * n))], 4),
        "worst": round(vals[0], 4),
    }


def layer_auc(records: list) -> list[dict]:
    """三层各自单独使用时，排序能力有多少。

    这是一个"自己拆自己台"的检验：如果某一层单独就够用，另外两层就只是
    增加解释负担。结果（本项目实测）：模型层 0.842、结构层 0.924、
    勾稽层 0.705；结构+勾稽 0.956，与完整分数 0.956 几乎相同。
    也就是说模型层在区分力上几乎没有增量，它的价值在"独立证据"与对外沟通。
    """
    usable = [r for r in records
              if getattr(r, "res", None) is not None and r.score >= 0]
    pos = [r for r in usable if r.is_fraud]
    neg = [r for r in usable if not r.is_fraud]
    if not pos or not neg:
        return []

    def _auc(fn) -> float:
        return _auc_scores([fn(r) for r in pos], [fn(r) for r in neg])

    layers = {
        "完整分数": lambda r: r.score,
        "仅模型层": lambda r: r.res.layer_scores.get("model", 0.0),
        "仅结构层": lambda r: r.res.layer_scores.get("structure", 0.0),
        "仅勾稽层": lambda r: r.res.layer_scores.get("articulation", 0.0),
        "结构 + 勾稽": lambda r: (r.res.layer_scores.get("structure", 0.0)
                                + r.res.layer_scores.get("articulation", 0.0)),
    }
    rows = [{"name": k, "auc": round(_auc(fn), 4)} for k, fn in layers.items()]
    full = rows[0]["auc"]
    for row in rows[1:]:
        row["delta"] = round(full - row["auc"], 4)
    return rows


def ablated_score(res: ScanResult, exclude: set[str]) -> float:
    """在已有命中集合上重算总分，用于消融实验。

    公式与 engine.score_year 完全一致：结构层先封顶 40 再乘重组折扣，
    勾稽层封顶 20，模型层不受规则消融影响。因此结果与"真跑一遍"等价，
    不需要重新取数或重算规则。
    """
    struct_raw = sum(h.weight for h in res.rule_hits
                     if h.layer == "structure" and h.rule_id not in exclude)
    artic_raw = sum(h.weight for h in res.rule_hits
                    if h.layer == "articulation" and h.rule_id not in exclude)
    struct = min(struct_raw, config.LAYER_CAPS["structure"]) * res.struct_discount
    artic = min(artic_raw, config.LAYER_CAPS["articulation"])
    total = res.layer_scores.get("model", 0.0) + struct + artic
    return round(max(0.0, min(100.0, total)), 1)


def ablation(records: list, level: str = "rule", min_hits: int = 2) -> list[dict]:
    """逐条规则 / 逐类别剔除，观察 AUC 与召回的变化。

    records 需带 `.res`（ScanResult）与 `.is_fraud`。返回按 ΔAUC 降序排列，
    ΔAUC 越大说明这条规则越在承担区分力；ΔAUC 为负说明它可能在制造噪声。
    """
    usable = [r for r in records if getattr(r, "res", None) is not None and r.score >= 0]
    pos = [r for r in usable if r.is_fraud]
    neg = [r for r in usable if not r.is_fraud]
    if not pos or not neg:
        return []

    base_scores = {id(r): r.score for r in usable}
    base_auc = _auc_scores([base_scores[id(r)] for r in pos],
                           [base_scores[id(r)] for r in neg])

    key = (lambda h: h.rule_id) if level == "rule" else (lambda h: h.category)
    universe: dict[str, int] = {}
    for r in pos:
        for h in r.res.rule_hits:
            universe[key(h)] = universe.get(key(h), 0) + 1

    rows = []
    for name, hits_cnt in universe.items():
        if hits_cnt < min_hits:
            continue
        p_scores, n_scores = [], []
        for r in usable:
            excl = {h.rule_id for h in r.res.rule_hits if key(h) == name}
            p_scores.append(ablated_score(r.res, excl))
            n_scores.append(ablated_score(r.res, excl))
        pos_s = [s for s, r in zip(p_scores, usable) if r.is_fraud]
        neg_s = [s for s, r in zip(n_scores, usable) if not r.is_fraud]
        a = _auc_scores(pos_s, neg_s)
        rec30 = sum(1 for s in pos_s if s >= 30) / len(pos_s)
        rec40 = sum(1 for s in pos_s if s >= 40) / len(pos_s)
        rows.append({
            "name": name,
            "hits_in_fraud": hits_cnt,
            "auc_without": round(a, 4) if a == a else None,
            "delta_auc": round(base_auc - a, 4) if a == a else None,
            "recall30_without": round(rec30, 4),
            "recall40_without": round(rec40, 4),
        })
    rows.sort(key=lambda x: -(x["delta_auc"] if x["delta_auc"] is not None else -9))
    return rows
