# -*- coding: utf-8 -*-
"""冒烟矩阵：不靠人眼，把"命令行遇到坏输入会怎样"逐条跑一遍。

为什么单独有这个工具
--------------------
单元测试测的是函数；用户碰到的是命令。两者的差别恰好都在边界上：
路径写错、年度不存在、名单为空、来源文件丢了、参数拼错——这些不该吐 traceback，
也不该"看起来成功"地生成一份空报告。这个脚本只做三件事：

1. 退出码对不对（0 正常 / 1 失败 / 2 用法或数据错 / 3 告警 / 4 不覆盖）；
2. 报错信息是不是人话（有"错误"二字、且不含 Traceback）；
3. 产物自洽：reports/*.json 必须是合法 JSON（不许 NaN），
   reports/*.html 不许外链 CDN、不许出现本机绝对路径。

用法：
    python tools/smoke.py                # 只跑不依赖数据的用例（干净克隆也能过）
    python tools/smoke.py --with-data    # 追加需要抓取缓存的用例（含确定性复跑）
    python tools/smoke.py --json         # 机器可读
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
OUT = os.path.join(ROOT, "reports")

# (名称, 参数, 允许的退出码)
CASES: list[tuple[str, list[str], tuple[int, ...]]] = [
    ("坏代码：全零", ["scan", "000000", "--year", "2017"], (2,)),
    ("坏年度：1800", ["scan", "600518", "--year", "1800"], (2,)),
    ("参数不是数字", ["scan", "abcdef"], (2,)),
    ("缺必填参数", ["scan"], (2,)),
    ("未知子命令", ["nonsense"], (2,)),
    ("未知规则", ["rules", "--id", "NOPE99"], (2,)),
    ("diff 同年度", ["diff", "600518", "--from", "2017", "--to", "2017"], (2,)),
    ("diff 逆序", ["diff", "600518", "--from", "2018", "--to", "2017"], (2,)),
    ("名单文件不存在", ["batch", "--file", "no_such_list.csv"], (2,)),
    ("名单为空", ["batch"], (2,)),
    ("稳定性来源不存在", ["stability", "--source", "no_such.json"], (2,)),
    ("关注名单文件不存在", ["watch", "--file", "no_such_watch.csv"], (2,)),
    ("选项缩写被拒", ["stress", "600518", "--n", "5"], (2,)),
    ("版本号", ["--version"], (0,)),
    ("帮助", ["--help"], (0,)),
    ("规则全集", ["rules", "--markdown"], (0,)),
    ("自检", ["doctor"], (0, 1)),          # 工作区未提交时会以 1 退出，那是正常的
    ("重建索引", ["index"], (0,)),
]

DATA_CASES: list[tuple[str, list[str], tuple[int, ...]]] = [
    ("扫描康美 2017", ["scan", "600518", "--year", "2017"], (0,)),
    ("银行股不覆盖", ["scan", "600036", "--year", "2023"], (4,)),
    ("多年轨迹", ["trend", "600518"], (0,)),
    ("档案", ["dossier", "600518"], (0,)),
]


def run(argv: list[str]) -> tuple[int, str]:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([PY, "-m", "finhunter", *argv], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def check_html_and_json() -> list[dict]:
    problems = []
    for path in glob.glob(os.path.join(OUT, "*.json")):
        try:
            raw = open(path, encoding="utf-8").read()
            for bad in ("NaN", "Infinity", "-Infinity"):
                if bad in raw:
                    raise ValueError(f"含非法常量 {bad}（不是合法 JSON）")
            json.loads(raw)
        except Exception as e:  # noqa: BLE001
            problems.append({"case": "JSON 合法性", "ok": False,
                             "detail": f"{os.path.basename(path)}: {e}"})
    for path in glob.glob(os.path.join(OUT, "*.html")):
        text = open(path, encoding="utf-8", errors="replace").read()
        for pat, why in ((r'src="https?://', "外链脚本/图片"),
                         (r'<link[^>]+href="https?://', "外链样式"),
                         (r"[A-Za-z]:\\Users\\", "本机绝对路径")):
            m = re.search(pat, text)
            if m:
                problems.append({"case": "HTML 自包含", "ok": False,
                                 "detail": f"{os.path.basename(path)}: {why}"})
                break
    return problems


def determinism() -> list[dict]:
    """同一份输入跑两遍，summary 必须逐字节一致（bootstrap 的种子是固定的）。"""
    out = []
    before = None
    for i in (1, 2):
        rc, log = run(["joint", "--out", os.path.join(OUT, "_smoke")])
        if rc != 0:
            return [{"case": "joint 复跑", "ok": False, "detail": f"退出码 {rc}"}]
        path = os.path.join(OUT, "_smoke", "joint.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        key = {k: data[k] for k in ("joint_auc", "fin_auc", "radar_auc", "delta")}
        if i == 1:
            before = key
        else:
            out.append({"case": "joint 确定性", "ok": key == before,
                        "detail": "两次 summary 完全一致" if key == before else "两次结果不同"})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="命令行冒烟矩阵")
    ap.add_argument("--with-data", action="store_true", help="追加需要抓取缓存的用例")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    rows = []
    for label, cmd, ok in CASES + (DATA_CASES if args.with_data else []):
        rc, log = run(cmd)
        passed = rc in ok
        trace = "Traceback" in log
        # 只有"用法/数据错误"这一档才要求给人话；doctor 的 1 是自检未过，不是输入错
        if rc == 2:
            passed = passed and trace is False and ("错误" in log or "error" in log.lower())
        rows.append({"case": label, "ok": passed, "rc": rc,
                     "detail": "" if passed else (log.strip().splitlines() or ["<无输出>"])[-1][:160]})

    rows += check_html_and_json()
    if args.with_data:
        rows += determinism()

    bad = [r for r in rows if not r["ok"]]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            mark = "通过" if r["ok"] else "失败"
            print(f"  [{mark}] {r['case']}" + (f" —— {r['detail']}" if not r["ok"] else ""))
        print(f"\n{len(rows) - len(bad)}/{len(rows)} 通过")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
