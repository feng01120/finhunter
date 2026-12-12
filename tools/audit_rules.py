"""离线诊断脚本：不联网，直接用缓存跑一遍回测并输出规则审计表。

    python tools/audit_rules.py [--year-limit N]

用途：找出"主要命中规范公司"的红旗规则——那通常意味着阈值在描述正常经营形态，
而不是舞弊特征。输出按精确率升序，最可疑的排在最前面。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finhunter import stats  # noqa: E402
from finhunter.backtest import run_backtest  # noqa: E402
from finhunter.datafeed import DataFeed  # noqa: E402


def main() -> int:
    feed = DataFeed(cache_dir="data/cache", use_cache=True)
    recs = run_backtest(feed, use_bench=True)
    rows = stats.rule_audit(recs)
    print(f"{'规则':<8}{'权重':>5}{'造假':>5}{'规范':>5}{'精确率':>8}  误伤的规范样本")
    for r in rows:
        p = "—" if r["precision"] is None else f"{r['precision']:.0%}"
        ex = "、".join(r["clean_examples"])
        flag = "  ← 复核" if (r["precision"] is not None and r["precision"] < 0.5 and r["total"] >= 3) else ""
        print(f"{r['id']:<8}{r['weight']:>5.0f}{r['fraud']:>5}{r['clean']:>5}{p:>8}  {ex}{flag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
