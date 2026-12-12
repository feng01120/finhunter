"""报告层：把 ScanResult 渲染成自包含 HTML。

设计取舍：
- 不依赖任何 CDN、字体文件或外部脚本，双击即可离线打开——投研/尽调常在隔离网络里做；
- 图表全部是 Python 直接生成的内联 SVG，零前端依赖，也就不存在"截图能看、打印变形"的问题；
- 每一个数字都能在页面上追到它的来源，靠的是"证据 → 公式 → 核查方向"三段式卡片；
- 主要结论放在首屏，长明细折叠，避免读者在三千字里找一句话。
"""

from __future__ import annotations

import html
import os
from datetime import datetime

from . import config
from . import metrics as M
from .engine import MODEL_POINTS, ScanResult
from .industry import IndustryBench
from .normalize import YearPanel

CAT_COLORS = {
    "现金与债务": "#2d6cdf",
    "收入质量": "#8e44ad",
    "存货与资产": "#16a085",
    "利润结构": "#d35400",
    "勾稽关系": "#c0392b",
    "同业相对": "#0f766e",
    "其他": "#7f8c8d",
}

LAYER_COLORS = {"model": "#2d6cdf", "structure": "#8e44ad", "articulation": "#c0392b"}
LAYER_NAMES = {"model": "学术模型", "structure": "结构红旗", "articulation": "勾稽审计"}


def _e(s) -> str:
    return html.escape(str(s))


def _yi(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v / 1e8:,.2f}"


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.2f}%"


def _conf_key(level: str) -> str:
    return {"高": "high", "中": "mid", "低": "low"}.get(level, "mid")


def fmt_comp(key: str, v) -> str:
    """把模型分项格式化成财务口径，而不是裸露的浮点数。

    规则：金额（>100 万）转亿元；带"率/占比/同比/分位"字样的转百分比；
    其余比值保留 3 位；0/1 的布尔项直接打勾叉。
    """
    if v is None:
        return "—"
    if isinstance(v, str):
        return v
    if key.strip().endswith((">0", ">净利润", "下降", "上升", "未增发股份")):
        return "通过" if v else "未通过"
    if abs(v) >= 1e6:
        return f"{v / 1e8:,.2f} 亿元"
    if any(k in key for k in ("率", "占比", "同比", "分位")):
        return f"{v * 100:.2f}%"
    if abs(v) >= 100:
        return f"{v:,.1f}"
    return f"{v:.3f}"


# ---------------------------------------------------------------- SVG
def svg_gauge(score: float, color: str, level: str) -> str:
    r = 54
    circ = 2 * 3.1415926 * r
    filled = circ * min(score, 100) / 100
    return f"""
<svg viewBox="0 0 150 150" width="160" height="160" role="img" aria-label="风险分 {score}，{_e(level)}">
  <circle cx="75" cy="75" r="{r}" fill="none" stroke="rgba(255,255,255,.14)" stroke-width="13"/>
  <circle cx="75" cy="75" r="{r}" fill="none" stroke="{color}" stroke-width="13"
          stroke-linecap="round" stroke-dasharray="{filled:.1f} {circ:.1f}"
          transform="rotate(-90 75 75)"/>
  <text x="75" y="72" text-anchor="middle" font-size="38" font-weight="800" fill="#fff">{score:.0f}</text>
  <text x="75" y="94" text-anchor="middle" font-size="11" fill="rgba(255,255,255,.65)">/ 100</text>
</svg>"""


def svg_radar(cat_scores: dict[str, float]) -> str:
    cats = [c for c in CAT_COLORS if c in ("现金与债务", "收入质量", "存货与资产", "利润结构", "勾稽关系", "同业相对")]
    n = len(cats)
    cx, cy, R = 190, 148, 92
    maxv = 22.0

    def point(i, ratio):
        import math
        ang = -math.pi / 2 + 2 * math.pi * i / n
        return cx + R * ratio * math.cos(ang), cy + R * ratio * math.sin(ang)

    rings = "".join(
        '<polygon points="{}" fill="none" stroke="#e6ebf2" stroke-width="1"/>'.format(
            " ".join(f"{x:.1f},{y:.1f}" for x, y in (point(i, k) for i in range(n))))
        for k in (0.25, 0.5, 0.75, 1.0)
    )
    axes, labels = [], []
    for i, c in enumerate(cats):
        x, y = point(i, 1.0)
        axes.append(f'<line x1="{cx}" y1="{cy}" x2="{x:.1f}" y2="{y:.1f}" stroke="#e6ebf2"/>')
        lx, ly = point(i, 1.19)
        anchor = "middle" if abs(lx - cx) < 6 else ("start" if lx > cx else "end")
        labels.append(f'<text x="{lx:.1f}" y="{ly + 4:.1f}" font-size="10.5" fill="#5b6675" '
                      f'text-anchor="{anchor}">{_e(c)}</text>')
    vals = [point(i, min(cat_scores.get(c, 0.0) / maxv, 1.0)) for i, c in enumerate(cats)]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in vals)
    dots = "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="#2d6cdf"/>' for x, y in vals)
    return f"""
<svg viewBox="0 0 380 300" width="100%" style="max-width:360px" role="img" aria-label="风险维度雷达图">
  {rings}{''.join(axes)}
  <polygon points="{poly}" fill="rgba(45,108,223,.16)" stroke="#2d6cdf" stroke-width="2"/>
  {dots}{''.join(labels)}
</svg>"""


def svg_trend(panels: list[YearPanel], years: int = 7) -> str:
    ps = panels[-years:]
    if len(ps) < 2:
        return ""
    w, h, pad_l, pad_b, pad_t = 640, 230, 54, 26, 36
    series = [
        ("营业收入", [p["revenue"] for p in ps], "#2d6cdf"),
        ("净利润", [p["net_profit"] for p in ps], "#16a085"),
        ("经营现金流", [p["cfo"] for p in ps], "#d35400"),
    ]
    allv = [v for _, vs, _ in series for v in vs if v is not None]
    if not allv:
        return ""
    lo, hi = min(allv + [0.0]), max(allv + [0.0])
    span = (hi - lo) or 1.0
    n = len(ps)
    step = (w - pad_l - 16) / max(n - 1, 1)

    def y(v):
        return pad_t + (h - pad_t - pad_b) * (1 - (v - lo) / span)

    grid = []
    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        val = lo + span * frac
        gy = y(val)
        grid.append(f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w - 16}" y2="{gy:.1f}" stroke="#eef2f6"/>')
        grid.append(f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" font-size="10" fill="#9aa5b4" '
                    f'text-anchor="end">{val / 1e8:,.0f}</text>')

    lines = []
    for name, vs, color in series:
        pts = [(pad_l + i * step, y(v)) for i, v in enumerate(vs) if v is not None]
        if len(pts) < 2:
            continue
        d = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{yy:.1f}" for i, (x, yy) in enumerate(pts))
        lines.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2.2" stroke-linejoin="round"/>')
        for x, yy in pts:
            lines.append(f'<circle cx="{x:.1f}" cy="{yy:.1f}" r="2.8" fill="{color}"/>')

    xlabels = "".join(
        f'<text x="{pad_l + i * step:.1f}" y="{h - 8}" font-size="10" fill="#9aa5b4" '
        f'text-anchor="middle">{p.year}</text>' for i, p in enumerate(ps)
    )
    legend = "".join(
        f'<rect x="{pad_l + i * 90}" y="4" width="10" height="10" rx="2" fill="{c}"/>'
        f'<text x="{pad_l + i * 90 + 15}" y="13" font-size="11" fill="#5b6675">{_e(nm)}</text>'
        for i, (nm, _, c) in enumerate(series)
    )
    return f"""
<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="近年营收/净利/经营现金流趋势">
  {legend}{''.join(grid)}{''.join(lines)}{xlabels}
  <text x="10" y="{h / 2:.0f}" font-size="10" fill="#9aa5b4" transform="rotate(-90 10 {h / 2:.0f})"
        text-anchor="middle">亿元</text>
</svg>"""


def svg_waterfall(items: list[dict], total: float) -> str:
    """评分构成瀑布：把 100 分拆成一条彩色堆叠条，谁贡献了多少一目了然。"""
    w, h = 640, 46
    pad = 12          # 左右留白，避免刻度文字被 SVG 边界裁掉
    inner = w - 2 * pad
    x = float(pad)
    segs, ticks = [], []
    counts: dict[str, int] = {}
    for it in items:
        width = max(it["pts"], 0) / 100.0 * inner
        color = LAYER_COLORS.get(it["layer"], "#7f8c8d")
        counts[color] = counts.get(color, 0) + 1
        segs.append(f'<rect x="{x:.1f}" y="6" width="{max(width, 1.2):.1f}" height="22" rx="2" fill="{color}" '
                    f'opacity="{0.95 - 0.07 * (counts[color] - 1):.2f}"><title>{_e(it["label"])} +{it["pts"]:.1f}</title></rect>')
        x += width
    rest = max(0.0, 100.0 - (x - pad) * 100 / inner)
    if rest > 0.5:
        segs.append(f'<rect x="{x:.1f}" y="6" width="{rest / 100.0 * inner:.1f}" height="22" rx="2" fill="#edf1f6"/>')
    for v in (0, 25, 50, 75, 100):
        px = pad + v / 100.0 * inner
        anchor = "start" if v == 0 else ("end" if v == 100 else "middle")
        ticks.append(f'<text x="{px:.0f}" y="42" font-size="9.5" fill="#9aa5b4" text-anchor="{anchor}">{v}</text>')
    return f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="评分构成">{ "".join(segs) }{ "".join(ticks) }</svg>'


# ---------------------------------------------------------------- 组件
def _bar(label: str, value: float, cap: float, color: str) -> str:
    ratio = min(value / cap, 1.0) * 100
    return f"""
<div class="bar-row">
  <div class="bar-label">{_e(label)}</div>
  <div class="bar-track"><div class="bar-fill" style="width:{ratio:.1f}%;background:{color}"></div></div>
  <div class="bar-value">{value:.1f} <span>/ {cap:.0f}</span></div>
</div>"""


def contributions(res: ScanResult) -> list[dict]:
    """把总分拆成可归因的贡献项，处理封顶后的等比例缩放。"""
    items: list[dict] = []
    for m in res.model_results:
        pts = MODEL_POINTS.get(m.verdict, 0.0)
        if pts > 0:
            items.append({"label": m.name, "pts": pts, "layer": "model"})

    def add_layer(hits, layer, cap):
        raw = [{"label": f"{h.name}", "pts": h.weight, "layer": layer} for h in hits]
        s = sum(i["pts"] for i in raw)
        if s > cap and s > 0:
            k = cap / s
            for i in raw:
                i["pts"] *= k
        items.extend(raw)

    add_layer([h for h in res.rule_hits if h.layer == "structure"], "structure", config.LAYER_CAPS["structure"])
    add_layer([h for h in res.rule_hits if h.layer == "articulation"], "articulation", config.LAYER_CAPS["articulation"])
    return sorted(items, key=lambda x: -x["pts"])


def _industry_table(res: ScanResult, cur: YearPanel, bench: IndustryBench | None) -> str:
    if not bench or not bench.loaded or not res.industry:
        return ""
    ind = res.industry
    rows = []

    def row(label, my_val, metric, as_pct=False, note=""):
        med = bench.median(ind, metric)
        pct = bench.percentile(ind, metric, my_val * 100 if as_pct and my_val is not None else my_val)
        if my_val is None or med is None:
            return
        my_s = f"{my_val * 100:.2f}%" if as_pct else f"{my_val:.2f}"
        med_s = f"{med:.2f}%" if as_pct else f"{med:.2f}"
        p = pct if pct is not None else 0
        cls = "hi" if p >= 90 else ("lo" if p <= 10 else "")
        rows.append(f"""
        <tr>
          <th>{_e(label)}</th>
          <td class="num strong">{my_s}</td>
          <td class="num">{med_s}</td>
          <td class="num">{p:.0f}%</td>
          <td><div class="mini-track"><div class="mini-fill {cls}" style="width:{max(min(p, 100), 2):.1f}%"></div></div></td>
          <td class="muted">{_e(note)}</td>
        </tr>""")

    gm = M.gross_margin(cur)
    row("毛利率", gm, "gross_margin", True, "超额毛利需有品牌或技术壁垒支撑")
    row("归母净利率", M.net_margin(cur), "net_margin", True, "")
    roe = cur["roe"]
    row("加权ROE", roe / 100 if roe is not None else None, "roe", True, "")
    row("经营现金流/净利润", M.ocf_to_ni(cur), "ocf_to_eps", False, "低于同行意味着利润含金量差")

    if not rows:
        return ""
    return f"""
<section class="card" id="industry">
  <h2>同业对照 <span class="h2sub">行业：{_e(ind)} · 样本 {res.industry_peers} 家</span></h2>
  <p class="lead">所有绝对阈值都受行业影响：白酒的存货周转和服装的存货周转不是一回事。
  下表把这家公司放回同行里，看它到底站在什么位置。</p>
  <table class="cmp">
    <thead><tr><th>指标</th><th class="num">本公司</th><th class="num">行业中位数</th><th class="num">行业分位</th><th style="width:132px">位置</th><th style="min-width:220px">说明</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
  <p class="foot-note">分位越高表示数值越大。制造业与金融业不宜横向比较，本表已剔除金融业样本。</p>
</section>"""


# ---------------------------------------------------------------- 主体
def render(res: ScanResult, panels: list[YearPanel], bench: IndustryBench | None = None,
           prev: ScanResult | None = None, robustness: dict | None = None) -> str:
    robust_chip = ""
    if robustness:
        stable = robustness.get("same_band", 1.0)
        rcol = "#27ae60" if stable >= 0.95 else ("#e67e22" if stable >= 0.7 else "#c0392b")
        robust_chip = (
            f'<span class="conf" style="border-color:{rcol};color:{rcol}">'
            f'±{robustness.get("noise", 0.05) * 100:.0f}% 噪声 '
            f'{robustness.get("p05", 0):.0f}–{robustness.get("p95", 0):.0f}'
            f' · 等级稳定 {stable * 100:.0f}%</span>'
        )

    hist = [p for p in panels if p.year <= res.year]
    cur = hist[-1] if hist else panels[-1]
    hits_sorted = sorted(res.rule_hits, key=lambda h: -h.weight)

    # ---- 评分构成
    items = contributions(res)
    waterfall = svg_waterfall(items, res.score)
    contrib_rows = ""
    for it in items[:12]:
        color = LAYER_COLORS.get(it["layer"], "#7f8c8d")
        contrib_rows += (f'<li><span class="dot" style="background:{color}"></span>'
                         f'<span class="cname">{_e(it["label"])}</span>'
                         f'<span class="cnum">+{it["pts"]:.1f}</span></li>')
    if not items:
        contrib_rows = '<li class="empty-li">未产生任何计分项</li>'

    # 结构层命中合计若超过封顶，各项按比例折算，必须显式说明，否则读者会疑惑"权重 8 怎么只加 5.1"
    struct_raw = sum(h.weight for h in res.rule_hits if h.layer == "structure")
    cap_note = ""
    if struct_raw > config.LAYER_CAPS["structure"]:
        cap_note = (f'结构层命中合计 {struct_raw:.0f} 分，超过 40 分上限，'
                    f'下方各项已按 40/{struct_raw:.0f} 等比例折算')

    # ---- 模型表
    model_rows = ""
    for m in res.model_results:
        cls = {"异常": "bad", "关注": "warn", "正常": "ok", "无法计算": "na"}.get(m.verdict, "na")
        comps = "".join(
            f'<div class="kv"><em>{_e(k)}</em><b>{_e(fmt_comp(k, v))}</b></div>'
            for k, v in m.components.items()
        )
        model_rows += f"""
        <div class="model">
          <div class="model-head">
            <div>
              <h4>{_e(m.name)}</h4>
              <div class="sub">{_e(m.reference)}</div>
            </div>
            <div class="model-metric"><b>{'—' if m.value is None else f'{m.value:,.2f}'}</b>
              <span class="tag {cls}">{_e(m.verdict)}</span></div>
          </div>
          <p class="model-detail">{_e(m.detail)}</p>
          <details><summary>展开 {len(m.components)} 项分项</summary><div class="comps">{comps}</div></details>
        </div>"""

    # ---- 规则卡片（按类别分组）
    groups: dict[str, list] = {}
    for h in hits_sorted:
        groups.setdefault(h.category, []).append(h)
    rule_html = ""
    if not groups:
        rule_html = '<p class="empty">本期未触发任何结构与勾稽类红旗规则。</p>'
    for cat, hs in groups.items():
        color = CAT_COLORS.get(cat, "#7f8c8d")
        cards = ""
        for h in hs:
            ev = "".join(f"<tr><th>{_e(k)}</th><td>{_e(v)}</td></tr>" for k, v in h.evidence.items())
            cards += f"""
            <article class="rule">
              <header>
                <span class="dot" style="background:{color}"></span>
                <h4>{_e(h.name)}</h4>
                <span class="rid">{_e(h.rule_id)}</span>
                <span class="weight">+{h.weight:.0f}</span>
              </header>
              <p class="detail">{_e(h.detail)}</p>
              <details open><summary>证据与核查方向</summary>
                <table class="ev">{ev}</table>
                <p class="advice"><b>核查方向：</b>{_e(h.advice)}</p>
              </details>
            </article>"""
        rule_html += f"""
        <div class="cat-block">
          <h3 class="cat-title"><span class="dot" style="background:{color}"></span>{_e(cat)}
            <span class="cat-count">{len(hs)} 条 · 合计 {sum(h.weight for h in hs):.0f} 分</span></h3>
          {cards}
        </div>"""

    # ---- 与上期对比
    delta_html = ""
    if prev is not None and prev.year != res.year:
        cur_ids = {h.rule_id for h in res.rule_hits}
        prev_ids = {h.rule_id for h in prev.rule_hits}
        new = [h for h in res.rule_hits if h.rule_id not in prev_ids]
        gone = [h for h in prev.rule_hits if h.rule_id not in cur_ids]
        d = res.score - prev.score
        trend = "上升" if d > 0 else ("下降" if d < 0 else "持平")
        new_s = "、".join(f"{h.name}（+{h.weight:.0f}）" for h in new) or "无"
        gone_s = "、".join(f"{h.name}（{h.weight:.0f}）" for h in gone) or "无"
        delta_html = f"""
        <div class="delta">
          <div class="delta-score">较 {prev.year} 年 {d:+.1f} 分（{trend}）</div>
          <div class="delta-body">
            <p><b>新增红旗：</b>{_e(new_s)}</p>
            <p><b>消失红旗：</b>{_e(gone_s)}</p>
          </div>
        </div>"""

    # ---- 指标表
    indicator_rows = ""
    for label, key, kind in [
        ("营业收入", "revenue", "money"), ("净利润", "net_profit", "money"),
        ("经营现金流", "cfo", "money"), ("货币资金", "cash", "money"),
        ("应收账款", "ar", "money"), ("存货", "inventory", "money"),
        ("总资产", "total_assets", "money"),
        ("资产负债率", "debt_ratio", "pct"), ("毛利率", "gross_margin", "pct10"),
    ]:
        cells = ""
        for p in hist[-6:]:
            if kind == "money":
                cells += f"<td class='num'>{_yi(p[key])}</td>"
            elif kind == "pct":
                cells += f"<td class='num'>{_pct(p[key] / 100 if p[key] is not None else None)}</td>"
            else:
                cells += f"<td class='num'>{'—' if p[key] is None else f'{p[key]:.2f}%'}</td>"
        indicator_rows += f"<tr><th>{_e(label)}</th>{cells}</tr>"
    year_heads = "".join(f"<th>{p.year}</th>" for p in hist[-6:])

    notes = "".join(f"<li>{_e(n)}</li>" for n in res.notes)
    if bench is not None and not res.industry:
        notes += ("<li>该公司未出现在当年的全 A 股业绩报表样本中（常见于已退市、暂停上市或行业字段缺失），"
                  "本次未启用同业相对规则，结论仅基于绝对阈值与学术模型。</li>")
    elif bench is None:
        notes += "<li>本次运行未构建同业基准（--no-bench），结论仅基于绝对阈值与学术模型。</li>"
    notes_block = f'<ul class="notes">{notes}</ul>' if notes else ""
    industry_block = _industry_table(res, cur, bench)
    radar = svg_radar(res.category_scores)
    trend = svg_trend(hist)
    gauge = svg_gauge(res.score, res.color, res.level)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    tier_desc = {50: "高危", 32: "可疑", 20: "关注"}.get(
        max(t for t, *_ in config.RISK_BANDS if res.score >= t), "低风险")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(res.name)}（{_e(res.code)}）{res.year} 财报舞弊风险扫描 · FinHunter</title>
<style>
:root{{--ink:#16202c;--muted:#6b7686;--line:#e5eaf1;--bg:#f5f7fa;--card:#fff;--accent:#2d6cdf}}
*{{box-sizing:border-box}}
html{{scroll-behavior:smooth}}
body{{margin:0;background:var(--bg);color:var(--ink);font-size:14px;line-height:1.7;
 font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans GB",system-ui,-apple-system,sans-serif;
 -webkit-font-smoothing:antialiased}}
.nav{{position:sticky;top:0;z-index:50;background:rgba(18,35,61,.96);color:#cfe0f4;
 backdrop-filter:blur(8px);border-bottom:1px solid rgba(255,255,255,.08)}}
.nav-inner{{max-width:1080px;margin:0 auto;padding:9px 20px;display:flex;align-items:center;gap:18px;flex-wrap:wrap}}
.brand{{font-weight:800;letter-spacing:.5px;color:#fff;font-size:14px}}
.brand span{{color:#6ea8ff}}
.nav-co{{font-size:12.5px;color:#9fb6d4}}
.nav-links{{margin-left:auto;display:flex;gap:4px;flex-wrap:wrap}}
.nav-links a{{color:#cfe0f4;text-decoration:none;font-size:12.5px;padding:4px 9px;border-radius:6px}}
.nav-links a:hover{{background:rgba(255,255,255,.1);color:#fff}}
.nav-score{{font-weight:800;color:#fff;font-size:13px;padding:2px 10px;border-radius:999px}}
.wrap{{max-width:1080px;margin:0 auto;padding:22px 20px 70px}}
.hero{{background:linear-gradient(135deg,#12233d 0%,#1d3a63 52%,#255586 100%);color:#fff;
 border-radius:18px;padding:28px 30px;display:flex;gap:30px;align-items:center;flex-wrap:wrap;
 box-shadow:0 10px 30px rgba(18,35,61,.18)}}
.hero h1{{margin:0 0 8px;font-size:27px;letter-spacing:.4px}}
.hero .meta{{color:#a9c0dc;font-size:12.5px;line-height:1.9}}
.hero .score-area{{display:flex;align-items:center;gap:20px;margin-left:auto}}
.hero .verdict{{max-width:340px;font-size:13px;color:#d9e5f4;line-height:1.75}}
.pill{{display:inline-block;padding:3px 12px;border-radius:999px;font-size:12.5px;font-weight:700;color:#fff;margin-right:8px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px 24px;margin-top:18px;
 scroll-margin-top:64px;box-shadow:0 1px 2px rgba(18,32,45,.04)}}
.card>h2{{margin:0 0 6px;font-size:17px;display:flex;align-items:center;gap:9px;flex-wrap:wrap}}
.card>h2::before{{content:"";width:4px;height:17px;border-radius:2px;background:var(--accent)}}
.h2sub{{font-size:12px;color:var(--muted);font-weight:400}}
.lead{{margin:6px 0 16px;font-size:13px;color:var(--muted)}}
.grid2{{display:grid;grid-template-columns:1.15fr .85fr;gap:26px;align-items:start}}
@media (max-width:860px){{.grid2{{grid-template-columns:1fr}} .hero .score-area{{margin-left:0}}}}
.bar-row{{display:grid;grid-template-columns:92px 1fr 86px;align-items:center;gap:10px;margin:10px 0}}
.bar-label{{font-size:12px;color:var(--muted)}}
.bar-track{{height:9px;background:#eef2f7;border-radius:6px;overflow:hidden}}
.bar-fill{{height:100%;border-radius:6px;transition:width .4s ease}}
.bar-value{{font-size:12px;color:var(--ink);text-align:right;font-variant-numeric:tabular-nums}}
.bar-value span{{color:#9aa5b4}}
.contrib{{list-style:none;margin:14px 0 0;padding:0}}
.contrib li{{display:flex;align-items:center;gap:8px;padding:5px 0;border-bottom:1px dashed #f0f3f8;font-size:12.5px}}
.contrib .dot{{width:8px;height:8px;border-radius:50%;flex:none}}
.contrib .cname{{flex:1;color:#3d4a5c}}
.contrib .cnum{{font-weight:700;color:#c0392b;font-variant-numeric:tabular-nums}}
.empty-li{{color:#9aa5b4}}
.model{{border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:12px}}
.model-head{{display:flex;align-items:flex-start;gap:12px}}
.model-head h4{{margin:0;font-size:14.5px}}
.model-metric{{margin-left:auto;text-align:right;white-space:nowrap}}
.model-metric b{{font-size:17px;font-variant-numeric:tabular-nums;margin-right:8px}}
.model-detail{{margin:8px 0 6px;font-size:13px}}
details{{margin-top:6px}}
summary{{cursor:pointer;font-size:12px;color:var(--accent);outline:none;user-select:none}}
summary::-webkit-details-marker{{color:#9ab}}
.comps{{display:flex;flex-wrap:wrap;gap:7px;margin-top:9px}}
.kv{{font-size:11.5px;background:#f6f9fc;border:1px solid var(--line);border-radius:7px;padding:3px 8px;color:#3d4a5c}}
.conf{{display:inline-block;font-size:11.5px;font-weight:700;padding:2px 9px;border-radius:999px;margin-left:8px;border:1px solid}}
.conf-high{{color:#7ce0a6;border-color:#2f7a52;background:rgba(39,174,96,.16)}}
.conf-mid{{color:#ffd479;border-color:#8a6a20;background:rgba(241,196,15,.16)}}
.conf-low{{color:#ff9a8a;border-color:#8a3a2c;background:rgba(192,57,43,.18)}}
.conf-reasons{{font-size:11.5px;color:#93a8c2;margin-top:8px;line-height:1.6}}
.kv em{{font-style:normal;color:#8b96a6;margin-right:5px}}
.kv b{{font-variant-numeric:tabular-nums}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
thead th{{background:#fafbfd;color:var(--muted);font-weight:600;font-size:12px}}
.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.strong{{font-weight:700}}
.muted{{color:#9aa5b4;font-size:12px}}
.sub{{font-size:11px;color:#9aa5b4;margin-top:2px}}
.tag{{display:inline-block;padding:1px 9px;border-radius:999px;font-size:11.5px;font-weight:700}}
.tag.bad{{background:#fdecea;color:#c0392b}}
.tag.warn{{background:#fef4e6;color:#c8761a}}
.tag.ok{{background:#e9f7ef;color:#1e8449}}
.tag.na{{background:#eef1f5;color:#7f8c8d}}
.cat-block{{margin-top:20px}}
.cat-title{{display:flex;align-items:center;gap:8px;font-size:14px;margin:0 0 10px}}
.cat-title .dot{{width:9px;height:9px;border-radius:50%}}
.cat-count{{font-size:11.5px;color:#9aa5b4;font-weight:400}}
.rule{{border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:11px;background:#fff}}
.rule header{{display:flex;align-items:center;gap:9px;flex-wrap:wrap}}
.rule h4{{margin:0;font-size:14px}}
.rule .dot{{width:8px;height:8px;border-radius:50%;flex:none}}
.rid{{font-size:10.5px;color:#9aa5b4;border:1px solid var(--line);border-radius:4px;padding:0 5px;font-family:ui-monospace,Menlo,Consolas,monospace}}
.weight{{margin-left:auto;font-size:12.5px;color:#c0392b;font-weight:800;font-variant-numeric:tabular-nums}}
.rule .detail{{margin:9px 0 4px;font-size:13px}}
table.ev{{font-size:12px;margin-top:8px}}
table.cmp td:first-child, table.cmp th:first-child, table.cmp th{{white-space:nowrap}}
table.ev th{{width:150px;color:#7c8798;font-weight:500;border-bottom:1px dashed #eef2f6;background:none}}
table.ev td{{border-bottom:1px dashed #eef2f6;font-variant-numeric:tabular-nums}}
.advice{{margin:9px 0 0;font-size:12.5px;color:#3d4a5c;background:#f7fafd;border-left:3px solid #cfdcec;padding:8px 11px;border-radius:0 7px 7px 0}}
.notes{{margin:0;padding:10px 14px 10px 30px;color:#7a5a00;font-size:12.5px;background:#fffaf0;border:1px solid #ffe9b3;border-radius:9px;line-height:1.9}}
.empty{{color:var(--muted);font-size:13px}}
.delta{{display:flex;gap:20px;align-items:center;background:#f8fafd;border:1px solid var(--line);border-radius:11px;padding:13px 16px;margin-bottom:14px;flex-wrap:wrap}}
.delta-score{{font-size:19px;font-weight:800;font-variant-numeric:tabular-nums}}
.delta-body{{font-size:12.5px;color:#3d4a5c}}
.delta-body p{{margin:3px 0}}
.cmp th{{width:130px}}
.mini-track{{height:7px;background:#eef2f7;border-radius:5px;overflow:hidden}}
.mini-fill{{height:100%;background:#b9c8dd;border-radius:5px}}
.mini-fill.hi{{background:#c0392b}}
.mini-fill.lo{{background:#e67e22}}
.foot-note{{font-size:11.5px;color:#9aa5b4;margin:12px 0 0}}
.foot{{margin-top:28px;color:#9aa5b4;font-size:11.5px;text-align:center;line-height:1.9}}
@media print{{
 .nav{{display:none}} body{{background:#fff}} .card{{box-shadow:none;break-inside:avoid}}
 .hero{{box-shadow:none}} details[open] summary{{display:none}} a{{color:inherit;text-decoration:none}}
}}
</style>
</head>
<body>

<nav class="nav">
  <div class="nav-inner">
    <div class="brand">Fin<span>Hunter</span></div>
    <div class="nav-co">{_e(res.name)} {_e(res.code)} · {res.year} 年报</div>
    <div class="nav-links">
      <a href="#overview">概览</a><a href="#score">评分构成</a>{'<a href="#industry">同业对照</a>' if res.industry else ''}
      <a href="#model">学术模型</a><a href="#rules">红旗规则</a><a href="#trend">趋势</a><a href="#notes">说明</a>
    </div>
    <div class="nav-score" style="background:{res.color}">{res.score:.0f} · {_e(res.level)}</div>
  </div>
</nav>

<div class="wrap">

  <section class="hero" id="overview">
    <div>
      <h1>{_e(res.name)} <span style="font-size:15px;color:#a9c0dc">（{_e(res.code)}）</span></h1>
      <div class="meta">
        {res.year} 年度报告 · 扫描于 {generated} · 关键科目覆盖率 {res.data_completeness:.0%}
        {(' · 行业：' + _e(res.industry)) if res.industry else ''}
      </div>
      <div style="margin-top:14px">
        <span class="pill" style="background:{res.color}">{_e(res.level)}</span>
        <span class="conf conf-{_conf_key(res.confidence)}">结论可信度 {_e(res.confidence)}</span>
        {robust_chip}
        <span style="font-size:12.5px;color:#a9c0dc">命中 {len(res.rule_hits)} 条红旗 · 触发档位线 {tier_desc}</span>
      </div>
      {f'<div class="conf-reasons">{"；".join(_e(x) for x in res.confidence_reasons)}</div>' if res.confidence_reasons else ''}
    </div>
    <div class="score-area">
      {gauge}
      <div class="verdict">{_e(res.meaning)}</div>
    </div>
  </section>

  <section class="card" id="score">
    <h2>评分构成 <span class="h2sub">这 {res.score:.0f} 分是怎么来的</span></h2>
    <p class="lead">三层证据各自封顶后相加：学术模型 40 + 结构红旗 40 + 勾稽审计 20。任何单一层都无法独自把分数推满。</p>
    {waterfall}
    {f'<p class="foot-note">{cap_note}</p>' if cap_note else ''}
    <div class="grid2" style="margin-top:18px">
      <div>
        {_bar("学术模型层", res.layer_scores["model"], config.LAYER_CAPS["model"], LAYER_COLORS["model"])}
        {_bar("结构红旗层", res.layer_scores["structure"], config.LAYER_CAPS["structure"], LAYER_COLORS["structure"])}
        {_bar("勾稽审计层", res.layer_scores["articulation"], config.LAYER_CAPS["articulation"], LAYER_COLORS["articulation"])}
        <ul class="contrib">{contrib_rows}</ul>
      </div>
      <div style="text-align:center">{radar}</div>
    </div>
  </section>

  {industry_block}

  <section class="card" id="model">
    <h2>学术模型 <span class="h2sub">四个被广泛引用的舞弊与困境模型</span></h2>
    {model_rows}
  </section>

  <section class="card" id="rules">
    <h2>红旗规则 <span class="h2sub">命中 {len(res.rule_hits)} 条，按类别归并</span></h2>
    {delta_html}
    {rule_html}
  </section>

  <section class="card" id="trend">
    <h2>近年关键指标</h2>
    {trend}
    <table style="margin-top:12px">
      <thead><tr><th>指标（亿元）</th>{year_heads}</tr></thead>
      <tbody>{indicator_rows}</tbody>
    </table>
  </section>

  <section class="card" id="notes">
    <h2>数据与模型说明</h2>
    {notes_block}
    <p style="font-size:12.5px;color:#5b6675;margin:10px 0 0">
      数据来源：东方财富公开 F10 财务数据接口与业绩报表接口，口径为最新披露（可能包含追溯重述）。
      因此本报告衡量的是"把报表摆在面前时能否定位异常科目"的识别力，不构成对未来的预测，
      也不构成任何投资建议。所有结论均可在上方证据表格中回溯到原始数字，建议结合审计报告、
      银行函证与原始凭证交叉验证。
    </p>
  </section>

  <div class="foot">
    FinHunter {config.VERSION} · 开源财务舞弊风险扫描引擎 · 生成于 {generated}
  </div>
</div>
</body>
</html>"""


def save(res: ScanResult, panels: list[YearPanel], path: str,
         bench: IndustryBench | None = None, prev: ScanResult | None = None,
         robustness: dict | None = None) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(render(res, panels, bench=bench, prev=prev, robustness=robustness))
    return path


def render_watch(rows: list[dict], title: str = "关注名单变动") -> str:
    """监控页：只讲变化，不讲全量。首次出现的公司单独标出。"""
    has_ann = any("radar" in r for r in rows)
    body = ""
    for r in rows:
        delta = r["delta"]
        if r["is_new"]:
            change = '<span class="tag new">首次纳入</span>'
            score_cell = f'<b style="font-size:16px">{r["score"]:.0f}</b>'
        else:
            arrow = "▲" if (delta or 0) > 0 else ("▼" if (delta or 0) < 0 else "＝")
            cls = "up" if (delta or 0) > 0 else ("down" if (delta or 0) < 0 else "flat")
            change = f'<span class="tag {cls}">{arrow} {delta:+.1f}</span>' if delta is not None else ""
            score_cell = (f'<b style="font-size:16px">{r["score"]:.0f}</b>'
                          f'<span class="prev">上次 {float(r["prev_score"]):.0f}</span>')
        added = "".join(f'<span class="chip add">+ {_e(a)}</span>' for a in r["added"]) or '<span class="none">—</span>'
        if r.get("note"):
            added += f'<div class="prev">{_e(r["note"])}</div>'
        removed = "".join(f'<span class="chip del">− {_e(x)}</span>' for x in r["removed"]) or '<span class="none">—</span>'
        ann_cell = ""
        ann_flags = ""
        if has_ann:
            radar = r.get("radar")
            if radar is None:
                ann_cell = '<span class="none">未抓取</span>'
            else:
                prev = r.get("radar_prev")
                sub = f'<span class="prev">上次 {float(prev):.0f}</span>' if prev is not None else ""
                ann_cell = f'<b style="font-size:15px">{radar:.0f}</b>{sub}'
            chips = "".join(
                f'<span class="chip ann" title="{_e(x["title"])}">{_e(x["label"])} {x["date"][5:]}</span>'
                for x in (r.get("new_signals") or [])[:6])
            ann_flags = chips or '<span class="none">—</span>'
        body += f"""
        <tr>
          <td class="co"><b>{_e(r['name'])}</b><div class="sub">{_e(r['code'])} · {r['year']}</div></td>
          <td class="num">{score_cell}</td>
          {f'<td class="num">{ann_cell}</td>' if has_ann else ''}
          <td><span class="lv" style="background:{_level_color(r['level'])}">{_e(r['level'])}</span></td>
          <td>{change}</td>
          <td class="flags">{added}</td>
          {f'<td class="flags">{ann_flags}</td>' if has_ann else ''}
          <td class="flags">{removed}</td>
        </tr>"""
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    moved = sum(1 for r in rows if (r["delta"] or 0) > 0)
    new_flags = sum(len(r["added"]) for r in rows)
    new_ann = sum(len(r.get("new_signals") or []) for r in rows)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)} · FinHunter</title>
<style>
body{{margin:0;background:#f5f7fa;color:#16202c;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;line-height:1.7}}
.wrap{{max-width:1040px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:22px;margin:0 0 6px}}
.meta{{color:#6b7686;font-size:12.5px;margin-bottom:16px}}
.kpis{{display:flex;gap:12px;margin:0 0 20px;flex-wrap:wrap}}
.kpi{{background:#fff;border:1px solid #e5eaf1;border-radius:12px;padding:12px 18px;min-width:130px}}
.kpi b{{display:block;font-size:22px;line-height:1.2}}
.kpi span{{font-size:12px;color:#8b96a6}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5eaf1;border-radius:12px;overflow:hidden}}
th,td{{padding:11px 12px;border-bottom:1px solid #eef2f7;text-align:left;font-size:13px;vertical-align:top}}
thead th{{background:#fafbfd;color:#6b7686;font-size:12px;white-space:nowrap}}
.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.sub,.prev{{display:block;font-size:11px;color:#9aa5b4;font-weight:400}}
.lv{{display:inline-block;padding:1px 9px;border-radius:999px;color:#fff;font-size:11.5px;font-weight:700}}
.tag{{display:inline-block;padding:1px 9px;border-radius:999px;font-size:11.5px;font-weight:700}}
.tag.up{{background:#fdecea;color:#c0392b}} .tag.down{{background:#eaf7ef;color:#1e8449}}
.tag.flat{{background:#f1f4f8;color:#7c8798}} .tag.new{{background:#e8f0fd;color:#2d6cdf}}
.chip{{display:inline-block;margin:0 6px 4px 0;padding:1px 8px;border-radius:6px;font-size:11.5px;white-space:nowrap}}
.chip.add{{background:#fdecea;color:#a93226}} .chip.del{{background:#eef2f7;color:#6b7686}}
.chip.ann{{background:#eaf1fb;color:#2d5f9e}}
.none{{color:#c2cad5}}
.flags{{max-width:250px}}
</style></head><body><div class="wrap">
<h1>{_e(title)}</h1>
<div class="meta">共 {len(rows)} 家 · 生成于 {generated} · 与上次快照对比</div>
<div class="kpis">
  <div class="kpi"><b>{moved}</b><span>分数上升的公司</span></div>
  <div class="kpi"><b>{new_flags}</b><span>新增红旗（条）</span></div>
  <div class="kpi"><b>{sum(1 for r in rows if r['is_new'])}</b><span>首次纳入监控</span></div>
  {f'<div class="kpi"><b>{new_ann}</b><span>新增公告信号（条）</span></div>' if has_ann else ''}
</div>
<table><thead><tr><th>公司</th><th class="num">风险分</th>{'<th class="num">公告分</th>' if has_ann else ''}<th>等级</th><th>分数变化</th><th>新增红旗</th>{'<th>新增公告信号</th>' if has_ann else ''}<th>消失红旗</th></tr></thead>
<tbody>{body}</tbody></table>
<p style="color:#9aa5b4;font-size:11.5px;margin-top:16px">FinHunter {config.VERSION} · 变动仅代表本次取数口径下的重算结果，不代表公司行为的实时变化。{'公告分按年度窗口（Y 年 1 月 1 日–Y+1 年 4 月 30 日）计，封顶 60，与 joint 口径一致；"未抓取"指本地无该公司公告缓存，不等于没有公告。' if has_ann else ''}
{'各信号类别的命中率与权重依据见 <a href="signals_audit.html">逐类审计</a>、<a href="signal_weights.html">权重扫描</a>。' if has_ann else ''}</p>
</div></body></html>"""


def _level_color(level: str) -> str:
    for _, label, color, _ in config.RISK_BANDS:
        if label == level:
            return color
    return "#7c8798"


def render_trend(code: str, name: str, rows: list[dict], title: str | None = None) -> str:
    """单家公司多年的风险分轨迹：一条折线不如一排柱子，能直接看出"哪年开始不对劲"。

    rows 每项：year, score, level, color, confidence, hits(list[dict(id,name,weight)]), has_bench
    """
    if not rows:
        raise ValueError("没有可用于绘图的年度数据")
    w, h = 760, 260
    pad_l, pad_r, pad_t, pad_b = 46, 16, 18, 34
    plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b
    n = len(rows)
    slot = plot_w / n
    bar_w = min(54.0, slot * 0.56)

    def y_of(score: float) -> float:
        return pad_t + plot_h * (1 - max(0.0, min(100.0, score)) / 100.0)

    bars, labels, grid = [], [], []
    for tick in (0, 25, 50, 75, 100):
        y = y_of(tick)
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" stroke="#e8edf4"/>')
        grid.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="#9aa5b4">{tick}</text>')
    for threshold, color in ((32, "#f0a020"), (50, "#d64541")):
        y = y_of(threshold)
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" stroke="{color}" '
                    f'stroke-dasharray="4 4" stroke-width="1" opacity="0.55"/>')

    for i, r in enumerate(rows):
        cx = pad_l + slot * (i + 0.5)
        y = y_of(r["score"])
        bars.append(f'<rect x="{cx - bar_w / 2:.1f}" y="{y:.1f}" width="{bar_w:.1f}" '
                    f'height="{pad_t + plot_h - y:.1f}" rx="3" fill="{r["color"]}" opacity="0.92"/>')
        bars.append(f'<text x="{cx:.1f}" y="{y - 6:.1f}" text-anchor="middle" font-size="11" '
                    f'font-weight="700" fill="{r["color"]}">{r["score"]:.0f}</text>')
        labels.append(f'<text x="{cx:.1f}" y="{h - 12}" text-anchor="middle" font-size="11" '
                      f'fill="#6b7686">{r["year"]}</text>')

    svg = (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" '
           f'aria-label="各年度风险分">{"".join(grid)}{"".join(bars)}{"".join(labels)}</svg>')

    trs = ""
    for r in rows:
        hits = "、".join(f'{h["name"]}' for h in r["hits"][:3]) or "—"
        conf = r["confidence"] + ("" if r.get("has_bench", True) else "（无基准）")
        trs += (f'<tr><td class="num">{r["year"]}</td>'
                f'<td class="num strong" style="color:{r["color"]}">{r["score"]:.0f}</td>'
                f'<td><span class="tag" style="background:{r["color"]}">{_e(r["level"])}</span></td>'
                f'<td class="num muted">{_e(conf)}</td>'
                f'<td class="hits">{_e(hits)}</td></tr>')

    top = max(rows, key=lambda r: r["score"])
    first_hot = next((r for r in rows if r["score"] >= 32), None)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    headline = (f"最高 {top['score']:.0f} 分（{top['year']} 年，{top['level']}）"
                + (f"；首次越过可疑线在 {first_hot['year']} 年" if first_hot else "；全部年度未越过可疑线"))

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(name)} 风险分轨迹 · FinHunter</title>
<style>
body{{margin:0;background:#f5f7fa;color:#16202c;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;line-height:1.7}}
.wrap{{max-width:900px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:#6b7686;font-size:12.5px}}
.card{{background:#fff;border:1px solid #e5eaf1;border-radius:12px;padding:14px 16px;margin:16px 0}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5eaf1;border-radius:12px;overflow:hidden}}
th,td{{padding:9px 12px;border-bottom:1px solid #eef2f7;text-align:left;font-size:13px}}
thead th{{background:#fafbfd;color:#6b7686;font-size:12px;white-space:nowrap}}
.num{{text-align:right;font-variant-numeric:tabular-nums}} .strong{{font-weight:800;font-size:15px}}
.muted{{color:#8b96a6;font-size:12px}} td.hits{{color:#5b6675;font-size:12.5px}}
.tag{{display:inline-block;padding:1px 9px;border-radius:999px;color:#fff;font-size:11.5px;font-weight:700;white-space:nowrap}}
.legend{{font-size:12px;color:#8b96a6}}
</style></head><body><div class="wrap">
<h1>{_e(title or (name + " 风险分轨迹"))}</h1>
<div class="sub">{_e(code)} · 生成于 {generated} · {_e(headline)}</div>
<div class="card">{svg}
<div class="legend">虚线：可疑 32 / 高危 50。柱子越高表示当年报表结构越接近已知造假样本。</div></div>
<table><thead><tr><th class="num">年度</th><th class="num">风险分</th><th>等级</th><th class="num">可信度</th><th>主要命中</th></tr></thead>
<tbody>{trs}</tbody></table>
<p style="color:#9aa5b4;font-size:11.5px;margin-top:16px">FinHunter {config.VERSION} · 分数基于现行披露口径（可能含追溯重述），
不能读成"当年就能发现"。缺同业基准的年度已在可信度列标注。</p>
</div></body></html>"""


def render_leaderboard(results: list[ScanResult], title: str = "批量扫描") -> str:
    """批量结果的榜单页：按风险分降序，一屏看完一批公司。"""
    rows = ""
    for rank, r in enumerate(sorted(results, key=lambda x: -x.score), start=1):
        top = "、".join(h.name for h in sorted(r.rule_hits, key=lambda h: -h.weight)[:3]) or "—"
        rows += f"""
        <tr>
          <td class="muted">{rank}</td>
          <td><b>{_e(r.name)}</b><div class="sub">{_e(r.code)}</div></td>
          <td>{r.year}</td>
          <td class="muted">{_e(r.industry or '—')}</td>
          <td class="num strong" style="color:{r.color}">{r.score:.0f}<div class="sub">可信度 {_e(r.confidence)}</div></td>
          <td><span class="tag" style="background:{r.color};color:#fff">{_e(r.level)}</span></td>
          <td class="num">{len(r.rule_hits)}</td>
          <td class="muted hits">{_e(top)}</td>
        </tr>"""

    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    counts: dict[str, int] = {}
    for r in results:
        counts[r.level] = counts.get(r.level, 0) + 1
    dist = " · ".join(f"{k} {counts[k]}" for k in ("高危", "可疑", "关注", "低风险") if k in counts)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)} · FinHunter</title>
<style>
body{{margin:0;background:#f5f7fa;color:#16202c;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;line-height:1.7}}
.wrap{{max-width:1080px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:22px;margin:0 0 6px}} .meta{{color:#6b7686;font-size:12.5px;margin-bottom:18px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5eaf1;border-radius:12px;overflow:hidden}}
th,td{{padding:10px 12px;border-bottom:1px solid #eef2f7;text-align:left;font-size:13px;white-space:nowrap}}
td.hits{{white-space:normal;min-width:220px;line-height:1.6}}
thead th{{background:#fafbfd;color:#6b7686;font-size:12px;cursor:pointer;user-select:none}}
thead th:hover{{color:#16202c}}
.num{{text-align:right;font-variant-numeric:tabular-nums}} .strong{{font-weight:800;font-size:16px}}
.sub{{font-size:11px;color:#9aa5b4}} .muted{{color:#9aa5b4;font-size:12px}}
.tag{{display:inline-block;padding:1px 10px;border-radius:999px;font-size:11.5px;font-weight:700;color:#fff}}
</style></head><body><div class="wrap">
<h1>{_e(title)}</h1>
<div class="meta">共 {len(results)} 家 · 生成于 {generated} · 按风险分降序 · {_e(dist)}</div>
<table><thead><tr><th></th><th>公司</th><th>年度</th><th>行业</th><th class="num">风险分</th><th>等级</th><th class="num">红旗数</th><th>主要命中</th></tr></thead>
<tbody>{rows}</tbody></table>
<p style="color:#9aa5b4;font-size:11.5px;margin-top:16px">FinHunter {config.VERSION} · 点表头可排序；本页仅为尽调线索，不构成投资建议。</p>
<script>
// 表头点击排序：数值列按数字比，其余按文本比。不引入任何外部依赖。
(function(){{
  var t=document.querySelector('table'), tb=t.tBodies[0];
  t.tHead.querySelectorAll('th').forEach(function(th,i){{
    th.addEventListener('click',function(){{
      var rows=Array.prototype.slice.call(tb.rows);
      var desc=th.dataset.desc!=='1'; th.dataset.desc=desc?'1':'0';
      rows.sort(function(a,b){{
        var x=a.cells[i].textContent.trim(), y=b.cells[i].textContent.trim();
        var nx=parseFloat(x.replace(/[^\\d.-]/g,'')), ny=parseFloat(y.replace(/[^\\d.-]/g,''));
        var v=(!isNaN(nx)&&!isNaN(ny))?nx-ny:x.localeCompare(y,'zh');
        return desc?-v:v;
      }});
      rows.forEach(function(r){{tb.appendChild(r);}});
    }});
  }});
}})();
</script>
</div></body></html>"""

def render_index(items: list[dict], title: str = "FinHunter 报告索引") -> str:
    """报告索引页：把一个目录里所有产物排成一张导航面板。

    items 每项：kind, label, meta, href, score(可有), level(可有), mtime(str)
    """
    groups = [
        ("scan", "单家公司扫描", "点开看某家公司某一年为什么拿这个分"),
        ("trend", "多年轨迹", "同一家公司十几年的分数走势"),
        ("leaderboard", "批量榜单", "一批公司按风险分排序"),
        ("watch", "关注名单变动", "两次扫描之间的分数变化"),
        ("backtest", "回测与统计", "规则体系在已知样本上的表现，含原报口径对照"),
        ("analysis", "诊断与统计", "年度对照、按年度召回这类「拆开看」的页"),
        ("other", "其他", ""),
    ]
    by_kind: dict[str, list[dict]] = {}
    for it in items:
        by_kind.setdefault(it.get("kind", "other"), []).append(it)

    sections = []
    for kind, name, hint in groups:
        group = sorted(by_kind.get(kind, []), key=lambda x: x.get("mtime", ""), reverse=True)
        if not group:
            continue
        cards = []
        for it in group:
            score = it.get("score")
            chip = ""
            if score is not None:
                color = it.get("color") or "#7f8c8d"
                chip = (f'<span class="chip" style="background:{color}">{score:.0f}</span>')
            level = f'<span class="lv">{_e(it["level"])}</span>' if it.get("level") else ""
            cards.append(
                f'<a class="card" href="{_e(it["href"])}">'
                f'<div class="row">{chip}<b>{_e(it["label"])}</b>{level}</div>'
                f'<div class="meta">{_e(it.get("meta", ""))}</div>'
                f'<div class="file">{_e(it["href"])} · {_e(it.get("mtime", ""))}</div>'
                f'</a>'
            )
        sub = f'<div class="hint">{_e(hint)}</div>' if hint else ""
        sections.append(
            f'<section><h2>{_e(name)}<span class="count">{len(group)}</span></h2>{sub}'
            f'<div class="grid">{"".join(cards)}</div></section>'
        )

    empty = ""
    if not sections:
        empty = '<p class="empty">这个目录里还没有 HTML 报告。先跑 <code>finhunter scan 600518</code>。</p>'

    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--ink:#1a2230;--muted:#6b7686;--line:#e6ebf2;--bg:#f6f8fb;--card:#fff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
 font:15px/1.65 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:40px 28px 60px}
h1{font-size:26px;margin:0 0 6px}
.lead{color:var(--muted);margin:0 0 30px;font-size:13.5px}
section{margin:0 0 34px}
h2{font-size:15px;margin:0 0 4px;letter-spacing:.2px}
.count{margin-left:8px;font-size:11.5px;color:var(--muted);font-weight:400;
 border:1px solid var(--line);border-radius:9px;padding:1px 7px;background:#fff}
.hint{color:var(--muted);font-size:12px;margin:0 0 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px;margin-top:12px}
.card{display:block;background:var(--card);border:1px solid var(--line);border-radius:10px;
 padding:13px 15px;text-decoration:none;color:inherit;transition:box-shadow .15s,border-color .15s}
.card:hover{border-color:#c7d3e4;box-shadow:0 3px 14px rgba(26,34,48,.07)}
.row{display:flex;align-items:center;gap:8px}
.row b{font-size:14px}
.chip{display:inline-flex;min-width:34px;height:22px;align-items:center;justify-content:center;
 border-radius:5px;color:#fff;font-size:12px;font-weight:700;padding:0 5px}
.lv{font-size:11px;color:var(--muted);border:1px solid var(--line);border-radius:4px;padding:0 5px}
.meta{color:var(--muted);font-size:12.5px;margin-top:5px}
.file{color:#9aa5b4;font-size:11px;margin-top:6px;word-break:break-all}
.empty{color:var(--muted);background:#fff;border:1px dashed var(--line);border-radius:10px;padding:22px}
code{background:#eef2f7;border-radius:4px;padding:1px 5px;font-size:12.5px}
.foot{color:#9aa5b4;font-size:11.5px;margin-top:40px;border-top:1px solid var(--line);padding-top:14px}
</style></head><body><div class="wrap">
<h1>__TITLE__</h1>
<p class="lead">报告目录里的全部产物，按类型分组、按生成时间倒序。全部是自包含 HTML，可直接离线打开。</p>
__SECTIONS__
__EMPTY__
<div class="foot">FinHunter __VERSION__ · 生成于 __TIME__ · 本工具是线索生成器，不构成投资建议。</div>
</div></body></html>""".replace("__TITLE__", _e(title)).replace(
        "__SECTIONS__", "".join(sections)).replace("__EMPTY__", empty).replace(
        "__VERSION__", config.VERSION).replace(
        "__TIME__", datetime.now().strftime("%Y-%m-%d %H:%M"))


def _svg_score_strip(records) -> str:
    """分数分布：两条泳道（造假/规范），每个点是一个公司年度。"""
    import random as _random

    w, h = 900, 250
    pad_l, pad_r, pad_t, pad_b = 56, 24, 26, 44
    plot_w = w - pad_l - pad_r
    rng = _random.Random(42)

    def x_of(score: float) -> float:
        return pad_l + plot_w * max(0.0, min(100.0, score)) / 100.0

    parts = []
    # 分级背景
    bands = list(reversed(config.RISK_BANDS))  # 0-20,20-32,32-50,50-100
    for i, (lo, name, color, _m) in enumerate(bands):
        hi = bands[i + 1][0] if i + 1 < len(bands) else 100.0
        x0, x1 = x_of(lo), x_of(hi)
        parts.append(f'<rect x="{x0:.1f}" y="{pad_t}" width="{x1 - x0:.1f}" '
                     f'height="{h - pad_t - pad_b}" fill="{color}" opacity="0.07"/>')
        parts.append(f'<text x="{(x0 + x1) / 2:.1f}" y="{pad_t - 9}" text-anchor="middle" '
                     f'font-size="10.5" fill="#8d99a8">{name}</text>')
    for tick in (0, 20, 32, 50, 75, 100):
        parts.append(f'<line x1="{x_of(tick):.1f}" y1="{pad_t}" x2="{x_of(tick):.1f}" '
                     f'y2="{h - pad_b}" stroke="#e8edf4"/>')
        parts.append(f'<text x="{x_of(tick):.1f}" y="{h - pad_b + 18}" text-anchor="middle" '
                     f'font-size="10.5" fill="#9aa5b4">{tick}</text>')
    lanes = [(True, "#c0392b", "造假样本", pad_t + 58), (False, "#27ae60", "规范样本", pad_t + 128)]
    for is_fraud, color, label, cy in lanes:
        parts.append(f'<text x="{pad_l - 10}" y="{cy + 4}" text-anchor="end" '
                     f'font-size="11" fill="#6b7686">{label}</text>')
        pts = [r for r in records if r.is_fraud is is_fraud and r.score >= 0]
        for r in pts:
            jx = rng.uniform(-1.6, 1.6)
            jy = rng.uniform(-22, 22)
            parts.append(f'<circle cx="{x_of(r.score) + jx:.1f}" cy="{cy + jy:.1f}" r="4.2" '
                         f'fill="{color}" opacity="0.55"/>')
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="分数分布">'
            f'{"".join(parts)}</svg>')


def _svg_decision_curve(curve: list[dict]) -> str:
    """决策曲线：阈值 × 净收益，五条代价比 + 各自的"全部核查"基准。"""
    if not curve:
        return ""
    w, h = 900, 330
    pad_l, pad_r, pad_t, pad_b = 60, 24, 24, 46
    plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b
    nbs = [r["nb"] for r in curve] + [r["nb_all"] for r in curve]
    y_max = max(0.02, max(nbs) * 1.08)
    y_min = max(-0.06, min(0.0, min(nbs) * 1.15))

    def x_of(t): return pad_l + plot_w * t / 100.0
    def y_of(v):
        v = max(y_min, min(y_max, v))  # 超出纵轴范围的点贴边，不压缩整张图
        return pad_t + plot_h * (y_max - v) / (y_max - y_min)

    parts = []
    grid_v = 0.05 if y_max > 0.15 else 0.02
    v = 0.0
    while v <= y_max + 1e-9:
        parts.append(f'<line x1="{pad_l}" y1="{y_of(v):.1f}" x2="{w - pad_r}" y2="{y_of(v):.1f}" '
                     f'stroke="#e8edf4"/>')
        parts.append(f'<text x="{pad_l - 8}" y="{y_of(v) + 4:.1f}" text-anchor="end" '
                     f'font-size="10" fill="#9aa5b4">{v:.2f}</text>')
        v += grid_v
    for tick in (0, 20, 32, 50, 75, 100):
        parts.append(f'<line x1="{x_of(tick):.1f}" y1="{pad_t}" x2="{x_of(tick):.1f}" '
                     f'y2="{h - pad_b}" stroke="#f0f3f8"/>')
        parts.append(f'<text x="{x_of(tick):.1f}" y="{h - pad_b + 18}" text-anchor="middle" '
                     f'font-size="10.5" fill="#9aa5b4">{tick}</text>')
    parts.append(f'<text x="{pad_l + plot_w / 2:.0f}" y="{h - 8}" text-anchor="middle" '
                 f'font-size="11" fill="#6b7686">风险分阈值（≥ 阈值就送去人工核查）</text>')

    colors = {0.10: "#0f8a5f", 0.25: "#2d6cdf", 0.50: "#8e44ad", 0.75: "#e67e22", 0.90: "#c0392b"}
    for pt, color in colors.items():
        rows = sorted((r for r in curve if abs(r["pt"] - pt) < 1e-9), key=lambda r: r["threshold"])
        if not rows:
            continue
        pts = " ".join(f"{x_of(r['threshold']):.1f},{y_of(r['nb']):.1f}" for r in rows)
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2"/>')
        base = rows[0]["nb_all"]
        parts.append(f'<line x1="{pad_l}" y1="{y_of(base):.1f}" x2="{w - pad_r}" y2="{y_of(base):.1f}" '
                     f'stroke="{color}" stroke-width="1" stroke-dasharray="3 4" opacity="0.45"/>')
        best = max(rows, key=lambda r: r["nb"])
        parts.append(f'<circle cx="{x_of(best["threshold"]):.1f}" cy="{y_of(best["nb"]):.1f}" r="4" '
                     f'fill="#fff" stroke="{color}" stroke-width="2"/>')

    lx, ly = pad_l + plot_w - 206, pad_t + 10
    parts.append(f'<g font-size="10.5" fill="#4a5568">')
    for i, (pt, color) in enumerate(colors.items()):
        y = ly + i * 16
        parts.append(f'<line x1="{lx}" y1="{y}" x2="{lx + 18}" y2="{y}" stroke="{color}" stroke-width="2"/>')
        parts.append(f'<text x="{lx + 24}" y="{y + 3.5}">误报 : 漏报 = {pt / (1 - pt):.1f} : 1</text>')
    parts.append("</g>")
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="决策曲线">'
            f'{"".join(parts)}</svg>')


def _svg_origin_scatter(rows) -> str:
    """横轴原报分、纵轴现报分；对角线之上＝重述后分数被抬高。"""
    w, h = 900, 430
    pad_l, pad_r, pad_t, pad_b = 58, 26, 22, 46
    pw, ph = w - pad_l - pad_r, h - pad_t - pad_b

    def x_of(v): return pad_l + pw * max(0.0, min(100.0, v)) / 100.0
    def y_of(v): return pad_t + ph * (100.0 - max(0.0, min(100.0, v))) / 100.0

    parts = []
    for t in (0, 20, 32, 50, 75, 100):
        parts.append(f'<line x1="{x_of(t):.1f}" y1="{pad_t}" x2="{x_of(t):.1f}" y2="{h - pad_b}" stroke="#eef2f7"/>')
        parts.append(f'<line x1="{pad_l}" y1="{y_of(t):.1f}" x2="{w - pad_r}" y2="{y_of(t):.1f}" stroke="#eef2f7"/>')
        parts.append(f'<text x="{x_of(t):.1f}" y="{h - pad_b + 18}" text-anchor="middle" font-size="10.5" fill="#9aa5b4">{t}</text>')
        parts.append(f'<text x="{pad_l - 8}" y="{y_of(t) + 4:.1f}" text-anchor="end" font-size="10.5" fill="#9aa5b4">{t}</text>')
    # 对角线：原报=现报
    parts.append(f'<line x1="{x_of(0):.1f}" y1="{y_of(0):.1f}" x2="{x_of(100):.1f}" y2="{y_of(100):.1f}" '
                 f'stroke="#b6c2d4" stroke-width="1.2" stroke-dasharray="5 5"/>')
    parts.append(f'<text x="{x_of(78):.1f}" y="{y_of(84):.1f}" font-size="10.5" fill="#8d99a8">y = x</text>')
    parts.append(f'<text x="{pad_l + pw / 2:.0f}" y="{h - 8}" text-anchor="middle" font-size="11" fill="#6b7686">原报分数（当年披露）</text>')
    parts.append(f'<text transform="translate(14,{pad_t + ph / 2:.0f}) rotate(-90)" text-anchor="middle" font-size="11" fill="#6b7686">现报分数（追溯重述）</text>')

    for r in rows:
        o, t = r["origin"], r["restated"]
        if t is None:
            continue
        color = "#c0392b" if r.get("is_fraud") else "#27ae60"
        parts.append(f'<circle cx="{x_of(o):.1f}" cy="{y_of(t):.1f}" r="4.6" fill="{color}" opacity="0.55"/>')
        if t - o >= 15:
            parts.append(f'<text x="{x_of(o) + 7:.1f}" y="{y_of(t) + 4:.1f}" font-size="9.5" fill="#8d99a8">{r["code"]}</text>')
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="原报与现报散点">'
            f'{"".join(parts)}</svg>')


def render_origin(rows, auc_origin: float, auc_restated: float,
                  n_pos: int, o32: int, r32: int) -> str:
    """原报口径仪表盘：一句话结论、散点、逐案明细。"""
    body = ""
    for r in rows:
        o, t = r["origin"], r.get("restated")
        d = "—" if t is None else f"{t - o:+.1f}"
        cls = "up" if (t is not None and t - o >= 10) else ""
        body += (f'<tr class="{cls}"><td>{r["code"]}</td><td>{r["name"]}</td><td>{r["year"]}</td>'
                 f'<td>{o:.1f}</td><td>{"—" if t is None else f"{t:.1f}"}</td><td>{d}</td>'
                 f'<td>{"、".join(r.get("rules") or []) or "—"}</td></tr>')
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FinHunter 原报口径</title>
<style>
body{{margin:0;background:#f6f8fb;color:#1a2230;font:15px/1.65 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1040px;margin:0 auto;padding:36px 28px 60px}}
h1{{font-size:24px;margin:0 0 4px}}
.lead{{color:#6b7686;font-size:13px;margin:0 0 22px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:20px}}
.kpi{{background:#fff;border:1px solid #e6ebf2;border-radius:10px;padding:14px 16px}}
.kpi .v{{font-size:23px;font-weight:700}}
.kpi .l{{color:#6b7686;font-size:12px;margin-top:2px}}
.card{{background:#fff;border:1px solid #e6ebf2;border-radius:12px;padding:18px 20px;margin-bottom:18px}}
.card h2{{font-size:14px;margin:0 0 4px}}
.card p{{color:#6b7686;font-size:12.5px;margin:0 0 8px}}
table{{border-collapse:collapse;width:100%;font-size:12.5px}}
th,td{{padding:6px 8px;border-bottom:1px solid #eef2f7;text-align:right}}
th:first-child,th:nth-child(2),td:first-child,td:nth-child(2),th:last-child,td:last-child{{text-align:left}}
th{{color:#6b7686;font-weight:600;font-size:11.5px}}
tr.up td{{background:#fdf3f2}}
.foot{{color:#9aa5b4;font-size:11.5px;margin-top:24px;border-top:1px solid #e6ebf2;padding-top:12px}}
</style></head><body><div class="wrap">
<h1>原报口径：当年的报表有多可疑</h1>
<p class="lead">同一套规则，分别喂「当年披露的原报」与「处罚后追溯重述的现报」 · 都不接同业基准，都剔除 ART04/PRF03</p>
<div class="kpis">
  <div class="kpi"><div class="v">{auc_origin:.4f}</div><div class="l">原报 ROC-AUC</div></div>
  <div class="kpi"><div class="v">{auc_restated:.4f}</div><div class="l">现报 ROC-AUC（差 {auc_restated - auc_origin:+.3f}）</div></div>
  <div class="kpi"><div class="v">{o32}/{n_pos}</div><div class="l">原报 ≥32（现报 {r32}/{n_pos}）</div></div>
</div>
<div class="card"><h2>原报 vs 现报</h2>
<p>点在对角线之上，说明重述把分数抬高了；红点是造假样本，绿点是规范对照。差 15 分以上的标了代码。</p>
{_svg_origin_scatter(rows)}
</div>
<div class="card"><h2>逐案明细</h2>
<table><thead><tr><th>代码</th><th>名称</th><th>年度</th><th>原报</th><th>现报</th><th>差</th><th>原报触发</th></tr></thead>
<tbody>{body}</tbody></table>
</div>
<div class="foot">FinHunter {config.VERSION} · 原报来自新浪财经，现报来自东方财富 F10（已重述）。分数不是概率，不是判决。</div>
</div></body></html>"""

def render_backtest(summary: dict, records: list) -> str:
    """回测仪表盘：分布、决策曲线、关键数字，一张页看完。"""
    zf = summary.get("zero_fp_best") or {}
    gen = datetime.now().strftime("%Y-%m-%d %H:%M")
    kb = summary.get("nb_best_pt10") or {}
    stable = summary.get("threshold_stability") or {}
    rows = ""
    for p in summary.get("operating_points", []):
        rows += (f'<tr><td>{p["threshold"]}</td><td>{p["recall"]:.1%}</td>'
                 f'<td>{p["fpr"]:.1%}</td><td>{p["tp"]}</td><td>{p["fn"]}</td>'
                 f'<td>{p["fp"]}</td><td>{p["tn"]}</td></tr>')
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FinHunter 回测仪表盘</title>
<style>
body{{margin:0;background:#f6f8fb;color:#1a2230;
 font:15px/1.65 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1040px;margin:0 auto;padding:36px 28px 60px}}
h1{{font-size:24px;margin:0 0 4px}}
.lead{{color:#6b7686;font-size:13px;margin:0 0 24px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:22px}}
.kpi{{background:#fff;border:1px solid #e6ebf2;border-radius:10px;padding:14px 16px}}
.kpi .v{{font-size:24px;font-weight:700}}
.kpi .l{{color:#6b7686;font-size:12px;margin-top:2px}}
.card{{background:#fff;border:1px solid #e6ebf2;border-radius:12px;padding:18px 20px;margin-bottom:18px}}
.card h2{{font-size:14px;margin:0 0 4px}}
.card p{{color:#6b7686;font-size:12.5px;margin:0 0 8px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{padding:6px 8px;border-bottom:1px solid #eef2f7;text-align:right}}
th:first-child,td:first-child{{text-align:left}}
th{{color:#6b7686;font-weight:600;font-size:12px}}
.foot{{color:#9aa5b4;font-size:11.5px;margin-top:28px;border-top:1px solid #e6ebf2;padding-top:12px}}
</style></head><body><div class="wrap">
<h1>回测仪表盘</h1>
<p class="lead">22 个造假年度 + 51 个规范年度 · 生成于 {gen} · 数字口径与 reports/backtest.md 一致</p>
<div class="kpis">
  <div class="kpi"><div class="v">{summary.get('auc')}</div><div class="l">ROC-AUC（95% CI {summary.get('auc_ci', [0, 0])[0]}–{summary.get('auc_ci', [0, 0])[1]}）</div></div>
  <div class="kpi"><div class="v">{zf.get('threshold', '—')}</div><div class="l">零误报操作点（召回 {zf.get('recall', 0):.1%}）</div></div>
  <div class="kpi"><div class="v">{stable.get('median', '—')}</div><div class="l">重采样最优阈值中位数</div></div>
  <div class="kpi"><div class="v">{kb.get('threshold', '—')}</div><div class="l">NB 最优阈值（误报:漏报 = 0.1:1）</div></div>
</div>
<div class="card"><h2>分数分布</h2>
<p>每个点是一个公司年度。造假的点越往右越好，规范的点越往左越好；中间的橙色带就是"可疑"。</p>
{_svg_score_strip(records)}
</div>
<div class="card"><h2>决策曲线</h2>
<p>横轴是送检阈值，纵轴是净收益。实线是规则引擎，虚线是同代价比下"全部核查"的基准；空心圈是各自的最优阈值。</p>
{_svg_decision_curve(summary.get('decision_curve') or [])}
</div>
<div class="card"><h2>操作点</h2>
<table><thead><tr><th>阈值</th><th>召回</th><th>误报</th><th>TP</th><th>FN</th><th>FP</th><th>TN</th></tr></thead>
<tbody>{rows}</tbody></table>
</div>
<div class="foot">FinHunter {config.VERSION} · 回测衡量识别力而非预警力；分数不是概率，不是判决。</div>
</div></body></html>"""
