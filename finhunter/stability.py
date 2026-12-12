"""时间稳定性：同一个召回率，摊到每一年还成立吗。

为什么需要
----------
`joint` 的 0.96 / 0.973 是把 2014–2019 六个年度混在一起算的 AUC。但规则不是均匀生效的：
早期规则（存货、应收、现金流）对 2014–2016 的老案子更敏感，而 2018 年之后的造假更
"平滑"（分年小额、跨期调节）。混着算会掩盖一件事——**这套东西对哪一年更灵**。

`stability` 只做一件小事：把 joint 的逐条结果按会计年度切开，给出每年的造假年度数、
命中数、召回、误报数与中位分。它是描述性的，不调参、不改阈值。

数据来源：优先读 `reports/joint.json`（同一次运行、同一口径）；没有就先跑 `joint`。
"""

from __future__ import annotations

import json
import os
import statistics

from . import config

BAND = config.BAND_SUSPECT   # 唯一来源：config.BAND_SUSPECT


def _median(vals: list[float]) -> float:
    return statistics.median(vals) if vals else 0.0


def build(rows: list[dict]) -> dict:
    """rows 来自 joint 的结果行：含 year/label/fin/joint。"""
    by_year: dict[int, dict] = {}
    for r in rows:
        y = int(r["year"])
        b = by_year.setdefault(y, {"year": y, "fraud": 0, "clean": 0, "hit": 0, "hit_or": 0,
                                   "fp": 0, "fp_or": 0, "fin": [], "clean_fin": []})
        fin = float(r["fin"])
        joint = float(r.get("joint", 0.0))
        if str(r["label"]).startswith("fraud"):
            b["fraud"] += 1
            b["fin"].append(fin)
            if fin >= BAND:
                b["hit"] += 1
            if joint >= BAND:
                b["hit_or"] += 1
        else:
            b["clean"] += 1
            b["clean_fin"].append(fin)
            if fin >= BAND:
                b["fp"] += 1
            if joint >= BAND:
                b["fp_or"] += 1

    years = []
    for y in sorted(by_year):
        b = by_year[y]
        years.append({
            "year": y, "fraud": b["fraud"], "clean": b["clean"],
            "hit": b["hit"], "hit_or": b["hit_or"], "fp": b["fp"], "fp_or": b["fp_or"],
            "recall": round(b["hit"] / b["fraud"], 3) if b["fraud"] else None,
            "recall_or": round(b["hit_or"] / b["fraud"], 3) if b["fraud"] else None,
            "fin_median": round(_median(b["fin"]), 1),
            "clean_median": round(_median(b["clean_fin"]), 1) if b["clean_fin"] else None,
        })
    return {"band": BAND, "years": years, "version": config.VERSION}


def _split(r: dict):
    """把年度分成两拨：有造假样本的（看召回）与只有规范样本的（只看误报）。"""
    with_fraud = [y for y in r["years"] if y["fraud"] > 0]
    clean_only = [y for y in r["years"] if y["fraud"] == 0 and y["clean"] > 0]
    return with_fraud, clean_only


def render_markdown(r: dict) -> str:
    with_fraud, clean_only = _split(r)
    lines = [f'# 按年度看召回（阈值 {r["band"]:.0f}）', "",
             "| 年度 | 造假年度 | 财报命中 | 召回 | 合并命中 | 合并召回 | 规范年度 | 误报 | 造假中位分 | 规范中位分 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for y in with_fraud:
        rec = f'{y["recall"]:.0%}' if y["recall"] is not None else "—"
        rec_or = f'{y["recall_or"]:.0%}' if y["recall_or"] is not None else "—"
        fp = f'{y["fp"]}（{y["fp_or"]}）' if y["clean"] else "—"
        clean_med = f'{y["clean_median"]:.1f}' if y["clean_median"] is not None else "—"
        lines.append(f'| {y["year"]} | {y["fraud"]} | {y["hit"]} | {rec} | {y["hit_or"]} | {rec_or} | '
                     f'{y["clean"]} | {fp} | {y["fin_median"]:.1f} | {clean_med} |')
    if clean_only:
        tot = sum(y["clean"] for y in clean_only)
        tot_fp = sum(y["fp"] for y in clean_only)
        lines += ["", f'只有规范样本的年度（{"、".join(str(y["year"]) for y in clean_only)}）：'
                      f'{tot} 个年度，误报 {tot_fp} 个。']
    lines += ["", "口径：`bench=None`；「合并召回」按 6:4 加公告分后是否过 32。"
                  "样本小，单年召回本身波动很大（一个年度就是一格），它只能用来看趋势，不能当置信区间。"]
    return "\n".join(lines) + "\n"


def render_html(r: dict) -> str:
    with_fraud, clean_only = _split(r)
    trs = []
    for y in with_fraud:
        rec = f'{y["recall"]:.0%}' if y["recall"] is not None else "—"
        rec_or = f'{y["recall_or"]:.0%}' if y["recall_or"] is not None else "—"
        fp = f'{y["fp"]}<span class="sub">（{y["fp_or"]}）</span>' if y["clean"] else "—"
        clean_med = f'{y["clean_median"]:.1f}' if y["clean_median"] is not None else "—"
        trs.append(f'<tr><td class="num">{y["year"]}</td><td class="num">{y["fraud"] or "—"}</td>'
                   f'<td class="num">{y["hit"]}</td><td class="num">{rec}</td>'
                   f'<td class="num">{y["hit_or"]}</td><td class="num">{rec_or}</td>'
                   f'<td class="num">{y["clean"] or "—"}</td><td class="num">{fp}</td>'
                   f'<td class="num">{y["fin_median"]:.1f}</td><td class="num">{clean_med}</td></tr>')
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>按年度看召回</title>
<style>
body{{margin:0;background:#fbfaf7;color:#1c1c1c;font:15px/1.65 "Source Han Serif SC","Songti SC",Georgia,serif}}
.wrap{{max-width:1000px;margin:0 auto;padding:40px 26px 64px}}
h1{{font-size:26px;margin:0 0 4px}} .sub2{{color:#6b6b6b;font-size:13px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px;margin:18px 0}}
th,td{{border-bottom:1px solid #e3e0da;padding:7px 8px;text-align:left}}
th{{background:#f4f1ea;font-size:11.5px}} td.num,th.num{{text-align:right;font-variant-numeric:tabular-nums}}
.sub{{color:#8a8a8a;font-size:10.5px}}
.note{{background:#fff;border:1px solid #e3e0da;border-left:3px solid #8a6d3b;padding:12px 16px;font-size:13px}}
footer{{margin-top:30px;color:#6b6b6b;font-size:11.5px;border-top:1px solid #e3e0da;padding-top:12px}}
</style></head><body><div class="wrap">
<h1>按年度看召回</h1>
<div class="sub2">阈值 {r["band"]:.0f} · 口径 bench=None · 数据 v{r["version"]}</div>
<table><thead><tr><th class="num">年度</th><th class="num">造假年度</th><th class="num">财报命中</th>
<th class="num">召回</th><th class="num">合并命中</th><th class="num">合并召回</th>
<th class="num">规范年度</th><th class="num">误报</th><th class="num">造假中位分</th><th class="num">规范中位分</th></tr></thead>
<tbody>{"".join(trs)}</tbody></table>
{('<p class="sub2">只有规范样本的年度：' + '、'.join(str(y["year"]) for y in clean_only) + f'（{sum(y["clean"] for y in clean_only)} 个年度，误报 {sum(y["fp"] for y in clean_only)} 个）</p>') if clean_only else ''}
<div class="note">单年只有几个年度，召回率一格一跳是正常的：它反映的是"那一年被查的案子长什么样"，
不是"模型在那一年的真实准确率"。这张表的价值是否定一种说法——"这套规则对所有年份一样灵"。
</div>
<footer>生成：<code>python -m finhunter stability</code> · 数据来自同一份 <code>reports/joint.json</code></footer>
</div></body></html>"""


def write(r: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {"html": os.path.join(out_dir, "stability.html"),
             "md": os.path.join(out_dir, "stability.md")}
    with open(paths["html"], "w", encoding="utf-8", newline="\n") as f:
        f.write(render_html(r))
    with open(paths["md"], "w", encoding="utf-8", newline="\n") as f:
        f.write(render_markdown(r))
    return paths


def load_rows(path: str = "reports/joint.json") -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    rows = list(data.get("rows") or [])
    ext = (data.get("external") or {}).get("rows") or []
    return rows + ext
