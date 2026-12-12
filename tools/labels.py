"""把 config 里的正负样本导成 Markdown 表，方便核对与写文档。

标签是这类项目最容易被质疑的地方：谁定的、凭什么、有没有年份错位。
让标签只存在于 config 一处，文档用脚本生成，避免两处不一致。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from finhunter import config  # noqa: E402


def main() -> int:
    print("| 代码 | 名称 | 标注年度 | 造假机制 |")
    print("|---|---|---|---|")
    for code, name, years, note in config.FRAUD_CASES:
        ys = "、".join(str(y) for y in years)
        print(f"| {code} | {name} | {ys} | {note} |")
    print()
    print(f"正样本 {sum(len(c[2]) for c in config.FRAUD_CASES)} 个公司年度"
          f"（{len(config.FRAUD_CASES)} 家）")
    print()
    print("| 代码 | 名称 | 采信年度 |")
    print("|---|---|---|")
    for code, name, years in config.CLEAN_CASES:
        print(f"| {code} | {name} | {years[0]}–{years[-1]}（{len(years)} 期） |")
    print()
    print(f"负样本 {sum(len(c[2]) for c in config.CLEAN_CASES)} 个公司年度"
          f"（{len(config.CLEAN_CASES)} 家）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
