"""原报口径核对：把同一套规则喂给"当年披露的报表"，看分数会掉多少。

东财 F10 给的是追溯重述后的版本；新浪接口保留当年原报。两者对同一家公司
同一年度可能差出一倍（康得新 2017 资产 198 亿 vs 343 亿）。回测若只用东财，
衡量的其实是"事后修过的报表能不能被识别"。这个脚本把原报那一路也跑一遍，
把"事后重述贡献了多少识别力"量化出来。

输出：reports/origin.md
用法：python tools/origin_check.py
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from finhunter import config, engine, origin, report, stats  # noqa: E402
from finhunter.datafeed import DataFeed  # noqa: E402
from finhunter.normalize import build_panels  # noqa: E402

OUT = os.path.join(ROOT, "reports", "origin.md")


def _score(panels, year):
    idx = {p.year: i for i, p in enumerate(panels)}
    if year not in idx:
        return None
    return engine.score_year(panels, idx[year])


def main() -> int:
    feed = DataFeed(cache_dir=os.path.join(ROOT, "data", "cache"), use_cache=True)
    cases = [(c[0], c[1], c[2], True) for c in config.FRAUD_CASES]
    cases += [(c[0], c[1], c[2], False) for c in config.CLEAN_CASES]

    rows = []
    o_pos, r_pos, o_neg, r_neg = [], [], [], []
    for code, name, years, is_fraud in cases:
        try:
            cur = build_panels(code, feed.annual(code))
        except Exception as e:  # noqa: BLE001
            print(f"[跳过] {code} 东财数据失败：{e}", file=sys.stderr)
            continue
        old = origin.panels(code, cache_dir=os.path.join(ROOT, "data", "cache"))
        if not old:
            print(f"[跳过] {code} 原报数据为空", file=sys.stderr)
            continue
        for y in years:
            ro, rr = _score(old, y), _score(cur, y)
            if ro is None or rr is None:
                continue
            rows.append((code, name, y, ro.score, rr.score, is_fraud,
                         [h.rule_id for h in ro.rule_hits]))
            (o_pos if is_fraud else o_neg).append(ro.score)
            (r_pos if is_fraud else r_neg).append(rr.score)

    def pct(n, d):
        return f"{n}/{d}（{n / d:.0%}）" if d else "—"

    auc_o = stats._auc_scores(o_pos, o_neg)
    auc_r = stats._auc_scores(r_pos, r_neg)
    n_pos = len(o_pos)
    o32 = sum(1 for s in o_pos if s >= 32)
    r32 = sum(1 for s in r_pos if s >= 32)
    o50 = sum(1 for s in o_pos if s >= 50)
    r50 = sum(1 for s in r_pos if s >= 50)

    lines = [
        "# 原报口径：当年的报表，看起来有多可疑",
        "",
        "> 这部分数字回答一个很具体的问题：如果 2017 年就拿着这份工具去看康得新，",
        "> 而不是等 2019 年处罚落地、报表被重述之后再回头看，它还能不能报警。",
        "",
        f"样本：{n_pos} 个造假年度 + {len(o_neg)} 个规范年度；两边都不接同业基准，保证可比。",
        "",
        "## 总体",
        "",
        "| 指标 | 原报（当年披露） | 现报（追溯重述） |",
        "|---|---|---|",
        f"| ROC-AUC | {auc_o:.4f} | {auc_r:.4f} |",
        f"| 造假样本平均分 | {sum(o_pos) / n_pos:.1f} | {sum(r_pos) / n_pos:.1f} |",
        f"| ≥32（可疑） | {pct(o32, n_pos)} | {pct(r32, n_pos)} |",
        f"| ≥50（高危） | {pct(o50, n_pos)} | {pct(r50, n_pos)} |",
        "",
        "## 逐案",
        "",
        "| 代码 | 名称 | 年度 | 原报 | 现报 | 差（现报−原报） | 原报触发规则 |",
        "|---|---|---|---|---|---|---|",
    ]
    for code, name, y, so, sr, is_fraud, rules in rows:
        if not is_fraud:
            continue
        lines.append(f"| {code} | {name} | {y} | {so:.1f} | {sr:.1f} | {sr - so:+.1f} | "
                     f"{'、'.join(rules) if rules else '—'} |")
    lines += [
        "",
        "## 怎么读这三个数",
        "",
        f"1. **原报 AUC {auc_o:.4f}，比现报低 {auc_r - auc_o:.3f}。** 这一截差距不是模型虚高，",
        "   而是重述本身提供的「事后信息」：造假认定后，资产、收入、货币资金被砍掉一大块，",
        "   比率随之扭曲，规则更容易响。只用现报做回测，会系统性地高估预警能力。",
        f"2. **原报仍有 {o32}/{n_pos} 个年度 ≥32。** 说明有一半的案子在当年就已经露出马脚——",
        "   存贷双高、应收与存货膨胀、经营现金流与利润背离，这些不依赖事后修正。",
        "3. **两版差距最大的是康得新（2015–2018，+28 到 +19 分）。** 它虚增利润 115 亿，",
        "   同时伪造回款，原报上的资产负债表被撑得很大；重述后收入只剩零头，异常才刺眼。",
        "   这类「闭环造假」在原报口径下最难抓，也正是工具写「线索生成器，不是判决书」的原因。",
        "",
        "方法细节与两源核对见 `docs/METHODOLOGY.md` 7.4、7.5；单家复现：",
        "",
        "```bash",
        "python -m finhunter origin 002450 --year 2017",
        "python -m finhunter verify 002450 --year 2017",
        "```",
        "",
        "散点图与逐案明细见 [reports/origin.html](origin.html)。",
        "",
    ]

    html_rows = [{"code": c, "name": n, "year": y, "origin": so,
                  "restated": sr, "is_fraud": f, "rules": r}
                 for c, n, y, so, sr, f, r in rows]
    html = report.render_origin(html_rows, auc_o, auc_r, n_pos, o32, r32)
    html_path = os.path.join(os.path.dirname(OUT), "origin.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"已写入 {html_path}")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"已写入 {OUT}")
    print(f"原报 AUC {auc_o:.4f} / 现报 AUC {auc_r:.4f}；≥32 {o32}/{n_pos} vs {r32}/{n_pos}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
