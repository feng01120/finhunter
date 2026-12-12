"""CASH04 阈值扫描：货币资金收益率这条线，1.0% 是不是太低？

CASH04 的经济逻辑很硬——借贵钱、存贱钱。但"贱"的临界值原来定在 1.0%，
没有经过检验。这个脚本把 6 档阈值 × 2 组护栏在 73 个样本年度上扫一遍，
看命中与误伤怎么变。

结论（写进 docs/METHODOLOGY.md 3.5）：阈值放宽到 1.2% 会在样本内多抓
康得新 2017、2018 两个年度、规范样本零误伤；但增量只来自同一家公司，
属于"对着一个案例调参"，因此**不改默认值**，只把扫描结果留档。

用法：python tools/cash_yield_sweep.py
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from finhunter import config, metrics as M  # noqa: E402
from finhunter.datafeed import DataFeed  # noqa: E402
from finhunter.normalize import build_panels  # noqa: E402


def collect(feed):
    rows = []
    for tag, cases in (("fraud", config.FRAUD_CASES), ("clean", config.CLEAN_CASES)):
        for code, name, years in [(c[0], c[1], c[2]) for c in cases]:
            panels = build_panels(code, feed.annual(code))
            idx = {p.year: i for i, p in enumerate(panels)}
            for y in years:
                i = idx.get(y)
                if i is None:
                    continue
                p, prev = panels[i], panels[i - 1] if i else None
                cash, ii, ta = p["cash"], p["interest_income"], p["total_assets"]
                debt = M.interest_bearing_debt(p) or 0.0
                if None in (cash, ii, ta) or ta <= 0 or cash <= 0:
                    continue
                avg = cash if prev is None or prev["cash"] is None else (cash + prev["cash"]) / 2
                if not avg:
                    continue
                rows.append({"tag": tag, "name": name, "year": y,
                             "yield": ii / avg, "cash": cash / ta, "debt": debt / ta})
    return rows


def main() -> int:
    feed = DataFeed(cache_dir=os.path.join(ROOT, "data", "cache"), use_cache=True)
    rows = collect(feed)
    print(f"样本 {len(rows)} 个公司年度（造假 + 规范）\n")
    print("阈值   护栏(现金/总资产, 有息负债/总资产)   造假命中   规范误伤   命中明细")
    for thr in (0.010, 0.011, 0.012, 0.013, 0.015, 0.020):
        for cm, dm in ((0.15, 0.10), (0.25, 0.20)):
            f = [r for r in rows if r["tag"] == "fraud" and r["yield"] < thr
                 and r["cash"] > cm and r["debt"] > dm]
            c = [r for r in rows if r["tag"] == "clean" and r["yield"] < thr
                 and r["cash"] > cm and r["debt"] > dm]
            detail = "、".join(f"{r['name']}{r['year']}" for r in f + c) or "—"
            print(f"{thr:.3f}  ({cm:.2f}, {dm:.2f})                     "
                  f"{len(f):>2}        {len(c):>2}       {detail}")
    print("\n当前默认：阈值 0.010，护栏 (0.15, 0.10)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
