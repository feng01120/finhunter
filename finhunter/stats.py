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


def auc_scores(pos: list[float], neg: list[float]) -> float:
    """Mann-Whitney 形式的 ROC-AUC，用秩和算，O((n+m)log(n+m))。

    定义仍是"随机取一个正样本和一个负样本，正样本分数更高的概率"（并列算 0.5），
    只是不再两两比较：把两组合并排序，并列取平均秩，再用
    AUC = (正样本秩和 - n_pos(n_pos+1)/2) / (n_pos * n_neg)。
    这与逐对比较在数学上等值，测 2000 次自助法时快两个数量级。
    """
    n_pos, n_neg = len(pos), len(neg)
    if not n_pos or not n_neg:
        return float("nan")
    order = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg], key=lambda t: t[0])
    # 并列分数取平均秩（1 起），否则并列会被算成"正样本赢了"或"输了"
    ranks = [0.0] * len(order)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and order[j + 1][0] == order[i][0]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[k] = avg
        i = j + 1
    rank_sum = sum(r for r, (_, label) in zip(ranks, order) if label == 1)
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def jsonable(obj):
    """把 nan / inf 换成 None：落盘的必须是合法 JSON。

    AUC 在只有一类样本时无定义，内部用 nan 表示合理（算数时自然传播），
    但 nan 不是合法 JSON，一旦写出去，下游 json.load 直接抛错。
    """
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj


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
        vals.append(auc_scores(p, q))
    vals.sort()
    lo = vals[max(0, int(math.floor(alpha / 2 * n)) - 1)]
    hi = vals[min(n - 1, int(math.ceil((1 - alpha / 2) * n)) - 1)]
    return {"auc": round(auc_scores(pos, neg), 4), "lo": round(lo, 4),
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
    base = auc_scores([r.score for r in pos], [r.score for r in neg])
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
        vals.append(auc_scores(p_scores, n_scores))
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
        return auc_scores([fn(r) for r in pos], [fn(r) for r in neg])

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
    base_auc = auc_scores([base_scores[id(r)] for r in pos],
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
        a = auc_scores(pos_s, neg_s)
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


def _repair_identities(d: dict) -> dict:
    """扰动之后把会计恒等式合回去。

    不做这一步，独立噪声会把"资产 = 负债 + 权益"打破几个百分点，勾稽规则
    （ART01/ART02）就会每次都响——那测的不是敏感性，是自己的扰动 bug。
    修法是：以扰动后的资产、负债为准，倒推权益；再按差额修少数股东权益、
    非流动资产/负债与营业收入/成本的口径关系。
    """
    def _num(k):
        v = d.get(k)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    ta, tl = _num("total_assets"), _num("total_liab")
    if ta is not None and tl is not None and ta > 0 and 0 <= tl <= ta * 1.2:
        d["total_equity"] = ta - tl
        mi = _num("minority_equity") or 0.0
        d["parent_equity"] = d["total_equity"] - mi

    np_ = _num("net_profit")
    pnp = _num("parent_net_profit")
    if np_ is not None and pnp is not None:
        d["minority_interest"] = np_ - pnp
    # 利润表净利润与现金流量表补充资料净利润必须一致，否则 ART02 会被噪声点响
    if np_ is not None and _num("net_profit_cf") is not None:
        d["net_profit_cf"] = np_

    ca, nca = _num("current_assets"), _num("noncurrent_assets")
    if ta and ca is not None and 0 <= ca <= ta:
        d["noncurrent_assets"] = ta - ca
    cl, ncl = _num("current_liab"), _num("noncurrent_liab")
    if tl and cl is not None and 0 <= cl <= tl:
        d["noncurrent_liab"] = tl - cl

    rev, orev = _num("revenue"), _num("oper_revenue")
    if rev and orev is not None and orev > rev:
        d["oper_revenue"] = rev * 0.999
    tc, cost = _num("total_cost"), _num("cost")
    if tc and cost is not None and cost > tc:
        d["cost"] = tc * 0.999
    return d


def mc_stability(panels, idx: int, bench=None, n: int = 300, noise: float = 0.05,
                 seed: int = 42) -> dict:
    """分数对这个公司数字的"小扰动"有多敏感——蒙特卡洛。

    做法：把每个货币科目独立乘上 (1 + u)，u ~ U(-noise, noise)，重算整条评分，
    重复 n 次，看分数分布与等级翻转比例。

    这不是"预测误差"模型，而是一个条件数检查：一个 33 分的结论如果 ±5%
    的数字噪声就有三成概率跌到 32 以下，那它本来就不该被当成"差一点就越线"。
    稳健的高分（如康美 2017 的 75）应当落在窄区间里，否则说明分数是靠几个
    卡在阈值边上的规则撑起来的。

    返回 dict：base, mean, p05, p50, p95, lo, hi, same_band, bands, n, noise
    """
    from . import engine
    from .normalize import YearPanel

    def _perturb(dst_data: dict, rng: random.Random) -> dict:
        out = {}
        for k, v in dst_data.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0:
                out[k] = v * (1.0 + rng.uniform(-noise, noise))
            else:
                out[k] = v
        return _repair_identities(out)

    base_res = engine.score_year(panels, idx, bench)
    base = base_res.score
    rng = random.Random(seed)
    scores: list[float] = []
    band_counts: dict[str, int] = {}
    for _ in range(max(1, n)):
        clone = []
        for p in panels:
            clone.append(YearPanel(year=p.year, code=p.code, name=p.name,
                                   data=_perturb(p.data, rng), opinion=p.opinion,
                                   company_type=p.company_type,
                                   is_financial=p.is_financial))
        res = engine.score_year(clone, idx, bench)
        scores.append(res.score)
        band_counts[res.level] = band_counts.get(res.level, 0) + 1

    scores.sort()

    def _q(q: float) -> float:
        if not scores:
            return base
        pos = (len(scores) - 1) * q
        lo_i, hi_i = int(math.floor(pos)), int(math.ceil(pos))
        return scores[lo_i] + (scores[hi_i] - scores[lo_i]) * (pos - lo_i)

    same = band_counts.get(base_res.level, 0) / len(scores) if scores else 1.0
    return {
        "base": base, "level": base_res.level,
        "mean": sum(scores) / len(scores) if scores else base,
        "p05": _q(0.05), "p50": _q(0.5), "p95": _q(0.95),
        "lo": scores[0] if scores else base, "hi": scores[-1] if scores else base,
        "same_band": same, "bands": band_counts, "n": len(scores), "noise": noise,
    }


def decision_curve(records: list, thresholds: list[int] | None = None) -> list[dict]:
    """决策曲线（net benefit）：把"筛查"当成一次有成本的决策，值不值得做。

    对每个阈值 t，把分数 ≥ t 的公司都送去人工核查：
        NB = TP/N − FP/N × p_t/(1 − p_t)
    p_t 是"愿意为一次误报付出多少代价"的等价阈值概率：p_t=0.1 时，一次误报
    的代价相当于 9 次漏报——分析师一小时能看几家，这个比例由使用者自己定。

    同时给出两条基准线：全部核查（NB = π − (1−π)·p_t/(1−p_t)）与全部不查（NB = 0）。
    只有当规则曲线高于这两条线时，用工具筛才有意义。
    """
    usable = [r for r in records if getattr(r, "score", -1) >= 0]
    pos = [r for r in usable if r.is_fraud]
    neg = [r for r in usable if not r.is_fraud]
    n = len(usable)
    if not pos or not neg:
        return []
    pi = len(pos) / n
    ts = thresholds or list(range(0, 101, 5))
    out = []
    for t in ts:
        tp = sum(1 for r in pos if r.score >= t)
        fp = sum(1 for r in neg if r.score >= t)
        for pt in (0.10, 0.25, 0.50, 0.75, 0.90):
            nb = tp / n - fp / n * (pt / (1 - pt))
            nb_all = pi - (1 - pi) * (pt / (1 - pt))
            out.append({
                "threshold": t, "pt": pt,
                "nb": round(nb, 4), "nb_all": round(nb_all, 4),
                "tp": tp, "fp": fp,
                "gain_over_all": round(nb - nb_all, 4),
            })
    return out


def best_net_benefit(curve: list[dict], pt: float = 0.10) -> dict | None:
    """在某条"误报/漏报"代价比下，净收益最高的阈值。"""
    rows = [r for r in curve if abs(r["pt"] - pt) < 1e-9]
    if not rows:
        return None
    return max(rows, key=lambda r: r["nb"])

def paired_auc_delta(pos_a: list[float], neg_a: list[float],
                     pos_b: list[float], neg_b: list[float],
                     n: int = 2000, seed: int = 42, alpha: float = 0.05) -> dict:
    """两个评分口径的 AUC 差（a − b），按样本配对重采样。

    用途：原报 vs 现报这种"同一批公司、两套报表"的对比。配对重采样保留了
    "同一家公司年度同时出现在两边"的结构，比各自独立 bootstrap 再相减更稳。
    """
    if len(pos_a) != len(pos_b) or len(neg_a) != len(neg_b) or not pos_a or not neg_a:
        return {"delta": float("nan"), "lo": float("nan"), "hi": float("nan"), "n": n,
                "share_a_better": float("nan")}
    rng = random.Random(seed)
    deltas: list[float] = []
    for _ in range(n):
        pi = [rng.randrange(len(pos_a)) for _ in pos_a]
        qi = [rng.randrange(len(neg_a)) for _ in neg_a]
        a = auc_scores([pos_a[i] for i in pi], [neg_a[i] for i in qi])
        b = auc_scores([pos_b[i] for i in pi], [neg_b[i] for i in qi])
        deltas.append(a - b)
    deltas.sort()
    lo = deltas[max(0, int(math.floor(alpha / 2 * n)) - 1)]
    hi = deltas[min(n - 1, int(math.ceil((1 - alpha / 2) * n)) - 1)]
    share = sum(1 for d in deltas if d > 0) / n
    return {"delta": round(auc_scores(pos_a, neg_a) - auc_scores(pos_b, neg_b), 4),
            "lo": round(lo, 4), "hi": round(hi, 4), "n": n, "seed": seed,
            "share_a_better": round(share, 3)}
