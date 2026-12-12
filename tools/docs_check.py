"""关键指标一致性检查：文档里"合并 AUC / 仅公告 AUC / ΔAUC / 外样本 AUC"必须与报告 JSON 一致。

为什么需要它
------------
这个项目反复踩同一类坑：改了模型、重跑了报告，文档里还留着旧数字（2.9 串过数、
2.13 出现补丁未生效）。人眼校对 10 份文档不现实，所以让机器只盯一件事——**四个头条指标**：

1. 仅财报 AUC；
2. 仅公告 AUC；
3. 合并 AUC 与 ΔAUC（含 95% CI）；
4. 外样本 AUC。

做法：从 `reports/joint.json` 取当前值（均值与 CI），再到 README / docs 里找"带指标关键词的行"，
把行内的四位小数逐个比对，允许 ±0.0006 的四舍五入误差。关键词命中但数字对不上，就报错。
其他小数字（单条规则的消融 AUC、样本内 ΔAUC 分解等）不在检查范围——它们由各自的报告负责。

历史章节（CHANGELOG、ITERATIONS）放行：那里的数字是当时的事实，改了就变成篡改历史。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from finhunter import config  # noqa: E402
SKIP = {"CHANGELOG.md", "ITERATIONS.md"}
NUM4 = re.compile(r"(?<![\d.])0\.\d{4}(?![\d])")


def current_values(reports_dir: str) -> dict[str, float]:
    path = os.path.join(reports_dir, "joint.json")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    vals: dict[str, float] = {}
    for key in ("joint_auc", "fin_auc", "radar_auc", "delta"):
        block = data.get(key) or {}
        for k, v in block.items():
            if isinstance(v, (int, float)):
                vals[f"{key}.{k}"] = float(v)
    ext = (data.get("external") or {}).get("auc_ext")
    if isinstance(ext, (int, float)):
        vals["external.auc_ext"] = float(ext)
    return vals


def lines_to_check(path: str):
    """只挑"指标行"，避免把消融表、案例表的数字也拖进来。"""
    keys = ("仅公告信号（年度窗口）", "合并（6:4", "ΔAUC =", "外样本 AUC", "仅财报规则（不含同业层）")
    with open(path, "r", encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            if any(k in line for k in keys):
                yield i, line


def check(reports_dir: str, root: str = ROOT) -> list[tuple[str, int, str, str]]:
    vals = current_values(reports_dir)
    allowed = list(vals.values())
    bad = []
    targets = [os.path.join(root, "README.md")] + sorted(
        glob.glob(os.path.join(root, "docs", "*.md")))
    for path in targets:
        if os.path.basename(path) in SKIP:
            continue
        for lineno, line in lines_to_check(path):
            for num in NUM4.findall(line):
                v = float(num)
                if not any(abs(v - a) <= 0.0006 for a in allowed):
                    bad.append((os.path.relpath(path, root), lineno, num, line.strip()[:80]))
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="检查文档头条指标是否与 joint.json 一致")
    ap.add_argument("--reports", default=os.path.join(ROOT, "reports"))
    args = ap.parse_args(argv)
    vals = current_values(args.reports)
    keep = {k: v for k, v in vals.items() if k.split(".")[-1] in ("auc", "lo", "hi", "delta", "auc_ext")}
    print("当前指标：" + " · ".join(f"{k}={v:.4f}" for k, v in keep.items()))
    bad = check(args.reports)
    if not bad:
        print(f"文档一致（FinHunter {config.VERSION}）：头条指标行未发现游离数字。")
        return 0
    print(f"发现 {len(bad)} 处与报告不一致：")
    for path, line, num, text in bad:
        print(f"  {path}:{line}  {num}  | {text}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
