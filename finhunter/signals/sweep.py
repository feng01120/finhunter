"""公告类别权重扫描：动一类，看两组 AUC 同时怎么走。

为什么不做"全局最优权重"
------------------------
13 类权重是人工按"证据硬度"定的（立案 40 > 处罚 35 > 问询 14 > 辞职 6）。如果直接拿
样本内 AUC 去拟合 13 个实数，几乎必然过拟合——139 个年度、其中造假只有 48 个，
自由度根本不够。所以这里只做**一次只动一类**的小网格（0 / 0.5 / 1 / 1.5 / 2 倍），
并且要求样本内和外样本**同向改善**才考虑采纳。两组打架就维持原权重，
把分歧写进报告，而不是挑一个好看的数字。

评分口径：原始分 = Σ 命中类别权重（未封顶）。AUC 对单调变换不敏感，但封顶会改变排序，
所以报告里同时给"未封顶 AUC"和"按 60 封顶后的命中/误报"，避免只看一个数。
"""

from __future__ import annotations

import html
import json
import os

from .. import config
from ..stats import _auc_scores
from . import audit, dictionary

MULTS = (0.0, 0.5, 1.0, 1.5, 2.0)


def _score(row: dict, mult: dict[str, float]) -> float:
    return sum(w * mult.get(cid, 1.0) for cid, w in row["cats"].items())


def _operating(rows: list[dict], mult: dict[str, float], thr: float = 30.0) -> tuple[int, int, int, int]:
    pos = [r for r in rows if r["label"] == "fraud"]
    neg = [r for r in rows if r["label"] == "clean"]
    hit = sum(1 for r in pos if _score(r, mult) >= thr)
    fp = sum(1 for r in neg if _score(r, mult) >= thr)
    return hit, len(pos), fp, len(neg)


def build(cache_dir: str, cats: list[str] | None = None) -> dict:
    base = audit.build(cache_dir)
    rows = [r for r in base["rows"] if r["covered"]]
    cats = cats or ["INQ", "DISC", "RESIGN", "PLEDGE", "LATE", "DEBT", "DOWN", "ERR"]
    cats = [c for c in cats if c in dictionary.CATEGORIES]

    def aucs(mult):
        out = {}
        for grp in ("in", "ext"):
            sub = [r for r in rows if r["group"] == grp]
            pos = [r for r in sub if r["label"] == "fraud"]
            neg = [r for r in sub if r["label"] == "clean"]
            out[grp] = round(_auc_scores([_score(r, mult) for r in pos],
                                         [_score(r, mult) for r in neg]), 4)
        return out

    base_auc = aucs({})
    table = []
    for cid in cats:
        w = dictionary.CATEGORIES[cid]["weight"]
        for m in MULTS:
            mult = {cid: m}
            a = aucs(mult)
            hit, n_pos, fp, n_neg = _operating([r for r in rows], mult)
            table.append({
                "cat": cid, "name": dictionary.CATEGORIES[cid]["name"], "weight": w,
                "mult": m, "eff_weight": round(w * m, 1),
                "auc_in": a["in"], "auc_ext": a["ext"],
                "d_in": round(a["in"] - base_auc["in"], 4),
                "d_ext": round(a["ext"] - base_auc["ext"], 4),
                "hit": hit, "n_pos": n_pos, "fp": fp, "n_neg": n_neg,
            })
    # 每一类的最优乘数：要求两组 delta 都不为负，取两组增益和最大者
    picks = []
    for cid in cats:
        cand = [t for t in table if t["cat"] == cid]
        ok = [t for t in cand if t["d_in"] >= -0.0005 and t["d_ext"] >= -0.0005]
        best = max(ok, key=lambda t: t["d_in"] + t["d_ext"]) if ok else None
        cur = next(t for t in cand if t["mult"] == 1.0)
        picks.append({"cat": cid, "name": cur["name"], "current": cur,
                      "best": best, "change": None if best is None else round(best["mult"] - 1, 2)})
    return {"version": config.VERSION, "base_auc": base_auc, "table": table, "picks": picks,
            "n_rows": len(rows)}


def render_markdown(result: dict) -> str:
    lines = ["# 公告类别权重扫描", "",
             f"基准 AUC：样本内 {result['base_auc']['in']:.4f} · 外样本 {result['base_auc']['ext']:.4f}"
             f"（{result['n_rows']} 个有公告覆盖的公司年度）", "",
             "规则：只有样本内、外样本 **同时不为负** 的调整才进入候选；候选之间按两组增益和取最大。", "",
             "| 类别 | 当前权重 | 试验乘数 | 生效权重 | AUC 内 | Δ内 | AUC 外 | Δ外 | ≥30 命中 | 误报 |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for t in result["table"]:
        mark = " ←当前" if t["mult"] == 1.0 else ""
        lines.append(f"| {t['name']}{mark} | {t['weight']:.0f} | ×{t['mult']:g} | {t['eff_weight']:g} "
                     f"| {t['auc_in']:.4f} | {t['d_in']:+.4f} | {t['auc_ext']:.4f} | {t['d_ext']:+.4f} "
                     f"| {t['hit']}/{t['n_pos']} | {t['fp']}/{t['n_neg']} |")
    lines += ["", "## 结论", ""]
    changed = [p for p in result["picks"] if p["change"]]
    if not changed:
        lines.append("没有任何一类在两组上同时改善——**维持现有权重**。")
    else:
        for p in changed:
            b = p["best"]
            lines.append(f"- {p['name']}：×{b['mult']:g}（权重 {b['weight']:.0f} → {b['eff_weight']:g}），"
                         f"Δ内 {b['d_in']:+.4f}、Δ外 {b['d_ext']:+.4f}")
    return "\n".join(lines) + "\n"


def render_html(result: dict) -> str:
    e = html.escape
    rows = []
    for t in result["table"]:
        cls_in = "good" if t["d_in"] > 0.0005 else ("bad" if t["d_in"] < -0.0005 else "")
        cls_ext = "good" if t["d_ext"] > 0.0005 else ("bad" if t["d_ext"] < -0.0005 else "")
        cur = " style='background:#f7f9fc'" if t["mult"] == 1.0 else ""
        rows.append(
            f"<tr{cur}><td>{e(t['name'])}</td><td class='num'>{t['weight']:.0f}</td>"
            f"<td class='num'>×{t['mult']:g}</td><td class='num'>{t['eff_weight']:g}</td>"
            f"<td class='num'>{t['auc_in']:.4f}</td><td class='num {cls_in}'>{t['d_in']:+.4f}</td>"
            f"<td class='num'>{t['auc_ext']:.4f}</td><td class='num {cls_ext}'>{t['d_ext']:+.4f}</td>"
            f"<td class='num'>{t['hit']}/{t['n_pos']}</td><td class='num'>{t['fp']}/{t['n_neg']}</td></tr>")

    picks = []
    for p in result["picks"]:
        if p["change"]:
            b = p["best"]
            picks.append(f"<li><b>{e(p['name'])}</b>：×{b['mult']:g}（{b['weight']:.0f} → {b['eff_weight']:g} 分），"
                         f"Δ内 {b['d_in']:+.4f}、Δ外 {b['d_ext']:+.4f}</li>")
    concl = ("<ul>" + "".join(picks) + "</ul>") if picks else \
        "<p><b>没有任何一类在两组上同时改善——维持现有权重。</b></p>"

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>公告类别权重扫描 · FinHunter {e(result['version'])}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fa;color:#1f2937;
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1120px;margin:0 auto;padding:32px 24px 64px}}
h1{{font-size:24px;margin:0 0 6px}}h2{{font-size:17px;margin:26px 0 10px}}
.meta{{color:#8b96a6;font-size:13px;margin-bottom:18px}}
.note{{background:#fff;border:1px solid #e5eaf1;border-radius:12px;padding:14px 18px;margin-bottom:18px;
font-size:13px;color:#4b5563}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5eaf1;border-radius:12px;overflow:hidden}}
th,td{{padding:8px 10px;border-bottom:1px solid #eef2f7;text-align:left;font-size:12.5px}}
thead th{{background:#fafbfd;color:#6b7686;font-size:12px}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}
.good{{color:#1e8449;font-weight:700}}.bad{{color:#c0392b}}
</style></head><body><div class="wrap">
<h1>公告类别权重扫描</h1>
<div class="meta">FinHunter {e(result['version'])} · {result['n_rows']} 个有公告覆盖的公司年度 ·
基准 AUC 内 {result['base_auc']['in']:.4f} / 外 {result['base_auc']['ext']:.4f}</div>
<div class="note">一次只动一类，乘数 0–2 五档。绿色=该组 AUC 上升，红色=下降。
采纳条件：<b>样本内与外样本同时不为负</b>，再按两组增益和取最大——单组变好不算数。</div>
<table><thead><tr><th>类别</th><th class="num">权重</th><th class="num">乘数</th><th class="num">生效</th>
<th class="num">AUC 内</th><th class="num">Δ内</th><th class="num">AUC 外</th><th class="num">Δ外</th>
<th class="num">≥30 命中</th><th class="num">误报</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<h2>结论</h2>{concl}
</div></body></html>"""


def write(result: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {}
    for key, fn, dump in (("json", "signal_weights.json", None),
                          ("markdown", "signal_weights.md", render_markdown),
                          ("html", "signal_weights.html", render_html)):
        p = os.path.join(out_dir, fn)
        with open(p, "w", encoding="utf-8") as f:
            f.write(dump(result) if dump else json.dumps(result, ensure_ascii=False, indent=2))
        paths[key] = p
    return paths
