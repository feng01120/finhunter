# -*- coding: utf-8 -*-
"""性能基线：每个命令单独起一个进程跑，量的是用户真实等待的墙钟时间。

为什么不用同一进程内连跑：那样后一个命令会蹭到前一个留下的内存缓存
（行业基准、公告分类、JSON 解析），数字好看但不可复现。这里一个命令一个进程，
冷热状态写清楚，才谈得上"快了 10 倍"这种话。

用法：
    python tools/bench.py                # 默认每条命令跑 2 次，取最后一次（C 系列）
    python tools/bench.py --repeat 3     # 多跑几次取中位数
    python tools/bench.py --json         # 机器可读
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "reports")

CASES: list[tuple[str, list[str]]] = [
    ("scan 康美2017", ["scan", "600518", "--year", "2017", "--out", OUT]),
    ("trend 康美(12年)", ["trend", "600518", "--out", OUT]),
    ("batch 8家", ["batch", "--file", os.path.join(OUT, "batch_scan.csv"), "--out", OUT]),
    ("backtest 全量", ["backtest", "--out", OUT]),
    ("joint", ["joint", "--out", OUT]),
    ("misses", ["misses", "--out", OUT]),
    ("stability", ["stability", "--source", os.path.join(OUT, "joint.json"), "--out", OUT]),
    ("dossier 康美", ["dossier", "600518", "--out", OUT]),
    ("signals audit", ["signals", "audit", "--out", OUT]),
    ("signals sweep", ["signals", "sweep", "--out", OUT]),
    ("report --fast", ["report", "--fast", "--out", OUT]),
]

# report 里带了自检：开发期间工作区有未提交改动会以 1 退出，那是正常的
OK_CODES = {"report --fast": (0, 1)}


def run_once(argv: list[str], ok: tuple[int, ...] = (0,)) -> float:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    t0 = time.perf_counter()
    proc = subprocess.run([sys.executable, "-m", "finhunter", *argv], cwd=ROOT,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    dt = time.perf_counter() - t0
    if proc.returncode not in ok:
        raise SystemExit(f"命令失败（退出码 {proc.returncode}）：{' '.join(argv)}")
    return dt


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按命令量墙钟时间")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only", help="只跑名字里含该关键词的用例")
    args = ap.parse_args(argv)

    rows = []
    for label, cmd in CASES:
        if args.only and args.only not in label:
            continue
        ok = OK_CODES.get(label, (0,))
        times = [run_once(cmd, ok) for _ in range(max(1, args.repeat))]
        rows.append({"case": label, "median": round(statistics.median(times), 2),
                     "min": round(min(times), 2), "runs": len(times)})

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    print(f"{'命令':<20}{'中位(s)':>9}{'最快(s)':>9}{'次数':>6}")
    for r in rows:
        print(f"{r['case']:<20}{r['median']:>9.2f}{r['min']:>9.2f}{r['runs']:>6}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
