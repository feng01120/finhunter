"""一条命令重生成全部示例产物，用来验证整条链路还能跑通。

产物固定在 reports/ 下：
- 600518_2017：康美，高危样例（含 PDF）
- 002450_2018：康得新，非标审计意见样例（含 PDF）
- 600519_2023：茅台，对照组样例（含 PDF）
- batch_scan.csv / batch_scan.html：8 家同年横向对比
- watch.html：关注名单变动（先无基准跑一次建快照，再按完整口径跑一次产生差异）
- backtest.html / backtest.md：回测仪表盘与明细表
- origin.html / origin.md：原报 vs 现报（由 tools/origin_check.py 生成）
- joint.html / joint.md：财报分 × 公告分的双证据联合判断
- index.html：把上面所有页面摆成一张导航面板

用法：python tools/demo.py
需要联网（首次）与本机 Edge/Chrome（PDF）。任何一步失败不影响后续步骤。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "reports")


def run(*args: str, quiet: bool = True) -> int:
    cmd = [sys.executable, "-m", "finhunter", *args]
    print("$ finhunter", " ".join(args))
    kwargs = {"cwd": ROOT}
    if quiet:
        kwargs["stdout"] = subprocess.DEVNULL
    proc = subprocess.run(cmd, **kwargs)  # noqa: S603
    if proc.returncode != 0:
        print(f"  [失败] 退出码 {proc.returncode}")
    return proc.returncode


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    codes = 0
    codes += run("scan", "600518", "--year", "2017", "--out", "reports", "--json", "--pdf", "--stress")
    codes += run("scan", "002450", "--year", "2018", "--out", "reports", "--json", "--pdf")
    codes += run("scan", "600519", "--year", "2023", "--out", "reports", "--json", "--pdf")
    codes += run("batch", "600518", "600519", "002450", "600900", "000651",
                 "600309", "002415", "600585", "--year", "2017", "--out", "reports", "--workers", "4")
    codes += run("trend", "600518", "--out", "reports")
    # 监控示例：先用绝对阈值口径建快照，再按完整口径跑，制造"新增红旗"的差异
    codes += run("--no-bench", "watch", "--file", "watchlist.csv", "--year", "2017",
                 "--state", "reports/watch-demo-state.json", "--out", os.path.join(OUT, "_w0"))
    codes += run("watch", "--file", "watchlist.csv", "--year", "2017", "--announcements",
                 "--state", "reports/watch-demo-state.json", "--out", "reports",
                 "--json", "reports/watch_summary.json")
    shutil.rmtree(os.path.join(OUT, "_w0"), ignore_errors=True)
    codes += run("signals", "audit", "--out", "reports")
    codes += run("signals", "sweep", "--out", "reports")
    codes += run("backtest", "--out", "reports", "--origin")
    codes += run("joint", "--out", "reports")
    codes += run("misses", "--out", "reports")
    codes += run("dossier", "600518", "--out", "reports")
    # 原报口径的全样本对照（AUC、逐案表），由 tools/origin_check.py 生成
    print("$ python tools/origin_check.py")
    proc = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "origin_check.py")],
                          cwd=ROOT, stdout=subprocess.DEVNULL)  # noqa: S603
    if proc.returncode != 0:
        codes += 1
        print("  [失败] origin_check.py")
    codes += run("origin", "002450", "--year", "2017")
    codes += run("index", "--dir", "reports")
    print("\n全部完成" if codes == 0 else f"\n有 {codes} 个步骤失败，见上方输出")
    return 0 if codes == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
