"""公告词典逐类审计：每一类信号到底是在抓造假，还是在制造噪音。

为什么需要这一页
----------------
`joint` 只告诉你"公告层合并后 AUC 涨了 0.002"，不告诉你这 0.002 是哪一个类别挣来的。
词典是人工定的 13 类、权重 6–40 分，如果某一类在规范公司里也天天出现，
它就是在给所有公司加分——对这种类别，权重再高也只是抬高基线，不提供区分度。

输出三样东西，按类别：
1. 命中率差（造假窗口 − 规范窗口）；
2. 去掉这一类之后，公告层 AUC 的变化（正数 = 这一类在拖后腿）；
3. 在样本内/外样本两组上分别算，只有两组方向一致的结论才值得动权重。

口径与 `yearly.year_score` 完全一致（同一窗口、同一封顶前的原始分），不另建一套。
"""

from __future__ import annotations

import html
import json
import os

from .. import config
from ..stats import _auc_scores
from . import dictionary, yearly


def _cases():
    rows = []
    for code, name, years, *_ in config.FRAUD_CASES:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "fraud", "group": "in"})
    for code, name, years, *_ in config.CLEAN_CASES:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "clean", "group": "in"})
    for code, name, years, _fact in config.EXTERNAL_CASES:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "fraud", "group": "ext"})
    for code, name, years, *_ in config.EXTERNAL_CLEAN_CASES:
        for y in years:
            rows.append({"code": code, "name": name, "year": y, "label": "clean", "group": "ext"})
    return rows


def build(cache_dir: str) -> dict:
    events: dict[str, list] = {}
    rows = []
    for c in _cases():
        code = c["code"]
        if code not in events:
            events[code] = yearly.load_events(code, cache_dir)
        if not yearly.has_announcements(code, cache_dir):
            c = {**c, "covered": False, "raw": 0.0, "cats": {}, "n_ann": 0}
            rows.append(c)
            continue
        raw, cats = yearly.year_score(events[code], c["year"])
        rows.append({**c, "covered": True, "raw": raw, "cats": cats,
                     "n_ann": yearly.coverage(code, c["year"], cache_dir)})

    cats_meta = dictionary.CATEGORIES
    out_rows = []
    for cid, meta in cats_meta.items():
        stat = {"cat": cid, "name": meta["name"], "weight": meta["weight"]}
        for grp in ("in", "ext"):
            sub = [r for r in rows if r["group"] == grp and r["covered"]]
            pos = [r for r in sub if r["label"] == "fraud"]
            neg = [r for r in sub if r["label"] == "clean"]
            f_hit = [r for r in pos if r["cats"].get(cid)]
            c_hit = [r for r in neg if r["cats"].get(cid)]
            stat[f"{grp}_n_pos"] = len(pos)
            stat[f"{grp}_n_neg"] = len(neg)
            stat[f"{grp}_pos_hit"] = len(f_hit)
            stat[f"{grp}_neg_hit"] = len(c_hit)
            stat[f"{grp}_pos_rate"] = round(len(f_hit) / len(pos), 3) if pos else None
            stat[f"{grp}_neg_rate"] = round(len(c_hit) / len(neg), 3) if neg else None
            stat[f"{grp}_lift"] = (round(stat[f"{grp}_pos_rate"] - stat[f"{grp}_neg_rate"], 3)
                                   if pos and neg else None)
            stat[f"{grp}_pts"] = round(sum(r["cats"].get(cid, 0) for r in f_hit), 1)
            if pos and neg:
                full = _auc_scores([r["raw"] for r in pos], [r["raw"] for r in neg])
                without = _auc_scores(
                    [r["raw"] - r["cats"].get(cid, 0.0) for r in pos],
                    [r["raw"] - r["cats"].get(cid, 0.0) for r in neg])
                stat[f"{grp}_auc"] = round(full, 4)
                stat[f"{grp}_auc_wo"] = round(without, 4)
                stat[f"{grp}_auc_delta"] = round(without - full, 4)
            else:
                stat[f"{grp}_auc"] = stat[f"{grp}_auc_wo"] = stat[f"{grp}_auc_delta"] = None
        out_rows.append(stat)

    out_rows.sort(key=lambda r: (r["in_auc_delta"] if r["in_auc_delta"] is not None else 0))
    covered = [r for r in rows if r["covered"]]
    return {
        "version": config.VERSION,
        "n_cases": len(rows),
        "n_covered": len(covered),
        "n_uncached": len(rows) - len(covered),
        "cats": out_rows,
        "rows": rows,
    }


def render_markdown(result: dict) -> str:
    lines = [
        "# 公告词典逐类审计",
        "",
        f"覆盖 {result['n_covered']}/{result['n_cases']} 个公司年度（{result['n_uncached']} 个无公告缓存）。",
        "",
        "`AUC 去掉本类` 与 `AUC 全量` 的差为正，说明这一类删掉后公告层反而更能区分——",
        "即在规范公司里也频繁出现，属于「抬高基线但不提供区分」的类型。",
        "",
        "| 类别 | 权重 | 样本内 命中率 造假/规范 | 内 AUC 差 | 外样本 命中率 造假/规范 | 外 AUC 差 |",
        "|---|---|---|---|---|---|",
    ]
    for r in result["cats"]:
        def rate(g):
            p, n = r.get(f"{g}_pos_rate"), r.get(f"{g}_neg_rate")
            if p is None or n is None:
                return "—"
            return f"{p:.0%} / {n:.0%}"
        def d(g):
            v = r.get(f"{g}_auc_delta")
            return "—" if v is None else f"{v:+.4f}"
        lines.append(f"| {r['name']} | {r['weight']:.0f} | {rate('in')} | {d('in')} | {rate('ext')} | {d('ext')} |")
    return "\n".join(lines) + "\n"


def render_html(result: dict) -> str:
    e = html.escape
    body = []
    for r in result["cats"]:
        cells = []
        for g in ("in", "ext"):
            p, n = r.get(f"{g}_pos_rate"), r.get(f"{g}_neg_rate")
            rate = "—" if p is None or n is None else f"{p:.0%} / {n:.0%}"
            hv = r.get(f"{g}_auc_delta")
            cls = "bad" if (hv is not None and hv > 0.002) else ("good" if (hv is not None and hv < -0.002) else "")
            delta = "—" if hv is None else f'<span class="{cls}">{hv:+.4f}</span>'
            cells.append(f"<td>{rate}</td><td class='num'>{delta}</td>")
        body.append(
            f"<tr><td><b>{e(r['name'])}</b><div class='sub'>{r['cat']}</div></td>"
            f"<td class='num'>{r['weight']:.0f}</td>{cells[0]}{cells[1]}</tr>")

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>公告词典逐类审计 · FinHunter {e(result['version'])}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fa;color:#1f2937;
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1080px;margin:0 auto;padding:32px 24px 64px}}
h1{{font-size:24px;margin:0 0 6px}}.meta{{color:#8b96a6;font-size:13px;margin-bottom:18px}}
.note{{background:#fff;border:1px solid #e5eaf1;border-radius:12px;padding:14px 18px;margin-bottom:18px;
font-size:13px;color:#4b5563}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5eaf1;border-radius:12px;overflow:hidden}}
th,td{{padding:10px 12px;border-bottom:1px solid #eef2f7;text-align:left;font-size:13px}}
thead th{{background:#fafbfd;color:#6b7686;font-size:12px}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}
.sub{{font-size:11px;color:#9aa5b4}}
.bad{{color:#c0392b;font-weight:700}}.good{{color:#1e8449;font-weight:600}}
</style></head><body><div class="wrap">
<h1>公告词典逐类审计</h1>
<div class="meta">FinHunter {e(result['version'])} · 覆盖 {result['n_covered']}/{result['n_cases']} 个公司年度（{result['n_uncached']} 个无公告缓存）</div>
<div class="note">"命中率 造假/规范"是各自窗口内至少出现一次本类信号的年度占比。
"AUC 差"= 去掉本类后的公告层 AUC − 全量 AUC；<b>正值（红）表示这一类删掉反而更好</b>，
说明它在规范公司里同样高频、只抬基线。样本内与外样本分别计算，两组同号才值得动权重。</div>
<table><thead><tr><th>类别</th><th class="num">权重</th><th>样本内 命中率</th><th class="num">内 AUC 差</th>
<th>外样本 命中率</th><th class="num">外 AUC 差</th></tr></thead>
<tbody>{''.join(body)}</tbody></table>
</div></body></html>"""


def write(result: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    jp = os.path.join(out_dir, "signals_audit.json")
    mp = os.path.join(out_dir, "signals_audit.md")
    hp = os.path.join(out_dir, "signals_audit.html")
    slim = {k: v for k, v in result.items() if k != "rows"}
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(slim, f, ensure_ascii=False, indent=2)
    with open(mp, "w", encoding="utf-8") as f:
        f.write(render_markdown(result))
    with open(hp, "w", encoding="utf-8") as f:
        f.write(render_html(result))
    return {"json": jp, "markdown": mp, "html": hp}
