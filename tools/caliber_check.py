"""口径核对：回测样本里，东财与新浪到底是不是同一套数。

跑法：python tools/caliber_check.py
输出：终端汇总 + reports/caliber.md

动机：回测用的东财 F10 是**追溯重述后**的口径，而很多"当年就看出问题"的叙事
用的是**原报**。如果两源在造假年度差异巨大，那么"分数不高"可能不是规则不灵，
而是我们拿到的是事后修过的报表。这个脚本把这件事量化，而不是停留在方法论的
免责声明里。
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from finhunter import config  # noqa: E402
from finhunter import crosscheck as C  # noqa: E402
from finhunter.datafeed import DataFeed  # noqa: E402
from finhunter.normalize import build_panels  # noqa: E402

OUT = os.path.join(ROOT, "reports", "caliber.md")


def check(code: str, years: list[int], feed: DataFeed) -> list[dict]:
    try:
        panels = build_panels(code, feed.annual(code))
    except Exception:  # noqa: BLE001 - 取数失败不该中断整批
        return []
    try:
        sina = C.fetch_all(code)
    except Exception:  # noqa: BLE001
        return []
    if not sina:
        return []

    rows = []
    for year in years:
        panel = next((p for p in panels if p.year == year), None)
        if panel is None or year not in sina:
            continue
        cmp_rows = C.compare(panel, sina[year])
        s = C.summary(cmp_rows)
        rows.append({"year": year, "mismatch": s["mismatch"], "caliber": s["caliber"],
                     "consistent": s["consistent"], "n": s["n"],
                     "max_diff": s["max_diff"],
                     "worst": max((r for r in cmp_rows if r["diff"] is not None),
                                  key=lambda r: r["diff"], default=None)})
    return rows


def main() -> int:
    feed = DataFeed(cache_dir=os.path.join(ROOT, "data", "cache"))
    fraud, clean = [], []

    for code, name, years, _ in config.FRAUD_CASES:
        for r in check(code, years, feed):
            fraud.append({"code": code, "name": name, **r})

    for code, name, years in config.CLEAN_CASES[:4]:
        for r in check(code, years[-2:], feed):
            clean.append({"code": code, "name": name, **r})

    def pct(rows: list[dict]) -> str:
        if not rows:
            return "—"
        bad = sum(1 for r in rows if r["mismatch"] > 0)
        return f"{bad}/{len(rows)}"

    print(f"造假样本年度：{len(fraud)} 个，其中 {pct(fraud)} 存在显著不一致")
    print(f"对照组年度：{len(clean)} 个，其中 {pct(clean)} 存在显著不一致")

    lines = ["# 两源口径核对：东财 vs 新浪", ""]
    lines.append("同一个年度、同一批科目，两家数据商给出的数字差多少。"
                 "差异 ≤1% 记为一致，1%–10% 为口径差异，>10% 为显著不一致。")
    lines.append("")
    lines.append(f"- 造假样本：{len(fraud)} 个公司年度，{pct(fraud)} 有至少一项显著不一致")
    lines.append(f"- 对照组：{len(clean)} 个公司年度，{pct(clean)} 有至少一项显著不一致")
    lines.append("")

    for title, rows in (("造假样本", fraud), ("对照组（抽样）", clean)):
        lines.append(f"## {title}")
        lines.append("")
        lines.append("| 公司 | 年度 | 一致 | 口径差异 | 显著不一致 | 最大差异科目 |")
        lines.append("|---|---|---|---|---|---|")
        for r in sorted(rows, key=lambda x: (-x["mismatch"], x["code"], x["year"])):
            worst = r["worst"]
            worst_txt = "—" if not worst else f"{worst['label']} {worst['diff'] * 100:.0f}%"
            lines.append(f"| {r['name']}（{r['code']}） | {r['year']} | {r['consistent']} | "
                         f"{r['caliber']} | {r['mismatch']} | {worst_txt} |")
        lines.append("")

    lines.append("## 怎么读")
    lines.append("")
    lines.append("1. **一致（0% 差异）不等于数据为真。** 康美 2017、獐子岛 2017 两源 8 项分毫不差，"
                 "说明它们取的是同一份上游数据；这只能证明抓取没抄错。")
    lines.append("2. **显著不一致通常不是抓取错误，而是重述版本不同。** 康得新 2017 是最典型的一例："
                 "东财资产 198 亿、营收 25.6 亿，新浪资产 343 亿、营收 117.9 亿——后者是原报，"
                 "前者是造假被认定后追溯重述的版本。")
    lines.append("3. **这直接决定了回测该怎么读。** 本项目的回测用东财口径，也就是事后修过的报表，"
                 "所以它衡量的是「重述后报表是否仍然不协调」，属于识别力；用它去声称"
                 "「当年就能预警」是不成立的（详见 docs/METHODOLOGY.md 7.4）。")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"表格已写入 {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
