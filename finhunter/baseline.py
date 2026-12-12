"""一个诚实的对照组：逻辑回归基线。

为什么要有它
------------
规则引擎是手工堆出来的，AUC 0.9559 到底算好还是算"我调出来的"？没有对照就说不清。
这里用一个最朴素的监督模型（标准化 + L2 正则的逻辑回归）在同样的样本上做
**留一交叉验证**：每次留出一个公司年度，用其余 72 个训练、预测这一个。

它的意义不是取代规则，而是给一个下限/上限参照：
- 如果规则引擎的 AUC 明显低于基线，说明手工逻辑漏掉了统计上很强的信号；
- 如果两者接近，说明规则没有浪费信息，而且规则还能解释、能溯源——这才是指标之外的价值。

刻意只用 9 个粗粒度财务比率，不做特征工程、不调超参。基线越朴素，对比越诚实。
"""

from __future__ import annotations

import math
from operator import mul

FEATURES = [
    "accrual",        # (净利润 - 经营现金流) / 总资产
    "ar_share",       # 应收账款 / 总资产
    "inv_share",      # 存货 / 总资产
    "cash_to_debt",   # 货币资金 / 有息负债
    "ocf_to_profit",  # 经营现金流 / 净利润
    "gross_margin",   # 毛利率
    "asset_growth",   # 总资产同比
    "leverage",       # 总负债 / 总资产
    "rev_growth",     # 营收同比
]


def _r(x, y):
    if x is None or y in (None, 0):
        return None
    try:
        return x / y
    except ZeroDivisionError:
        return None


def features(cur, prev=None) -> dict[str, float | None]:
    """从年度面板抽 9 个比率。缺失返回 None，由训练集的中位数填补。

    YearPanel 是字典式对象（`p["total_assets"]`），缺失科目为 None 而不是 0——
    这一点很关键：把"没取到"当 0 会让现金/负债比变成无穷大。
    """
    g = lambda k: cur[k] if k in cur.data else None  # noqa: E731
    ta, liab = g("total_assets"), g("total_liab")
    np_, cfo = g("net_profit"), g("cfo")
    debt = sum(v for v in (g("short_loan"), g("long_loan"), g("bond_payable")) if v) or None
    f = {
        "accrual": _r((np_ or 0) - (cfo or 0), ta) if np_ is not None and cfo is not None else None,
        "ar_share": _r(g("ar"), ta),
        "inv_share": _r(g("inventory"), ta),
        "cash_to_debt": _r(g("cash"), debt),
        "ocf_to_profit": _r(cfo, np_),
        "gross_margin": _r((g("revenue") or 0) - (g("cost") or 0), g("revenue"))
        if g("revenue") is not None and g("cost") is not None else None,
        "leverage": _r(liab, ta),
    }
    if prev is not None:
        f["asset_growth"] = _r((ta or 0) - (prev["total_assets"] or 0), prev["total_assets"]) if ta else None
        f["rev_growth"] = _r((g("revenue") or 0) - (prev["revenue"] or 0), prev["revenue"]) \
            if g("revenue") is not None and prev["revenue"] else None
    else:
        f["asset_growth"] = f["rev_growth"] = None
    return f


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _fit(X: list[list[float]], y: list[int], l2: float = 1.0, iters: int = 600,
         lr: float = 0.08) -> tuple[list[float], float]:
    """批量梯度下降拟合 logistic 回归。

    内层按"列"算：先转置一次，之后每次迭代用 `sum(map(mul, errs, col))` 求每个特征的
    梯度。加法的顺序与"逐行累加"完全一致，所以结果逐位相同；区别只是每行不再创建
    一个临时列表——73 个样本 × 600 轮省下 4 万多次分配。
    """
    n, d = len(X), len(X[0])
    cols = list(zip(*X))
    w = [0.0] * d
    b = 0.0
    exp = math.exp
    for _ in range(iters):
        zs = [b + sum(map(mul, w, xi)) for xi in X]
        errs = [1 / (1 + exp(-(-30 if z < -30 else (30 if z > 30 else z)))) - yi
                for z, yi in zip(zs, y)]
        gw = [sum(map(mul, errs, col)) for col in cols]
        gb = sum(errs)
        w = [wj - lr * (gwj / n + l2 * wj / n) for gwj, wj in zip(gw, w)]
        b -= lr * gb / n
    return w, b


def _prepare(rows: list[dict], feats: list[str] | None = None):
    """中位数填补 + 标准化。返回 (X, feats, params)，params 用于把同一变换套到测试行。"""
    feats = feats or FEATURES
    med = {f: _median([r[f] for r in rows if r.get(f) is not None]) for f in feats}
    filled = [[(r.get(f) if r.get(f) is not None else med[f]) for f in feats] for r in rows]
    mu = [sum(row[j] for row in filled) / len(filled) for j in range(len(feats))]
    sd = []
    for j in range(len(feats)):
        vals = [row[j] - mu[j] for row in filled]
        s = math.sqrt(sum(v * v for v in vals) / max(1, len(vals))) or 1.0
        sd.append(s)
    X = [[(row[j] - mu[j]) / sd[j] for j in range(len(feats))] for row in filled]
    return X, feats, {"med": med, "mu": mu, "sd": sd}


def _transform(row: dict, feats: list[str], params: dict) -> list[float]:
    """用训练集的填补值与标准化参数处理一行，绝不使用测试行自己的统计量。"""
    out = []
    for j, f in enumerate(feats):
        v = row.get(f)
        if v is None:
            v = params["med"][f]
        out.append((v - params["mu"][j]) / params["sd"][j])
    return out


def _auc(pos: list[float], neg: list[float]) -> float:
    if not pos or not neg:
        return float("nan")
    wins = 0.0
    for p in pos:
        for n in neg:
            wins += 1.0 if p > n else (0.5 if p == n else 0.0)
    return wins / (len(pos) * len(neg))


def loo_scores(rows: list[dict]) -> list[float]:
    """留一交叉验证：每次留一行，用其余行训练后给这一行打分。

    rows 需含 FEATURES 中的键（可为 None）与 `y`（1=造假）。返回每行的预测概率，
    顺序与 rows 一致。填补与标准化都在每折内部重算，避免信息泄漏。
    """
    out = []
    for i, r in enumerate(rows):
        train = rows[:i] + rows[i + 1:]
        if not train:
            out.append(0.5)
            continue
        feats = [f for f in FEATURES if any(t.get(f) is not None for t in train)]
        Xtr, feats, params = _prepare(train, feats)
        w, b = _fit(Xtr, [int(t["y"]) for t in train])
        z = b + sum(wj * xj for wj, xj in zip(w, _transform(r, feats, params)))
        out.append(1 / (1 + math.exp(-max(-30, min(30, z)))))
    return out


def loo_report(rows: list[dict]) -> dict:
    """返回基线的留一 AUC，并按预测概率给出分位区间的命中情况。"""
    probs = loo_scores(rows)
    pos = [p for p, r in zip(probs, rows) if r["y"]]
    neg = [p for p, r in zip(probs, rows) if not r["y"]]
    return {
        "n": len(rows),
        "auc": round(_auc(pos, neg), 4) if pos and neg else None,
        "mean_fraud_prob": round(sum(pos) / len(pos), 3) if pos else None,
        "mean_clean_prob": round(sum(neg) / len(neg), 3) if neg else None,
        "probs": probs,
    }


def insample_auc(rows: list[dict], l2: float = 1.0) -> float | None:
    """同一批样本上训练再预测（不交叉验证），用来量化"样本内乐观"有多大。

    规则引擎的 AUC 是手工调阈值调出来的，属于样本内数字。要跟基线比，
    必须把基线也放到样本内的口径下；两者的差额才是"规则结构"本身带来的增量，
    而留一 AUC 才是"换一家新公司还灵不灵"的现实预期。
    """
    feats = [f for f in FEATURES if any(r.get(f) is not None for r in rows)]
    X, feats, _ = _prepare(rows, feats)
    w, b = _fit(X, [int(r["y"]) for r in rows], l2=l2)
    probs = [1 / (1 + math.exp(-max(-30, min(30, b + sum(wj * xj for wj, xj in zip(w, xi))))))
             for xi in X]
    pos = [p for p, r in zip(probs, rows) if r["y"]]
    neg = [p for p, r in zip(probs, rows) if not r["y"]]
    return round(_auc(pos, neg), 4) if pos and neg else None


def report(rows: list[dict]) -> dict:
    """两个口径一起给：留一（诚实下限）与样本内（同上限可比）。"""
    loo = loo_report(rows)
    return {
        "n": loo["n"],
        "loo_auc": loo["auc"],
        "insample_auc": insample_auc(rows),
        "mean_fraud_prob": loo["mean_fraud_prob"],
        "mean_clean_prob": loo["mean_clean_prob"],
    }
