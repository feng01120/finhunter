"""年度对照：这家公司从 A 年到 B 年，分数为什么变了。

为什么需要
----------
`trend` 给的是分数轨迹（变化发生了），`dossier` 给的是逐年表格（变化有多大），
但没人回答"变化来自哪几条规则"。审计一个案子时，最常被问的就是这句：
"2017 年 75 分、2018 年 50 分，是好转了，还是规则换了？"

`diff` 把两年拆成三摞：新增命中、消失的命中、两年都在。每一摞带规则名、权重、
当时的证据摘要，再加分层小计的变化。它不重新评分、不改任何阈值，只做同一套规则下
两个年度的差分——所以它能解释分数，但不能解释"这家公司到底有没有造假"。
"""

from __future__ import annotations

import html
import json
import os

from . import config, datafeed, engine
from .datafeed import DataFeedError
from .normalize import build_panels


LAYER_NAMES = {"model": "模型层", "structure": "结构层", "articulation": "勾稽层",
               "industry": "同业层"}


def layer_name(key: str) -> str:
    return LAYER_NAMES.get(key, key)


def _hits(res) -> dict[str, dict]:
    out = {}
    for h in res.rule_hits:
        out[h.rule_id] = {"id": h.rule_id, "name": h.name, "weight": h.weight,
                          "layer": h.layer, "detail": h.detail}
    return out


def _side(res) -> dict:
    return {"score": round(res.score, 1), "level": res.level,
            "layers": {k: round(v, 1) for k, v in res.layer_scores.items()},
            "n_hits": len(res.rule_hits), "hits": _hits(res)}


def build(code: str, y1: int, y2: int, cache_dir: str | None = None) -> dict:
    if y1 == y2:
        raise ValueError(f"起始年度和结束年度都是 {y1}，没有可比的变化（--from 与 --to 要不同年度）")
    if y2 < y1:
        raise ValueError(f"结束年度 {y2} 早于起始年度 {y1}，时间方向反了")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cache_dir = cache_dir or os.path.join(root, "data", "cache")
    feed = datafeed.DataFeed(cache_dir=cache_dir, use_cache=True)
    try:
        panels = build_panels(code, feed.annual(code))
    except DataFeedError as e:
        raise ValueError(f"{code} 取不到财报数据（{e}）") from e
    idx = {p.year: i for i, p in enumerate(panels)}
    for y in (y1, y2):
        if y not in idx:
            raise ValueError(f"{code} 没有 {y} 年的年报数据（可用：{min(idx)}–{max(idx)}）")

    a = _side(engine.score_year(panels, idx[y1], bench=None))
    b = _side(engine.score_year(panels, idx[y2], bench=None))
    ha, hb = a["hits"], b["hits"]

    added = [hb[k] for k in hb if k not in ha]
    removed = [ha[k] for k in ha if k not in hb]
    kept = [{**hb[k], "weight_prev": ha[k]["weight"], "detail_prev": ha[k]["detail"]}
            for k in hb if k in ha]
    for lst in (added, removed):
        lst.sort(key=lambda x: -x["weight"])
    kept.sort(key=lambda x: -x["weight"])

    layers = sorted(set(a["layers"]) | set(b["layers"]))
    layer_delta = [{"layer": k, "from": a["layers"].get(k, 0.0), "to": b["layers"].get(k, 0.0)}
                   for k in layers]
    return {"code": code, "name": panels[idx[y2]].name or code, "y1": y1, "y2": y2,
            "a": a, "b": b, "delta": round(b["score"] - a["score"], 1),
            "added": added, "removed": removed, "kept": kept, "layer_delta": layer_delta}


def _signed(v: float) -> str:
    return f"{v:+.1f}" if v else "0"


def render_markdown(r: dict) -> str:
    lines = [f'# {r["name"]}（{r["code"]}）{r["y1"]} → {r["y2"]} 年度对照', "",
             f'- 总分：{r["a"]["score"]:.1f}（{r["a"]["level"]}） → {r["b"]["score"]:.1f}'
             f'（{r["b"]["level"]}），变化 **{_signed(r["delta"])}**',
             f'- 命中条数：{r["a"]["n_hits"]} → {r["b"]["n_hits"]}'
             f'（新增 {len(r["added"])}、消失 {len(r["removed"])}、保留 {len(r["kept"])}）', ""]
    lines += ["| 层 | " + f'{r["y1"]}' + " | " + f'{r["y2"]}' + " | 变化 |", "|---|---:|---:|---:|"]
    for d in r["layer_delta"]:
        lines.append(f'| {layer_name(d["layer"])} | {d["from"]:.1f} | {d["to"]:.1f} | '
                     f'{_signed(round(d["to"] - d["from"], 1))} |')
    for title, rows, key_prev in (("新增命中（只有 %d 年有）" % r["y2"], r["added"], False),
                                  ("消失的命中（只有 %d 年有）" % r["y1"], r["removed"], False),
                                  ("两年都在", r["kept"], True)):
        lines += ["", f"## {title}", ""]
        if not rows:
            lines.append("（无）")
            continue
        lines += ["| 规则 | 权重 | 证据 |", "|---|---:|---|"]
        for h in rows:
            detail = h["detail"].replace("|", "/")[:120]
            w = f'{h["weight"]:.0f}'
            if key_prev and h["weight_prev"] != h["weight"]:
                w += f'（曾 {h["weight_prev"]:.0f}）'
            lines.append(f'| {h["name"]} | {w} | {detail} |')
    lines += ["", "口径：同一套规则、同一份缓存、`bench=None`（不含同业层），与 `scan` 单机报告"
              "的分数可能因同业层而略有差异。这份对照只解释分数构成的变化，不判断真实性。"]
    return "\n".join(lines) + "\n"


def render_html(r: dict) -> str:
    def block(title: str, rows: list[dict], note: str, prev_key: bool = False) -> str:
        if not rows:
            body = '<p class="empty">（无）</p>'
        else:
            trs = []
            for h in rows:
                w = f'{h["weight"]:.0f}'
                if prev_key and h["weight_prev"] != h["weight"]:
                    w += f'<span class="was">曾 {h["weight_prev"]:.0f}</span>'
                trs.append(f'<tr><td>{html.escape(h["name"])}</td><td class="num">{w}</td>'
                           f'<td>{html.escape(h["detail"])}</td>'
                           f'<td class="ly">{html.escape(layer_name(h["layer"]))}</td></tr>')
            body = ('<table><thead><tr><th>规则</th><th class="num">权重</th><th>证据</th>'
                    '<th>层</th></tr></thead><tbody>' + "".join(trs) + "</tbody></table>")
        return f'<h2>{title}<span class="n">{note}</span></h2>{body}'

    blk_added = block("二、新增命中", r["added"], "只出现在 %d 年" % r["y2"])
    blk_removed = block("三、消失的命中", r["removed"], "只出现在 %d 年" % r["y1"])
    blk_kept = block("四、两年都在", r["kept"], "权重不变时说明只是证据强度变了", True)

    layer_trs = "".join(
        f'<tr><td>{html.escape(layer_name(d["layer"]))}</td><td class="num">{d["from"]:.1f}</td>'
        f'<td class="num">{d["to"]:.1f}</td>'
        f'<td class="num{" up" if d["to"] > d["from"] else ""}">{_signed(round(d["to"] - d["from"], 1))}</td></tr>'
        for d in r["layer_delta"])

    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(r["name"])} · {r["y1"]}→{r["y2"]} 年度对照</title>
<style>
body{{margin:0;background:#fbfaf7;color:#1c1c1c;font:15px/1.65 "Source Han Serif SC","Songti SC",Georgia,serif}}
.wrap{{max-width:1000px;margin:0 auto;padding:40px 26px 64px}}
h1{{font-size:26px;margin:0 0 4px}} .sub{{color:#6b6b6b;font-size:13px}}
.kpis{{display:grid;grid-template-columns:repeat(4,1fr);gap:11px;margin:22px 0 8px}}
.kpi{{background:#fff;border:1px solid #e3e0da;border-radius:6px;padding:12px}}
.kpi b{{display:block;font-size:23px;font-family:Georgia,serif}}
.kpi span{{color:#6b6b6b;font-size:11.5px}}
h2{{font-size:17px;margin:30px 0 6px;border-bottom:1px solid #e3e0da;padding-bottom:6px}}
h2 .n{{color:#8a6d3b;font-size:12px;font-weight:400;margin-left:8px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px;margin:8px 0}}
th,td{{border-bottom:1px solid #e3e0da;padding:6px 8px;text-align:left;vertical-align:top}}
th{{background:#f4f1ea;font-size:11.5px}} td.num,th.num{{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}}
td.ly{{color:#8a8a8a;font-size:11px}} .was{{color:#8a8a8a;font-size:10.5px;margin-left:4px}}
td.up{{color:#b03a2e}} .empty{{color:#8a8a8a;font-size:12.5px}}
.note{{background:#fff;border:1px solid #e3e0da;border-left:3px solid #8a6d3b;padding:12px 16px;margin:16px 0;font-size:13px}}
code{{background:#f0ede6;padding:1px 5px;border-radius:3px;font-size:12px}}
footer{{margin-top:30px;color:#6b6b6b;font-size:11.5px;border-top:1px solid #e3e0da;padding-top:12px}}
</style></head><body><div class="wrap">
<h1>{html.escape(r["name"])} <span style="color:#8a8a8a;font-size:15px">{r["code"]}</span></h1>
<div class="sub">年度对照 · {r["y1"]} → {r["y2"]} · 同一套规则下的差分 · 数据 v{config.VERSION}</div>
<div class="kpis">
<div class="kpi"><b>{r["a"]["score"]:.1f}</b><span>{r["y1"]} 财报分（{r["a"]["level"]}）</span></div>
<div class="kpi"><b>{r["b"]["score"]:.1f}</b><span>{r["y2"]} 财报分（{r["b"]["level"]}）</span></div>
<div class="kpi"><b>{_signed(r["delta"])}</b><span>总分变化</span></div>
<div class="kpi"><b>{r["a"]["n_hits"]} → {r["b"]["n_hits"]}</b><span>命中条数（新增 {len(r["added"])} / 消失 {len(r["removed"])}）</span></div>
</div>

<h2>一、分层变化<span class="n">层分加总不一定等于总分：总分带缺口与上限</span></h2>
<table><thead><tr><th>层</th><th class="num">{r["y1"]}</th><th class="num">{r["y2"]}</th><th class="num">变化</th></tr></thead>
<tbody>{layer_trs}</tbody></table>

{blk_added}
{blk_removed}
{blk_kept}

<div class="note">
<b>怎么读。</b>先看"新增/消失"两摞——总分变化基本由它们决定；再看同一规则两年都在、
但证据描述变了的情况（比如应收增速从 40% 到 90%，权重没变但严重程度变了）。<br><br>
<b>它不能证明什么。</b>差分只解释分数构成，不判断真假；口径固定 <code>bench=None</code>，
与 <code>scan</code> 单机报告（默认开同业层）的分数可能差几分，两者不要混着比。
</div>
<footer>生成：<code>python -m finhunter diff {r["code"]} --from {r["y1"]} --to {r["y2"]}</code> ·
不构成投资建议</footer>
</div></body></html>"""


def write(r: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, f'diff_{r["code"]}_{r["y1"]}_{r["y2"]}')
    paths = {"html": base + ".html", "md": base + ".md", "json": base + ".json"}
    with open(paths["html"], "w", encoding="utf-8", newline="\n") as f:
        f.write(render_html(r))
    with open(paths["md"], "w", encoding="utf-8", newline="\n") as f:
        f.write(render_markdown(r))
    with open(paths["json"], "w", encoding="utf-8", newline="\n") as f:
        json.dump(r, f, ensure_ascii=False, indent=1)
    return paths
