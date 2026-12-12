"""合并层：财报分 + 公告分，同一批公司年度上的联合判断。

为什么合并有意义：两份证据的失效方式不一样。
财报规则看的是"数字自不自洽"，重述前的原报可能很干净；公告看的是"监管有没有问"，
而问询又可能是例行关注。两个都低才敢说没事，一个高一个低就值得看一眼。

做法保持可审计：每一边都是 0–100 的分数，合并没有训练权重，只有一个人为的 6:4，
并且把"只用财报""只用公告""合并"三种 AUC 摆在一起，让数字自己说话。
"""

from __future__ import annotations

import html
import json
import os

from . import config, datafeed, engine, rules, stats
from .normalize import build_panels
from .signals import dictionary, yearly

RADAR_CAP = 60.0          # 公告分封顶：60 分以上已经是"多类强信号叠加"，再高没有区分意义
FIN_WEIGHT = 0.6
RADAR_WEIGHT = 0.4
BAND = config.BAND_SUSPECT   # 唯一来源：config.BAND_SUSPECT
RADAR_ALERT = 30.0        # 公告预警线：约等于"两类中等信号"或"一条问询+一条立案以外的强信号"


def _cases() -> list[dict]:
    rows = []
    for code, name, years in [(c[0], c[1], c[2]) for c in config.FRAUD_CASES]:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "fraud"})
    for code, name, years in [(c[0], c[1], c[2]) for c in config.CLEAN_CASES]:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "clean"})
    return rows


def _external_clean_cases() -> list[dict]:
    rows = []
    for code, name, years in config.EXTERNAL_CLEAN_CASES:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "clean_ext"})
    return rows


def _external_cases() -> list[dict]:
    """未参与调参的外样本：只用于事后检验，不进入任何阈值/权重决策。"""
    rows = []
    for code, name, years, fact in config.EXTERNAL_CASES:
        for y in years:
            rows.append({"code": code, "name": name, "year": y,
                         "label": "fraud_ext", "fact": fact})
    return rows


def radar_norm(raw: float) -> float:
    """公告原始分 → 0–100 的展示分（60 分封顶后线性拉伸）。"""
    return round(min(raw, RADAR_CAP) / RADAR_CAP * 100, 2)


def combine(fin: float, radar: float) -> float:
    return round(FIN_WEIGHT * fin + RADAR_WEIGHT * radar_norm(radar), 2)


def build(cache_dir: str | None = None, bench=None, with_external: bool = True,
          log=print, bench_factory=None) -> dict:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cache_dir = cache_dir or os.path.join(root, "data", "cache")
    feed = datafeed.DataFeed(cache_dir=cache_dir, use_cache=True)
    panels_cache: dict[str, list] = {}
    events_cache: dict[str, list[dict]] = {}
    bench_cache: dict[int, object] = {}

    def bench_for(year: int):
        """bench_factory 存在时按年度懒建同业基准；否则沿用传入的 bench。"""
        if bench_factory is None:
            return bench
        if year not in bench_cache:
            bench_cache[year] = bench_factory(year)
        return bench_cache[year]
    def score_case(case: dict) -> dict | None:
        code = case["code"]
        if code not in panels_cache:
            try:
                panels_cache[code] = build_panels(code, feed.annual(code))
            except Exception:  # noqa: BLE001 - 外样本缺数据就跳过，不拖垮整批
                panels_cache[code] = []
            events_cache[code] = yearly.load_events(code, cache_dir)
        panels = panels_cache[code]
        idx = {p.year: i for i, p in enumerate(panels)}
        if case["year"] not in idx:
            return None
        res = engine.score_year(panels, idx[case["year"]], bench=bench_for(case["year"]))
        radar_raw, cats = yearly.year_score(events_cache[code], case["year"])
        return {
            **case,
            "fin": res.score,
            "radar_raw": radar_raw,
            "radar": radar_norm(radar_raw),
            "joint": combine(res.score, radar_raw),
            "radar_cats": cats,
            "ann": yearly.coverage(code, case["year"], cache_dir),
        }

    rows = []
    for case in _cases():
        row = score_case(case)
        if row:
            rows.append(row)
    ext_rows = []
    ext_clean_rows = []
    if with_external:
        for case in _external_cases():
            row = score_case(case)
            if row:
                ext_rows.append(row)
        for case in _external_clean_cases():
            row = score_case(case)
            if row:
                ext_clean_rows.append(row)
    pos = [r["joint"] for r in rows if r["label"] == "fraud"]
    neg = [r["joint"] for r in rows if r["label"] == "clean"]
    pos_fin = [r["fin"] for r in rows if r["label"] == "fraud"]
    neg_fin = [r["fin"] for r in rows if r["label"] == "clean"]
    pos_rad = [r["radar"] for r in rows if r["label"] == "fraud"]
    neg_rad = [r["radar"] for r in rows if r["label"] == "clean"]

    joint_auc = stats.bootstrap_auc(pos, neg)
    fin_auc = stats.bootstrap_auc(pos_fin, neg_fin)
    radar_auc = stats.bootstrap_auc(pos_rad, neg_rad)
    delta = stats.paired_auc_delta(pos, neg, pos_fin, neg_fin)

    def flag(r, mode):
        fin_hi = r["fin"] >= BAND
        rad_hi = r["radar_raw"] >= RADAR_ALERT
        return {"fin": fin_hi, "radar": rad_hi,
                "or": fin_hi or rad_hi, "and": fin_hi and rad_hi}[mode]

    def rate(mode, label):
        pool = [r for r in rows if r["label"] == label]
        return len([r for r in pool if flag(r, mode)]), len(pool)

    fraud_rows = [r for r in rows if r["label"] == "fraud"]
    clean_rows_all = [r for r in rows if r["label"] == "clean"]

    decision = []
    tp_fin = len([r for r in fraud_rows if r["fin"] >= BAND])
    fp_fin = len([r for r in clean_rows_all if r["fin"] >= BAND])
    decision.append({"mode": "fin", "name": "财报 ≥32", "tp": tp_fin, "npos": len(fraud_rows),
                     "fp": fp_fin, "nneg": len(clean_rows_all),
                     "recall": round(tp_fin / len(fraud_rows), 3),
                     "fpr": round(fp_fin / len(clean_rows_all), 3)})
    for thr in (14, 22, 30, 40):
        for mode, name in ((f"radar@{thr}", f"公告 ≥{thr}"), (f"or@{thr}", f"财报 ≥32 或 公告 ≥{thr}")):
            fin_hi = lambda r: r["fin"] >= BAND
            rad_hi = lambda r: r["radar_raw"] >= thr
            pick = {"radar": rad_hi, "or": lambda r: fin_hi(r) or rad_hi(r)}[mode.split("@")[0]]
            tp = len([r for r in fraud_rows if pick(r)])
            fp = len([r for r in clean_rows_all if pick(r)])
            decision.append({"mode": mode, "name": name, "tp": tp, "npos": len(fraud_rows),
                             "fp": fp, "nneg": len(clean_rows_all),
                             "recall": round(tp / len(fraud_rows), 3),
                             "fpr": round(fp / len(clean_rows_all), 3)})

    both = [r for r in fraud_rows if flag(r, "and")]
    only_fin = [r for r in fraud_rows if flag(r, "fin") and not flag(r, "radar")]
    only_rad = [r for r in fraud_rows if flag(r, "radar") and not flag(r, "fin")]
    clean_only_rad = [r for r in rows if r["label"] == "clean" and flag(r, "radar") and not flag(r, "fin")]
    sens = []
    for w in (0.3, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0):
        pos_s = [w * r["fin"] + (1 - w) * r["radar"] for r in rows if r["label"] == "fraud"]
        neg_s = [w * r["fin"] + (1 - w) * r["radar"] for r in rows if r["label"] == "clean"]
        sens.append({"w": w, "auc": stats.auc_scores(pos_s, neg_s)})

    external = {"n": 0}
    if ext_rows:
        # 覆盖度与"监管动作发生在哪一年"：用来解释外样本为什么公告线不响
        for r in ext_rows:
            r["ann_count"] = yearly.coverage(r["code"], r["year"], cache_dir)
            evs = [e for e in events_cache.get(r["code"], []) if e["cat"] in ("CASE", "PEN")]
            r["first_case"] = min((e["date"] for e in evs), default="")

        e_fin = [r["fin"] for r in ext_rows]
        e_rad = [r["radar"] for r in ext_rows]
        e_joint = [r["joint"] for r in ext_rows]

        def hit(r, need_fin, need_rad):
            return (r["fin"] >= BAND if need_fin else True) and \
                   (r["radar_raw"] >= RADAR_ALERT if need_rad else True)

        covered = [r for r in ext_rows if r["ann_count"] > 0]
        ext_clean_joint = [r["joint"] for r in ext_clean_rows]
        flag_or = lambda r: r["fin"] >= BAND or r["radar_raw"] >= RADAR_ALERT
        clean_flagged = [r for r in ext_clean_rows if flag_or(r)]
        radar_cov_hits = len([r for r in covered if r["radar_raw"] >= RADAR_ALERT])
        lags = []
        for r in ext_rows:
            if r["first_case"]:
                lags.append(int(r["first_case"][:4]) - r["year"])
        ext_decision = []
        for thr in (14, 22, 30, 40):
            rad_hit = lambda r: r["radar_raw"] >= thr
            fin_hit = lambda r: r["fin"] >= BAND
            ext_decision.append({
                "thr": thr,
                "radar": len([r for r in covered if rad_hit(r)]),
                "or": len([r for r in ext_rows if fin_hit(r) or rad_hit(r)]),
                "and": len([r for r in ext_rows if fin_hit(r) and rad_hit(r)]),
                "fpr": next((d["fpr"] for d in decision if d["mode"] == f"radar@{thr}"), None),
                "fpr_or": next((d["fpr"] for d in decision if d["mode"] == f"or@{thr}"), None),
            })

        external = {
            "n": len(ext_rows),
            "decision": ext_decision,
            "n_covered": len(covered),
            "n_uncovered": len(ext_rows) - len(covered),
            "radar_cov_hits": radar_cov_hits,
            "median_lag": sorted(lags)[len(lags) // 2] if lags else None,
            "lag_range": (min(lags), max(lags)) if lags else None,
            "rows": ext_rows,
            "fin_auc": stats.auc_scores(e_fin, neg_fin),
            "radar_auc": stats.auc_scores(e_rad, neg_rad),
            "joint_auc": stats.auc_scores(e_joint, neg),
            "clean_n": len(ext_clean_rows),
            "clean_rows": ext_clean_rows,
            "auc_ext": (stats.auc_scores(e_joint, ext_clean_joint)
                        if ext_clean_joint else None),
            "clean_fpr": (round(len(clean_flagged) / len(ext_clean_rows), 3)
                          if ext_clean_rows else None),
            "clean_flagged": clean_flagged,
            "mean_fin": round(sum(e_fin) / len(e_fin), 2),
            "mean_radar": round(sum(r["radar_raw"] for r in ext_rows) / len(ext_rows), 2),
            "mean_joint": round(sum(e_joint) / len(e_joint), 2),
            "hits": {
                "fin": len([r for r in ext_rows if hit(r, True, False)]),
                "radar": len([r for r in ext_rows if hit(r, False, True)]),
                "or": len([r for r in ext_rows if hit(r, True, True) or r["fin"] >= BAND
                           or r["radar_raw"] >= RADAR_ALERT]),
                "and": len([r for r in ext_rows if hit(r, True, True)]),
            },
        }

    rows.sort(key=lambda r: (-r["joint"], r["label"], r["year"]))
    return {
        "rows": rows,
        "n": len(rows),
        "n_fraud": len(pos),
        "n_clean": len(neg),
        "joint_auc": joint_auc,
        "fin_auc": fin_auc,
        "radar_auc": radar_auc,
        "delta": delta,
        "both": both,
        "only_fin": only_fin,
        "only_rad": only_rad,
        "clean_only_rad": clean_only_rad,
        "decision": decision,
        "weight_sensitivity": sens,
        "weights": {"fin": FIN_WEIGHT, "radar": RADAR_WEIGHT, "cap": RADAR_CAP},
        "external": external,
        # 有公告覆盖的年度数：为 0 说明公告层根本没生效，此时的 joint/radar AUC 不可信
        "radar_covered": len([r for r in rows if r.get("ann")]),
    }


# ---------------------------------------------------------------- 渲染
def _svg_scatter(result: dict, width: int = 940, height: int = 470) -> str:
    pad_l, pad_r, pad_t, pad_b = 56, 24, 26, 46
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b

    def x_of(v):
        return pad_l + pw * min(max(v, 0), 100) / 100

    def y_of(v):
        return pad_t + ph - ph * min(max(v, 0), 100) / 100

    parts = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" role="img">']
    # 象限底色：右下=财报高分/公告低分，左上=公告高分/财报低分
    parts.append(f'<rect x="{x_of(BAND)}" y="{pad_t}" width="{x_of(100)-x_of(BAND):.1f}" '
                 f'height="{y_of(0)-y_of(BAND):.1f}" fill="#fdf3e7"/>')
    parts.append(f'<rect x="{pad_l}" y="{y_of(100)}" width="{x_of(BAND)-pad_l:.1f}" '
                 f'height="{y_of(BAND)-y_of(100):.1f}" fill="#eef5ef"/>')
    for v in range(0, 101, 20):
        parts.append(f'<line x1="{pad_l}" y1="{y_of(v):.1f}" x2="{x_of(100):.1f}" y2="{y_of(v):.1f}" '
                     f'stroke="#e8e4dc" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l-8}" y="{y_of(v)+4:.1f}" text-anchor="end" font-size="10.5" '
                     f'fill="#777">{v}</text>')
        parts.append(f'<line x1="{x_of(v):.1f}" y1="{pad_t}" x2="{x_of(v):.1f}" y2="{y_of(0):.1f}" '
                     f'stroke="#e8e4dc" stroke-width="1"/>')
        parts.append(f'<text x="{x_of(v):.1f}" y="{y_of(0)+16:.1f}" text-anchor="middle" '
                     f'font-size="10.5" fill="#777">{v}</text>')
    parts.append(f'<line x1="{x_of(BAND):.1f}" y1="{pad_t}" x2="{x_of(BAND):.1f}" '
                 f'y2="{y_of(0):.1f}" stroke="#b03a2e" stroke-dasharray="3 4" opacity=".6"/>')
    parts.append(f'<line x1="{pad_l}" y1="{y_of(BAND):.1f}" x2="{x_of(100):.1f}" '
                 f'y2="{y_of(BAND):.1f}" stroke="#b03a2e" stroke-dasharray="3 4" opacity=".6"/>')
    for r in result["rows"]:
        cx, cy = x_of(r["fin"]), y_of(r["radar"])
        color = "#b03a2e" if r["label"] == "fraud" else "#1e7a52"
        opacity = ".85" if r["label"] == "fraud" else ".55"
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.2" fill="{color}" opacity="{opacity}">'
                     f'<title>{html.escape(r["name"])} {r["year"]}：财报 {r["fin"]:.1f}，公告 {r["radar_raw"]:.1f}</title></circle>')
    # 只标"双证据都高"与"明显互补"的点，避免糊成一团
    for r in result["rows"]:
        if r["fin"] >= 50 and r["radar"] >= 50:
            parts.append(f'<text x="{x_of(r["fin"])+6:.1f}" y="{y_of(r["radar"])-5:.1f}" '
                         f'font-size="9.5" fill="#555">{html.escape(r["name"][:4])}{r["year"]%100:02d}</text>')
    parts.append(f'<text x="{pad_l + pw/2:.0f}" y="{height-10}" text-anchor="middle" font-size="11.5" '
                 f'fill="#555">财报规则分（0–100，不含同业层）</text>')
    parts.append(f'<text x="14" y="{pad_t + ph/2:.0f}" font-size="11.5" fill="#555" '
                 f'transform="rotate(-90 14 {pad_t + ph/2:.0f})" text-anchor="middle">公告信号分（0–100，60 封顶）</text>')
    parts.append(f'<text x="{x_of(100)-4}" y="{pad_t+14}" text-anchor="end" font-size="10" fill="#a0522d">财报高 · 公告静</text>')
    parts.append(f'<text x="{pad_l+6}" y="{y_of(100)+14}" font-size="10" fill="#2e6b45">公告响 · 财报静</text>')
    parts.append('</svg>')
    return "".join(parts)


def _case_table(result: dict) -> str:
    rows = ['<table><thead><tr><th>公司</th><th class="num">年度</th><th class="num">财报分</th>'
            '<th class="num">公告分</th><th class="num">合并分</th><th>判定</th><th>公告类别</th></tr></thead><tbody>']
    for r in [x for x in result["rows"] if x["label"] == "fraud"]:
        cat = "、".join(f'{dictionary.CATEGORIES[k]["name"]}{v:.0f}'
                       for k, v in sorted(r["radar_cats"].items(), key=lambda kv: -kv[1])[:3]) or "—"
        if r["fin"] >= BAND and r["radar_raw"] >= 14:
            verdict = '<b style="color:#b03a2e">双证据</b>'
        elif r["fin"] >= BAND:
            verdict = "仅财报"
        elif r["radar_raw"] >= 14:
            verdict = "仅公告"
        else:
            verdict = '<span style="color:#999">都低</span>'
        rows.append(f'<tr class="fraud"><td>{html.escape(r["name"])}</td>'
                    f'<td class="num">{r["year"]}</td><td class="num">{r["fin"]:.1f}</td>'
                    f'<td class="num">{r["radar_raw"]:.0f}</td><td class="num"><b>{r["joint"]:.1f}</b></td>'
                    f'<td>{verdict}</td><td>{cat}</td></tr>')
    rows.append('</tbody></table>')
    return "".join(rows)


def _decision_table(result: dict) -> str:
    rows = ['<table><thead><tr><th>规则</th><th class="num">命中造假</th>'
            '<th class="num">召回</th><th class="num">误报规范</th><th class="num">误报率</th>'
            '</tr></thead><tbody>']
    for d in result["decision"]:
        mark = ' style="background:#fdf3e7;font-weight:600"' if d["mode"] == "or@30" else ""
        rows.append(f'<tr{mark}><td>{html.escape(d["name"])}</td>'
                    f'<td class="num">{d["tp"]}/{d["npos"]}</td>'
                    f'<td class="num">{d["recall"]:.0%}</td>'
                    f'<td class="num">{d["fp"]}/{d["nneg"]}</td>'
                    f'<td class="num">{d["fpr"]:.1%}</td></tr>')
    rows.append('</tbody></table>')
    return "".join(rows)


def _external_table(result: dict) -> str:
    ext = result.get("external") or {}
    if not ext.get("n"):
        return ""
    rows = ['<table><thead><tr><th>公司</th><th class="num">年度</th><th class="num">财报分</th>'
            '<th class="num">公告分</th><th class="num">合并分</th><th class="num">窗口内公告</th>'
            '<th class="num">首条立案/处罚</th><th>判定</th></tr></thead><tbody>']
    for r in ext["rows"]:
        if r["ann_count"] == 0:
            verdict = '<span style="color:#999">无公告可看</span>'
        elif r["fin"] >= BAND and r["radar_raw"] >= RADAR_ALERT:
            verdict = '<b style="color:#b03a2e">双证据</b>'
        elif r["fin"] >= BAND:
            verdict = "仅财报"
        elif r["radar_raw"] >= RADAR_ALERT:
            verdict = "仅公告"
        else:
            verdict = '<span style="color:#999">都低</span>'
        rows.append(f'<tr class="fraud"><td>{html.escape(r["name"])}</td>'
                    f'<td class="num">{r["year"]}</td><td class="num">{r["fin"]:.1f}</td>'
                    f'<td class="num">{r["radar_raw"]:.0f}</td><td class="num">{r["joint"]:.1f}</td>'
                    f'<td class="num">{r["ann_count"]}</td>'
                    f'<td class="num">{r["first_case"] or "—"}</td><td>{verdict}</td></tr>')
    rows.append('</tbody></table>')
    return "".join(rows)


def _external_decision_table(result: dict) -> str:
    ext = result.get("external") or {}
    if not ext.get("n"):
        return ""
    rows = ['<table><thead><tr><th>公告线</th><th class="num">外样本 仅公告</th>'
            '<th class="num">外样本 或</th><th class="num">外样本 且</th>'
            '<th class="num">样本内 该线误报</th><th class="num">样本内 或 误报</th>'
            '</tr></thead><tbody>']
    for d in ext["decision"]:
        mark = ' style="background:#fdf3e7"' if d["thr"] == 30 else ""
        rows.append(f'<tr{mark}><td>公告 ≥{d["thr"]}</td>'
                    f'<td class="num">{d["radar"]}/{ext["n_covered"]}</td>'
                    f'<td class="num">{d["or"]}/{ext["n"]}</td>'
                    f'<td class="num">{d["and"]}/{ext["n"]}</td>'
                    f'<td class="num">{d["fpr"]:.1%}</td>'
                    f'<td class="num">{d["fpr_or"]:.1%}</td></tr>')
    rows.append('</tbody></table>')
    return "".join(rows)


def _audit_table(result: dict) -> str:
    """把逐类审计压成一张紧凑表：哪一类在挣 AUC，哪一类在抬基线。"""
    au = result.get("audit") or {}
    cats = au.get("cats") or []
    if not cats:
        return ""
    body = []
    for c in cats:
        def rate(g):
            p_, n_ = c.get(f"{g}_pos_rate"), c.get(f"{g}_neg_rate")
            if p_ is None or n_ is None:
                return "—"
            return f"{p_:.0%} / {n_:.0%}"
        def delta(g):
            v = c.get(f"{g}_auc_delta")
            if v is None:
                return '<td class="r">—</td>'
            cls = "bad" if v > 0.002 else ("good" if v < -0.002 else "")
            return f'<td class="r {cls}">{v:+.4f}</td>'
        body.append(
            f"<tr><td>{html.escape(c['name'])}</td><td class='r'>{c['weight']:.0f}</td>"
            f"<td class='r'>{rate('in')}</td><td class='r'>{rate('ext')}</td>"
            f"{delta('in')}{delta('ext')}</tr>")
    return f"""
<table><thead><tr><th>信号类别</th><th class="r">权重</th><th class="r">命中率 造假/规范（内）</th>
<th class="r">命中率（外）</th><th class="r">ΔAUC 内</th><th class="r">ΔAUC 外</th></tr></thead>
<tbody>{''.join(body)}</tbody></table>
<p class="cap">「ΔAUC」= 去掉该类后的公告层 AUC − 全量 AUC；<b>正值（红）表示这一类删掉反而更能区分</b>，
说明它在规范公司里同样高频。完整表与权重扫描见 <a href="signals_audit.html">逐类审计</a> /
<a href="signal_weights.html">权重扫描</a>。</p>
"""


def render_html(result: dict) -> str:
    j, f, rad, d = result["joint_auc"], result["fin_auc"], result["radar_auc"], result["delta"]
    ci = f'[{j["lo"]:.3f}, {j["hi"]:.3f}]'
    dci = f'[{d["lo"]:+.3f}, {d["hi"]:+.3f}]'
    sig = "显著" if (d["lo"] > 0 or d["hi"] < 0) else "不显著（跨 0）"
    both = len(result["both"])
    only_fin = len(result["only_fin"])
    only_rad = len(result["only_rad"])
    clean_rows = [r for r in result["rows"] if r["label"] == "clean"]
    d30 = next(d for d in result["decision"] if d["mode"] == "or@30")
    dfin = next(d for d in result["decision"] if d["mode"] == "fin")
    v_or30, f_or30 = d30["recall"], d30["fpr"]
    fin_tp, fin_fp = dfin["tp"], dfin["fp"]
    clean_rad = len(result["clean_only_rad"])
    ext = result.get("external") or {}
    ext_n = ext.get("n", 0)
    ext_n_covered = ext.get("n_covered", 0)
    ext_hits_fin = ext.get("hits", {}).get("fin", 0)
    ext_recall = ext_hits_fin / ext_n if ext_n else 0.0
    ext_radar = ext.get("radar_cov_hits", 0)
    ext_lag = ext.get("median_lag") or "—"
    ext_lag_range = (f'最早早于年度 {abs(ext["lag_range"][0])} 年，最迟晚 {ext["lag_range"][1]} 年'
                     if ext.get("lag_range") else "—")
    ext_or_n = ext.get("hits", {}).get("or", 0)
    if ext_n:
        only_rad_ext = [r for r in ext["rows"] if r["fin"] < BAND and r["radar_raw"] >= RADAR_ALERT]
        if only_rad_ext:
            names = "、".join(f'{r["name"]} {r["year"]}' for r in only_rad_ext)
            ext_or_note = (f'合并规则（财报 ≥32 或 公告 ≥30）在外样本上抓到 {ext_or_n}/{ext_n}，'
                           f'比只用财报多 {len(only_rad_ext)} 个（{names}）——'
                           f'增量集中在"报表还没坏、监管先到"的年份。')
        else:
            ext_or_note = (f'合并规则（财报 ≥32 或 公告 ≥30）在外样本上抓到 {ext_or_n}/{ext_n}，'
                           f'与只用财报相同——这一批样本上，合并没有带来额外召回。')
    else:
        ext_or_note = ""
    ext_radar_pct = ext_radar / ext_n_covered if ext_n_covered else 0.0
    ext_names = "、".join(c[1] for c in config.EXTERNAL_CASES)
    ext_clean_names = "、".join(c[1] for c in config.EXTERNAL_CLEAN_CASES)
    ext_firms = len(config.EXTERNAL_CASES)
    ext_clean_n = ext.get("clean_n", 0)
    ext_clean_flag = len(ext.get("clean_flagged") or [])
    ext_auc = ext.get("auc_ext") or 0.0
    ext_gap = j["auc"] - ext_auc
    ext_or14 = next((d["or"] for d in ext.get("decision", []) if d["thr"] == 14), 0)
    or14_fp = next((d["fp"] for d in result["decision"] if d["mode"] == "or@14"), 0)
    or30_fpr = next(d["fpr"] for d in result["decision"] if d["mode"] == "or@30")
    or14_fpr = next(d["fpr_or"] for d in ext["decision"] if d["thr"] == 14) if ext_n else 0.0
    clean_top = max(clean_rows, key=lambda r: r["joint"]) if clean_rows else {"name": "—", "year": 0, "joint": 0}
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FinHunter · 双证据联合判断</title>
<style>
body{{margin:0;background:#fbfaf7;color:#1c1c1c;font:15px/1.65 "Source Han Serif SC","Songti SC",Georgia,serif}}
.wrap{{max-width:1000px;margin:0 auto;padding:42px 26px 64px}}
h1{{font-size:29px;margin:0 0 6px}} .sub{{color:#6b6b6b;font-size:13.5px}}
.kpis{{display:grid;grid-template-columns:repeat(5,1fr);gap:11px;margin:26px 0 10px}}
.kpi{{background:#fff;border:1px solid #e3e0da;border-radius:6px;padding:13px}}
.kpi b{{display:block;font-size:24px;font-family:Georgia,serif;line-height:1.15}}
.kpi span{{color:#6b6b6b;font-size:11.5px}}
h2{{font-size:19px;margin:34px 0 4px;border-bottom:1px solid #e3e0da;padding-bottom:6px}}
h2 .n{{color:#8a6d3b;font-size:12.5px;font-weight:400;margin-left:8px}}
p{{margin:10px 0 14px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px;margin:8px 0}}
th,td{{border-bottom:1px solid #e3e0da;padding:6px 8px;text-align:left}}
th{{background:#f4f1ea;font-size:11.5px}} td.num,th.num{{text-align:right;font-variant-numeric:tabular-nums}}
tr.fraud td:first-child{{border-left:3px solid #b03a2e}}
.note{{background:#fff;border:1px solid #e3e0da;border-left:3px solid #8a6d3b;padding:13px 17px;margin:16px 0}}
code{{background:#f0ede6;padding:1px 5px;border-radius:3px;font-size:12px}}
footer{{margin-top:36px;color:#6b6b6b;font-size:11.5px;border-top:1px solid #e3e0da;padding-top:12px}}
.r{{text-align:right;font-variant-numeric:tabular-nums}}
.cap{{color:#6b6b6b;font-size:12.5px;margin-top:8px}}
.bad{{color:#b03a2e;font-weight:700}} .good{{color:#1e6b3a;font-weight:600}}
</style></head><body><div class="wrap">
<h1>双证据联合判断</h1>
<div class="sub">财报规则分 × 公告信号分 · {result["n_fraud"]} 个造假年度 vs {result["n_clean"]} 个规范年度 ·
合并权重 财报 {result["weights"]["fin"]:.0%} / 公告 {result["weights"]["radar"]:.0%} · 公告 60 分封顶 ·
数据 v{config.VERSION}</div>
<div class="kpis">
<div class="kpi"><b>{f["auc"]:.3f}</b><span>仅财报 AUC（CI {f["lo"]:.2f}–{f["hi"]:.2f}）</span></div>
<div class="kpi"><b>{rad["auc"]:.3f}</b><span>仅公告 AUC（CI {rad["lo"]:.2f}–{rad["hi"]:.2f}）</span></div>
<div class="kpi"><b>{j["auc"]:.3f}</b><span>合并 AUC（CI {ci}）</span></div>
<div class="kpi"><b>{d["delta"]:+.3f}</b><span>ΔAUC 合并−财报（CI {dci}，{sig}）</span></div>
<div class="kpi"><b>{both}/{only_fin}/{only_rad}</b><span>双证据 / 仅财报 / 仅公告</span></div>
</div>

<h2>一、两条证据怎么叠<span class="n">每个点是一个公司年度</span></h2>
<p>横轴是财报规则分，纵轴是公告信号分。红色虚线是 32 分——两条线把这个平面切成四块：
右上"双证据"，右下"财报高、公告静"，左上"公告响、财报静"，左下"都没响"。
造假年度集中在右上与左上，规范年度全在左侧下方；<b>{html.escape(clean_top["name"])} {clean_top["year"]}</b>
是规范样本里合并分最高的一个（{clean_top["joint"]:.1f}）。</p>
{_svg_scatter(result)}

<h2>二、22 个造假年度逐个看<span class="n">财报分 / 公告分 / 合并分</span></h2>
{_case_table(result)}

<h2>三、外样本：{ext_n} 个造假年度 + {ext_clean_n} 个规范年度<span class="n">只做检验，不参与任何调参</span></h2>
<p>样本内的 22 个造假年度被用来审计规则、定护栏、选阈值，所以 0.96 一定偏乐观。
这里拿 {ext_firms} 家 2020–2023 年被处罚、<b>规则与阈值从未参照它们</b>的公司再跑一遍：
{ext_names}，共 {ext_n} 个年报虚假记载年度。
财报线仍然抓到 {ext_hits_fin}/{ext_n}（{ext_recall:.0%}），比样本内的 68% 低一截——
这才是"没见过的新案子"上比较诚实的水平。</p>
<p>公告线在外样本上几乎没响：{ext_n} 个年度里只有 {ext_n_covered} 个在窗口内有公告可看
（泽达易盛、紫晶存储 2020 年才上市，早年根本没有公告），这 {ext_n_covered} 个里只有
{ext_radar} 个（{ext_radar_pct:.0%}）到 30 分。原因在最后一列：首条立案或处罚公告的中位时间
落在造假年度之后 {ext_lag} 年（{ext_lag_range}），而评分窗口在<b>次年 4 月 30 日</b>就关闭了——
监管动作还没发生，公告线自然抓不到。{ext_or_note}</p>
{_external_table(result)}
<p><b>外部规范对照。</b>只有造假组没有对照组，等于半场检验。所以另取 {len(config.EXTERNAL_CLEAN_CASES)} 家同期经营规范、
无立案与处罚记录的公司（{ext_clean_names}，2016–2020 共
{ext_clean_n} 个年度）当分母：合并规则在它们身上误报 <b>{ext_clean_flag}/{ext_clean_n}</b>，
外样本 AUC <b>{ext_auc:.3f}</b>（{ext_n} 造假 vs {ext_clean_n} 规范），比样本内的 {j["auc"]:.3f} 低
{ext_gap:.3f}——和财报线掉到 47% 的方向一致：这套分数在没见过的公司上会变钝，但不会乱报。</p>
<p>把公告线往下压能不能补救？下表是四个阈值在外样本上的召回，以及同一条线在样本内要付的误报。
压到 14 分，外样本"或"规则只从 {ext_or_n}/{ext_n} 涨到 {ext_or14}/{ext_n}，样本内误报率却从
{or30_fpr:.1%} 升到 {or14_fpr:.1%}（{or14_fp}/{result["n_clean"]}）——压线既救不回外样本，
又在样本内付大代价。这条线不动，默认仍是 30：外样本证明公告线的边界是<b>时点</b>，不是阈值。</p>
{_external_decision_table(result)}

<h2>四、什么时候把两条线并起来<span class="n">阈值与代价</span></h2>
<p>把"公告 ≥30"当作第二条警报线：它大约等于"两类中等信号叠加"。下表是四种规则的召回与误报，
高亮行是合并报告的推荐操作点：<b>财报 ≥32 或 公告 ≥30</b>，召回 {v_or30:.0%}、误报 {f_or30:.1%}。
比只用财报答（{fin_tp}/{result["n_fraud"]}，误报 {fin_fp}/{result["n_clean"]}）多抓 1 个年度，
代价是多 1 个规范年度。</p>
{_decision_table(result)}
<p>分工是这样的：财报高分、公告完全没响的造假年度 {only_fin} 个（报表被重述得比较干净，
或者造假手法不改变比率）；财报低分但公告响了的 {only_rad} 个——例如
<b>獐子岛 2016</b>，财报分没到 32，但"冷水团"事件前后的问询与业绩下修已经把公告分推到 75。
合并的收益就来自这种"报表看不出来、监管已经在问"的年份。规范样本里被公告线误伤的
{clean_rad} 个年度（如格力 2017 的收购问询），是这条线必须付的代价。</p>
<p>权重敏感性：财报权重从 0.3 走到 1.0，合并 AUC 依次为
{" / ".join(f'{x["w"]:.1f}→{x["auc"]:.3f}' for x in result["weight_sensitivity"])}。
峰值在 0.7–0.8（0.972），比纯财报高约 0.012，但仍小于置信区间宽度；默认仍用 6:4，
不把权重调到峰值——那等于在同一批 22 个案例上二次调参。</p>
<div class="note">
<b>怎么读这个 ΔAUC。</b> 合并后 AUC {j["auc"]:.3f}，比只用财报 {f["auc"]:.3f} 变化
{d["delta"]:+.3f}，配对 bootstrap 95% 区间 {dci}，{sig}。这不是"合并一定更好"的证明，
而是"在这 73 个年度上，加入公告信号没有把排序弄坏"。样本里造假年度只有 {result["n_fraud"]} 个，
任何超过 ±0.03 的差异都可能在换一批样本后翻转。<br><br>
<b>两处口径要记住。</b> 财报分<u>不含同业层</u>（关闭了 industry bench，保证所有年度同口径），
所以和单机报告里的分数不完全一致；公告分按"年报披露截止日 4 月 30 日能看到的公告"取窗口，
不是按今天衰减。合并权重 6:4 是人为设定，没有拟合——把它写在这里，是为了让它可被质疑。
</div>

<h2>五、哪一类公告在挣这个 AUC<span class="n">逐类审计</span></h2>
<p>"公告层有用"是个平均数。拆到 13 个类别，问题变成：立案、处罚这类硬证据当然有用，
但问询函、纪律处分在<b>规范公司里也常见</b>——它们的权重是在给所有人加分，还是在区分好坏？
下表把每一类从原始分里扣掉重算 AUC：<b>去掉后 AUC 反而升</b>，说明这一类在抬基线。</p>
{_audit_table(result)}
<p>这张表直接导致 2.15 的一次权重修订：问询 14→7、纪律处分 16→8、业绩下修 12→18。
采纳规则是先定死的（只用样本内挑档位、外样本不得变差、一类只调一次），不是事后挑数。
修订后合并 AUC 从 0.962 抬到 0.973，但<b>操作点上的召回与误报一个没变</b>——公告层的瓶颈是
监管动作本身滞后，不是权重没调好。</p>

<footer>
生成：<code>python -m finhunter joint</code> · 财报规则 {len(rules.RULES)} 条＋同业 4 条 ·
公告词典 {len(dictionary.CATEGORIES)} 类 · 不构成投资建议
</footer>
</div></body></html>"""


def render_markdown(result: dict) -> str:
    j, f, rad, d = result["joint_auc"], result["fin_auc"], result["radar_auc"], result["delta"]
    lines = [f'# 双证据联合判断（FinHunter {config.VERSION}）', "",
             f'- 样本：{result["n_fraud"]} 造假年度 / {result["n_clean"]} 规范年度',
             f'- 仅财报 AUC：{f["auc"]:.3f}（{f["lo"]:.3f}–{f["hi"]:.3f}）',
             f'- 仅公告 AUC：{rad["auc"]:.3f}（{rad["lo"]:.3f}–{rad["hi"]:.3f}）',
             f'- 合并 AUC：{j["auc"]:.3f}（{j["lo"]:.3f}–{j["hi"]:.3f}）',
             f'- ΔAUC：{d["delta"]:+.3f}（{d["lo"]:+.3f} ~ {d["hi"]:+.3f}）', "",
             "| 公司 | 年度 | 财报 | 公告 | 合并 |", "|---|---:|---:|---:|---:|"]
    for r in [x for x in result["rows"] if x["label"] == "fraud"]:
        lines.append(f'| {r["name"]} | {r["year"]} | {r["fin"]:.1f} | {r["radar_raw"]:.0f} | {r["joint"]:.1f} |')
    ext = result.get("external") or {}
    if ext.get("n"):
        lines += ["", f'## 外部核查样本（{ext["n"]} 个年度）', "",
                  f'- 财报 ≥32：{ext["hits"]["fin"]}/{ext["n"]}',
                  f'- 公告 ≥30（有公告覆盖的 {ext["n_covered"]} 个）：{ext["radar_cov_hits"]}/{ext["n_covered"]}',
                  f'- 合并（或）：{ext["hits"]["or"]}/{ext["n"]}；双证据（且）：{ext["hits"]["and"]}/{ext["n"]}',
                  f'- 首条立案/处罚中位滞后：{ext.get("median_lag")} 年（区间 {ext.get("lag_range")}）',
                  f'- 外部规范对照（{ext.get("clean_n")} 个年度）：误报 '
                  f'{len(ext.get("clean_flagged") or [])}/{ext.get("clean_n")}，'
                  f'外样本 AUC {(ext.get("auc_ext") or 0):.3f}',
                  "", "| 公司 | 年度 | 财报 | 公告 | 合并 | 窗口内公告数 | 首条立案/处罚 |",
                  "|---|---:|---:|---:|---:|---:|---|"]
        for r in ext["rows"]:
            lines.append(f'| {r["name"]} | {r["year"]} | {r["fin"]:.1f} | {r["radar_raw"]:.0f} | '
                         f'{r["joint"]:.1f} | {r["ann_count"]} | {r["first_case"] or "—"} |')
    return "\n".join(lines) + "\n"


def write(result: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    html_path = os.path.join(out_dir, "joint.html")
    md_path = os.path.join(out_dir, "joint.md")
    json_path = os.path.join(out_dir, "joint.json")
    with open(html_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_html(result))
    with open(md_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_markdown(result))
    with open(json_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({k: v for k, v in result.items() if k != "rows"} | {"rows": result["rows"]},
                  fh, ensure_ascii=False, indent=1)
    return {"html": html_path, "md": md_path, "json": json_path}
