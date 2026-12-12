"""单公司联合档案：把财报分和公告信号放在一张页上，按年度并排看。

joint 是"一批公司"的统计；dossier 是"一家公司"的档案。两个问题的答案不一样：
前者回答"这套方法靠不靠谱"，后者回答"这家公司这些年到底发生了什么"。

口径与 joint 保持一致：财报分关掉同业层（bench=None），公告按 [Y-01-01, Y+1-04-30] 窗口，
合并 6:4、公告 60 封顶。所有数字都能回到 `finhunter scan` 与 `finhunter signals score`。

2.23 起多一块"同业位置"：分数本身不含同业层（为了跨年可比），但读者总要知道"这家公司的
毛利率在同行里算什么水平"。所以分数不动，只在旁边加一列同行业分位——两件事分开，
既不污染回测口径，也不让人误读绝对数。
"""

from __future__ import annotations

import html
import json
import os

from . import config, datafeed, engine, industry, joint as joint_mod, metrics, rules
from .datafeed import DataFeedError
from .normalize import build_panels
from .signals import dictionary, yearly

MAX_TIMELINE = 60

# 同业位置用到的指标：bench 里有的四个（毛利率、净利率、ROE、营收增速）
PEER_METRICS = (
    ("gross_margin", "毛利率", metrics.gross_margin),
    ("net_margin", "净利率", metrics.net_margin),
    ("roe", "ROE", metrics.roe),
)


def _peer_items(panels: list, idx: int, bench, code: str) -> dict | None:
    """一家公司某一年的四个指标，各自在同年同行业里的分位。

    bench 是 industry.IndustryBench；比率类指标在 metrics 里是小数，bench 里是百分数，
    这里统一乘 100 再比，避免 0.234 与 23.4 混着算。
    """
    if bench is None or not getattr(bench, "loaded", False):
        return None
    ind = bench.industry(code)
    if not ind:
        return None
    p = panels[idx]
    prev = panels[idx - 1] if idx > 0 else None
    items = []
    for key, label, fn in PEER_METRICS:
        v = fn(p)
        if v is None:
            continue
        v *= 100.0
        med = bench.median(ind, key)
        pct = bench.percentile(ind, key, v)
        items.append({"metric": key, "label": label, "value": round(v, 1),
                      "median": round(med, 1) if med is not None else None,
                      "pct": round(pct, 1) if pct is not None else None})
    if prev is not None:
        g = metrics.growth(p["revenue"], prev["revenue"])
        if g is not None:
            gv = g * 100.0
            med = bench.median(ind, "rev_growth")
            pct = bench.percentile(ind, "rev_growth", gv)
            items.append({"metric": "rev_growth", "label": "营收增速", "value": round(gv, 1),
                          "median": round(med, 1) if med is not None else None,
                          "pct": round(pct, 1) if pct is not None else None})
    return {"industry": ind, "peers": bench.peers(ind), "items": items}


def build(code: str, cache_dir: str | None = None, years: int = 0,
          with_peers: bool = False, bench_factory=None) -> dict:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cache_dir = cache_dir or os.path.join(root, "data", "cache")
    feed = datafeed.DataFeed(cache_dir=cache_dir, use_cache=True)
    try:
        panels = build_panels(code, feed.annual(code))
    except DataFeedError as e:
        raise ValueError(f"{code} 取不到财报数据（{e}）") from e
    if not panels:
        raise ValueError(f"{code} 没有可用的年报数据")
    name = panels[-1].name or code
    events = yearly.load_events(code, cache_dir)
    idx = {p.year: i for i, p in enumerate(panels)}
    peak_assets = max((p.get("total_assets") or 0) for p in panels) or 1.0

    benches: dict[int, object] = {}

    def bench_for(y: int):
        if y not in benches:
            try:
                benches[y] = (bench_factory or industry.build)(y, cache_dir)
            except Exception:  # noqa: BLE001 - 基准缺失只是少一列，不能拖垮档案
                benches[y] = None
        return benches[y]

    rows = []
    for p in panels:
        if p.year < 2014:
            continue
        assets = p.get("total_assets") or 0
        if not p.get("revenue") and not assets:      # 退市/停报年度：没有报表就没有分数
            continue
        if assets < peak_assets * 0.1:               # 退市到老三板后的壳公司：比率全失真
            continue
        res = engine.score_year(panels, idx[p.year], bench=None)
        radar_raw, cats = yearly.year_score(events, p.year)
        rows.append({
            "year": p.year,
            "fin": res.score,
            "level": res.level,
            "radar_raw": radar_raw,
            "radar": joint_mod.radar_norm(radar_raw),
            "joint": joint_mod.combine(res.score, radar_raw),
            "cats": cats,
            "ann": yearly.coverage(code, p.year, cache_dir),
            "top_rules": "、".join(h.name for h in sorted(res.rule_hits, key=lambda h: -h.weight)[:3]),
            "peer": _peer_items(panels, idx[p.year], bench_for(p.year), code) if with_peers else None,
        })
    if years:
        rows = rows[-years:]

    timeline = []
    if rows:
        lo, hi = rows[0]["year"], rows[-1]["year"]
        for ev in events:
            y = int(ev["date"][:4])
            if lo - 1 <= y <= hi + 1:
                timeline.append(ev)
    timeline.sort(key=lambda e: e["date"], reverse=True)
    return {"code": code, "name": name, "rows": rows, "timeline": timeline[:MAX_TIMELINE],
            "n_timeline": len(timeline), "cache_dir": cache_dir,
            "has_ann": yearly.has_announcements(code, cache_dir)}


def _svg(rows: list[dict], width: int = 940, height: int = 300) -> str:
    pad_l, pad_r, pad_t, pad_b = 48, 18, 22, 40
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    n = max(len(rows), 1)
    slot = pw / n
    bar_w = min(slot * 0.34, 26)

    def y_of(v):
        return pad_t + ph - ph * min(max(v, 0), 100) / 100

    parts = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" role="img">']
    for v in range(0, 101, 20):
        parts.append(f'<line x1="{pad_l}" y1="{y_of(v):.1f}" x2="{width-pad_r}" y2="{y_of(v):.1f}" '
                     f'stroke="#e8e4dc"/>')
        parts.append(f'<text x="{pad_l-6}" y="{y_of(v)+4:.1f}" text-anchor="end" font-size="10.5" '
                     f'fill="#777">{v}</text>')
    for i, r in enumerate(rows):
        cx = pad_l + slot * (i + 0.5)
        x1, x2 = cx - bar_w, cx + 2
        parts.append(f'<rect x="{x1:.1f}" y="{y_of(r["fin"]):.1f}" width="{bar_w:.1f}" '
                     f'height="{y_of(0)-y_of(r["fin"]):.1f}" fill="#b03a2e" opacity=".82">'
                     f'<title>{r["year"]} 财报 {r["fin"]:.1f}</title></rect>')
        parts.append(f'<rect x="{x2:.1f}" y="{y_of(r["radar"]):.1f}" width="{bar_w:.1f}" '
                     f'height="{y_of(0)-y_of(r["radar"]):.1f}" fill="#1e7a52" opacity=".72">'
                     f'<title>{r["year"]} 公告 {r["radar_raw"]:.0f}（归一 {r["radar"]:.0f}）</title></rect>')
        if i % 2 == 0 or len(rows) <= 12:
            parts.append(f'<text x="{cx:.1f}" y="{height-18}" text-anchor="middle" font-size="10.5" '
                         f'fill="#666">{r["year"]}</text>')
    parts.append(f'<text x="{pad_l}" y="14" font-size="10.5" fill="#b03a2e">■ 财报规则分</text>')
    parts.append(f'<text x="{pad_l+92}" y="14" font-size="10.5" fill="#1e7a52">■ 公告信号分（60 封顶）</text>')
    parts.append('</svg>')
    return "".join(parts)


def render_html(result: dict) -> str:
    rows = result["rows"]
    if not rows:
        raise ValueError("没有可展示的年度")
    latest = rows[-1]
    peak = max(rows, key=lambda r: r["joint"])
    flagged = [r for r in rows if r["joint"] >= 32]

    trs = []
    for r in rows:
        cats = "、".join(f'{dictionary.CATEGORIES[k]["name"]}{v:.0f}'
                        for k, v in sorted(r["cats"].items(), key=lambda kv: -kv[1])[:3]) or "—"
        trs.append(f'<tr><td class="num">{r["year"]}</td><td class="num">{r["fin"]:.1f}</td>'
                   f'<td class="num">{r["radar_raw"]:.0f}</td><td class="num"><b>{r["joint"]:.1f}</b></td>'
                   f'<td class="num">{r["ann"]}</td><td>{html.escape(cats)}</td>'
                   f'<td>{html.escape(r["top_rules"] or "—")}</td></tr>')

    tl = []
    for ev in result["timeline"]:
        meta = dictionary.CATEGORIES.get(ev["cat"], {})
        color = meta.get("color", "#8a6d3b")
        tl.append(f'<li><span class="d">{ev["date"]}</span>'
                  f'<span class="tag" style="border-color:{color};color:{color}">'
                  f'{html.escape(meta.get("name", ev["cat"]))} {ev["weight"]:.0f}</span>'
                  f'<span class="t">{html.escape(ev["title"][:90])}</span></li>')
    peer_rows_list = []
    for r in rows:
        peer = r.get("peer")
        if not peer:
            continue
        cells = []
        by_metric = {it["metric"]: it for it in peer["items"]}
        for key in ("gross_margin", "net_margin", "roe", "rev_growth"):
            it = by_metric.get(key)
            if not it:
                cells.append('<td class="num">—</td>')
                continue
            pct = it["pct"]
            tone = "" if pct is None else (" style=\"color:#b03a2e\"" if pct >= 80 else
                                           (" style=\"color:#1e7a52\"" if pct <= 20 else ""))
            cells.append(f'<td class="num"{tone}>{it["value"]:.1f}<span class="pc">P{pct:.0f}</span></td>'
                         if pct is not None else f'<td class="num">{it["value"]:.1f}</td>')
        peer_rows_list.append(f'<tr><td class="num">{r["year"]}</td>'
                              f'<td>{html.escape(peer["industry"])}（{peer["peers"]} 家）</td>'
                              + "".join(cells) + "</tr>")
    peer_rows = "".join(peer_rows_list)

    timeline_html = "".join(tl) or '<li><span class="t">缓存里没有这家公司的公告信号。</span></li>'

    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(result["name"])} · 联合档案</title>
<style>
body{{margin:0;background:#fbfaf7;color:#1c1c1c;font:15px/1.65 "Source Han Serif SC","Songti SC",Georgia,serif}}
.wrap{{max-width:1000px;margin:0 auto;padding:40px 26px 64px}}
h1{{font-size:28px;margin:0 0 4px}} .sub{{color:#6b6b6b;font-size:13px}}
.kpis{{display:grid;grid-template-columns:repeat(4,1fr);gap:11px;margin:22px 0 8px}}
.kpi{{background:#fff;border:1px solid #e3e0da;border-radius:6px;padding:12px}}
.kpi b{{display:block;font-size:23px;font-family:Georgia,serif}}
.kpi span{{color:#6b6b6b;font-size:11.5px}}
h2{{font-size:18px;margin:32px 0 6px;border-bottom:1px solid #e3e0da;padding-bottom:6px}}
h2 .n{{color:#8a6d3b;font-size:12px;font-weight:400;margin-left:8px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px;margin:8px 0}}
th,td{{border-bottom:1px solid #e3e0da;padding:6px 8px;text-align:left}}
th{{background:#f4f1ea;font-size:11.5px}} td.num,th.num{{text-align:right;font-variant-numeric:tabular-nums}}
ul.tl{{list-style:none;padding:0;margin:8px 0;font-size:12.5px}}
ul.tl li{{display:flex;gap:10px;padding:5px 0;border-bottom:1px dashed #eee;align-items:baseline}}
ul.tl .d{{color:#8a8a8a;font-variant-numeric:tabular-nums;min-width:82px}}
ul.tl .tag{{border:1px solid #ccc;border-radius:3px;padding:0 5px;font-size:11px;white-space:nowrap}}
ul.tl .t{{color:#333}}
.note{{background:#fff;border:1px solid #e3e0da;border-left:3px solid #8a6d3b;padding:12px 16px;margin:16px 0;font-size:13px}}
code{{background:#f0ede6;padding:1px 5px;border-radius:3px;font-size:12px}}
td .pc{{color:#8a8a8a;font-size:10.5px;margin-left:4px}}
footer{{margin-top:34px;color:#6b6b6b;font-size:11.5px;border-top:1px solid #e3e0da;padding-top:12px}}
</style></head><body><div class="wrap">
<h1>{html.escape(result["name"])} <span style="color:#8a8a8a;font-size:16px">{result["code"]}</span></h1>
<div class="sub">单公司联合档案 · 财报规则分 × 公告信号分 · {rows[0]["year"]}–{rows[-1]["year"]} ·
数据 v{config.VERSION}</div>
<div class="kpis">
<div class="kpi"><b>{latest["joint"]:.1f}</b><span>{latest["year"]} 合并分（财报 {latest["fin"]:.1f} / 公告 {latest["radar_raw"]:.0f}）</span></div>
<div class="kpi"><b>{peak["joint"]:.1f}</b><span>区间最高（{peak["year"]} 年）</span></div>
<div class="kpi"><b>{len(flagged)}</b><span>合并分 ≥32 的年度</span></div>
<div class="kpi"><b>{result["n_timeline"]}</b><span>区间内公告信号条数</span></div>
</div>

<h2>一、两条线按年<span class="n">红=财报规则分，绿=公告信号分</span></h2>
{_svg(rows)}
<p>窗口口径：{rows[0]["year"]}–{rows[-1]["year"]} 年，公告取"该年 1 月 1 日到次年 4 月 30 日"
——站在年报披露截止日能看到的全部公告。财报分<b>不含同业层</b>，与单机报告里的分数不完全一致。退市到老三板、资产规模
不足历史峰值 10% 的年度会被剔除——那种壳公司的比率没有解释力。</p>

<h2>二、逐年对照<span class="n">窗口内公告条数也能看出数据覆盖</span></h2>
<table><thead><tr><th class="num">年度</th><th class="num">财报分</th><th class="num">公告分</th>
<th class="num">合并分</th><th class="num">窗口公告</th><th>公告类别</th><th>财报主要命中</th></tr></thead>
<tbody>{"".join(trs)}</tbody></table>

<h2>三、同业位置<span class="n">同年同行业分位，与上面的分数口径无关</span></h2>
<table><thead><tr><th class="num">年度</th><th>行业</th><th class="num">毛利率</th>
<th class="num">净利率</th><th class="num">ROE</th><th class="num">营收增速</th></tr></thead>
<tbody>{peer_rows or '<tr><td colspan="6">没有同业基准（该年市场数据缺失，或行业样本不足 8 家）</td></tr>'}</tbody></table>
<p>每格是"本公司的值（在同行里的百分位）"，百分位越高表示比越多同行高。ROE 用期末母公司
权益近似，与同行业加权平均 ROE 口径略有差别；分位数只说明位置，不说明好坏——白酒的毛利率
第 90 百分位是工艺，贸易公司的第 90 百分位就是异常。财报分本身<b>不含</b>这一层，
所以两列数字不能互相解释，只能互相参照。</p>

<h2>四、信号时间线<span class="n">最近的 {len(result["timeline"])} 条</span></h2>
<ul class="tl">{timeline_html}</ul>

<div class="note">
<b>怎么用这份档案。</b>先看合并分哪些年越过 32，再对照右边两列找原因：是财报比率出了问题，
还是监管在问。两者同时高的年份优先复核；只有公告响、财报干净的年份（如獐子岛 2016）
说明问题可能还没进报表。<br><br>
<b>它不能证明什么。</b>公告缓存只覆盖已抓取的公司，未抓取的公司这里显示 0 条，不等于没公告；
财报分关掉了同业层，行业龙头的相对异常看不到；分数是线索，不是结论。
</div>
<footer>生成：<code>python -m finhunter dossier {result["code"]}</code> ·
财报规则 {len(rules.RULES)} 条 · 公告词典
{len(dictionary.CATEGORIES)} 类 · 不构成投资建议<br>
同类证据：<a href="joint.html">双证据联合判断</a> ·
<a href="signals_audit.html">公告词典逐类审计</a> ·
<a href="signal_weights.html">权重扫描</a> ·
<a href="watch.html">关注名单变动</a></footer>
</div></body></html>"""


def render_markdown(result: dict) -> str:
    lines = [f'# {result["name"]}（{result["code"]}）联合档案', "",
             "| 年度 | 财报分 | 公告分 | 合并分 | 窗口公告 |", "|---|---:|---:|---:|---:|"]
    for r in result["rows"]:
        lines.append(f'| {r["year"]} | {r["fin"]:.1f} | {r["radar_raw"]:.0f} | {r["joint"]:.1f} | {r["ann"]} |')
    peer_rows = [r for r in result["rows"] if r.get("peer")]
    if peer_rows:
        lines += ["", "同业位置（同年同行业分位）：", "",
                  "| 年度 | 行业 | 毛利率 | 净利率 | ROE | 营收增速 |", "|---|---|---:|---:|---:|---:|"]
        for r in peer_rows:
            peer = r["peer"]
            by = {it["metric"]: it for it in peer["items"]}
            cells = []
            for key in ("gross_margin", "net_margin", "roe", "rev_growth"):
                it = by.get(key)
                cells.append(f'{it["value"]:.1f}（P{it["pct"]:.0f}）' if it and it["pct"] is not None
                             else (f'{it["value"]:.1f}' if it else "—"))
            lines.append(f'| {r["year"]} | {peer["industry"]}（{peer["peers"]} 家） | ' + " | ".join(cells) + " |")
    lines += ["", f'信号时间线（最近 {len(result["timeline"])} 条）：', ""]
    for ev in result["timeline"][:30]:
        lines.append(f'- {ev["date"]} {dictionary.CATEGORIES[ev["cat"]]["name"]} '
                     f'{ev["weight"]:.0f} · {ev["title"][:70]}')
    return "\n".join(lines) + "\n"


def write(result: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, f'dossier_{result["code"]}')
    paths = {"html": base + ".html", "md": base + ".md", "json": base + ".json"}
    with open(paths["html"], "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_html(result))
    with open(paths["md"], "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_markdown(result))
    with open(paths["json"], "w", encoding="utf-8", newline="\n") as fh:
        json.dump({k: v for k, v in result.items() if k != "cache_dir"}, fh,
                  ensure_ascii=False, indent=1)
    return paths
