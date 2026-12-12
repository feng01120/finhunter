"""外样本检验：在"没有参与调参"的新案子上跑一遍，看结论是否还站得住。

为什么要单独做：回测里的 10 家造假公司是规则的调参依据（规则审计、护栏、
权重都是看着它们改的），所以那 0.9559 一定偏乐观。这里挑三家 2023 年被
证监会处罚、且造假期间明确写进处罚决定书的公司，它们不在 config 的样本里。

用法：
    python tools/external_check.py            # 需要联网（首次）/ 有缓存则离线
    python tools/external_check.py 002781     # 只跑一家
    python tools/external_check.py --bench    # 开同业层（与 scan 默认一致）

口径说明：默认**关闭**同业层，与 `joint` 一致，否则同一批年度会出现两个命中数
（22 年度那次就撞上过：19 vs 18），读表的人无从判断差在哪。要对照就显式加 --bench。

输出：终端表格 + reports/external.md
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from finhunter import config, industry  # noqa: E402
from finhunter.datafeed import DataFeed, DataFeedError  # noqa: E402
from finhunter.engine import score_year  # noqa: E402
from finhunter.normalize import build_panels  # noqa: E402

# 造假年度来自证监会的《行政处罚决定书》。只取"年度报告存在虚假记载"的年份，
# 不把 IPO 前的招股书年份混进来（那几年可能连公开报表都没有）。
CASES = {c[0]: {"name": c[1], "years": c[2], "fact": c[3]} for c in config.EXTERNAL_CASES}


def main(argv: list[str]) -> int:
    use_bench = "--bench" in argv
    argv = [a for a in argv if a != "--bench"]
    targets = {k: v for k, v in CASES.items() if not argv or k in argv}
    feed = DataFeed()
    benches: dict[int, object] = {}
    rows: list[dict] = []

    for code, meta in targets.items():
        try:
            ps = build_panels(code, feed.annual(code))
        except DataFeedError as e:
            print(f"[跳过] {code} {meta['name']}：{e}")
            continue
        if not ps:
            print(f"[跳过] {code} {meta['name']}：无年报数据")
            continue
        idx = {p.year: i for i, p in enumerate(ps)}
        print(f"\n{meta['name']}（{code}）")
        for y in meta["years"]:
            if y not in idx:
                print(f"  {y}  无数据")
                continue
            if y not in benches:
                if not use_bench:
                    benches[y] = None
                else:
                    try:
                        benches[y] = industry.build(y, feed.cache_dir)
                    except Exception:  # noqa: BLE001 - 基准缺失就退回绝对阈值
                        benches[y] = None
            res = score_year(ps, idx[y], benches[y])
            top = "、".join(h.name for h in sorted(res.rule_hits, key=lambda h: -h.weight)[:3]) or "—"
            print(f"  {y}  {res.score:5.1f}  {res.level:<3} 可信度{res.confidence}  {top}")
            rows.append({"code": code, "name": meta["name"], "year": y, "score": res.score,
                         "level": res.level, "confidence": res.confidence, "top": top,
                         "fact": meta["fact"]})

    if not rows:
        print("没有可用的结果")
        return 1
    n_hot = sum(1 for r in rows if r["score"] >= 32)
    print(f"\n口径：同业层{'开' if use_bench else '关'}（与 joint {'--bench' if use_bench else '默认'} 一致）")
    print(f"共 {len(rows)} 个造假年度：≥32 分（可疑及以上）{n_hot} 个，"
          f"≥50 分（高危）{sum(1 for r in rows if r['score'] >= 50)} 个")

    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "external.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 外样本检验（未参与调参的新案）\n\n")
        f.write(f"这 {len(targets)} 家公司在 2017 年以后被证监会处罚，造假年度取自处罚决定书原文，"
                "**不在** `config.FRAUD_CASES` 的调参样本里。\n\n")
        f.write(f"口径：同业层{'开启' if use_bench else '关闭'}（默认与 `joint` 一致；"
                "`scan` 单家判断时默认开启）。\n\n")
        f.write("| 公司 | 年度 | 风险分 | 等级 | 可信度 | 主要命中 |\n|---|---|---|---|---|---|\n")
        for r in rows:
            f.write(f"| {r['name']}（{r['code']}） | {r['year']} | {r['score']:.1f} | "
                    f"{r['level']} | {r['confidence']} | {r['top']} |\n")
        f.write(f"\n合计 {len(rows)} 个造假年度，≥32 分 {n_hot} 个"
                f"（{n_hot / len(rows):.0%}），≥50 分 {sum(1 for r in rows if r['score'] >= 50)} 个。\n\n")
        for code, meta in targets.items():
            f.write(f"- {meta['name']}（{code}）：{meta['fact']}\n")
    print(f"表格已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
