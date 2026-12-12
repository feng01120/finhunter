"""漏报解剖：财报分没到 32 的造假年度，到底差在哪一条证据上。

为什么单独做一页
----------------
`joint` 会告诉你"财报线抓到 14/26"，但不会告诉你剩下 12 个为什么没抓到。是分数差一点点
（28–31），还是压根没触发任何实质规则（<15）？是缺现金流类证据，还是缺资产质量类证据？
这些问题的答案决定下一步该补哪类规则，而不是笼统地说"模型不行"。

口径与 `joint` 的财报分完全一致：不含同业层（bench=None），同一年度面板、同一套规则。
只做诊断，不产生新分数，也不参与任何阈值决策。
"""

from __future__ import annotations

import html
import json
import os

from . import config, datafeed, engine
from .normalize import build_panels

BAND = config.BAND_SUSPECT   # 唯一来源：config.BAND_SUSPECT
FAMILIES = {"CASH": "现金流", "REV": "收入", "AST": "资产质量", "PRF": "利润",
            "ART": "勾稽", "OTH": "其他", "IND": "同业"}


def _cases():
    out = []
    for code, name, years, *_ in config.FRAUD_CASES:
        for y in years:
            out.append({"code": code, "name": name, "year": y, "group": "样本内"})
    for code, name, years, fact in config.EXTERNAL_CASES:
        for y in years:
            out.append({"code": code, "name": name, "year": y, "group": "外部核查", "fact": fact})
    return out


def build(cache_dir: str) -> dict:
    feed = datafeed.DataFeed(cache_dir=cache_dir, use_cache=True)
    panels_cache: dict[str, list] = {}
    rows = []
    for case in _cases():
        code = case["code"]
        if code not in panels_cache:
            try:
                panels_cache[code] = build_panels(code, feed.annual(code))
            except Exception:  # noqa: BLE001 - 单家失败不拖垮整页
                panels_cache[code] = []
        panels = panels_cache[code]
        idx = {p.year: i for i, p in enumerate(panels)}
        if case["year"] not in idx:
            continue
        res = engine.score_year(panels, idx[case["year"]], bench=None)
        if res.score >= BAND:
            continue
        hits = sorted(res.rule_hits, key=lambda h: -h.weight)
        fam_hit = {h.rule_id[:3] for h in hits}
        missing = [name for key, name in FAMILIES.items() if key not in fam_hit]
        rows.append({
            **case,
            "score": res.score,
            "gap": round(BAND - res.score, 1),
            "n_hits": len(hits),
            "top": [{"id": h.rule_id, "name": h.name, "weight": h.weight, "layer": h.layer}
                    for h in hits[:5]],
            "missing_layers": missing,
        })
    rows.sort(key=lambda r: (r["gap"], -r["score"]))
    # 聚合：哪个规则族最常完全缺席（按 rule_id 前缀分族）
    tally: dict[str, int] = {}
    for r in rows:
        for m in r["missing_layers"]:
            if m in ("其他", "同业"):
                continue
            tally[m] = tally.get(m, 0) + 1
    return {
        "version": config.VERSION,
        "band": BAND,
        "n_missed": len(rows),
        "rows": rows,
        "missing_tally": sorted(tally.items(), key=lambda kv: -kv[1]),
    }


def render_markdown(result: dict) -> str:
    lines = [f"# 漏报解剖（财报分 < {result['band']:.0f} 的造假年度）", "",
             f"共 {result['n_missed']} 个年度。缺口 = {result['band']:.0f} − 实得分。", "",
             "| 公司 | 年度 | 组 | 财报分 | 缺口 | 命中条数 | 完全没有证据的族 | 最高权重证据 |",
             "|---|---:|---|---:|---:|---:|---|---|"]
    for r in result["rows"]:
        top = r["top"][0]["name"] if r["top"] else "—"
        lines.append(f"| {r['name']} | {r['year']} | {r['group']} | {r['score']:.1f} | "
                     f"{r['gap']:.1f} | {r['n_hits']} | {'、'.join(r['missing_layers']) or '—'} | {top} |")
    lines += ["", "## 哪一族最常缺席", ""]
    for k, v in result["missing_tally"]:
        lines.append(f"- {k}：{v} 个年度完全没有该类证据")
    return "\n".join(lines) + "\n"


def render_html(result: dict) -> str:
    e = html.escape
    trs = []
    for r in result["rows"]:
        chips = "".join(
            f'<span class="chip">{e(t["name"])} <b>{t["weight"]:.0f}</b></span>' for t in r["top"]) or "—"
        miss = "、".join(r["missing_layers"]) or "—"
        trs.append(
            f"<tr><td><b>{e(r['name'])}</b><div class='sub'>{e(r['code'])}</div></td>"
            f"<td class='num'>{r['year']}</td><td>{e(r['group'])}</td>"
            f"<td class='num'>{r['score']:.1f}</td><td class='num gap'>{r['gap']:.1f}</td>"
            f"<td class='num'>{r['n_hits']}</td><td>{e(miss)}</td><td>{chips}</td></tr>")
    tally = " · ".join(f"{e(k)} {v}" for k, v in result["missing_tally"])
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>漏报解剖 · FinHunter {e(result['version'])}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fa;color:#1f2937;
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:32px 24px 64px}}
h1{{font-size:24px;margin:0 0 6px}}.meta{{color:#8b96a6;font-size:13px;margin-bottom:18px}}
.note{{background:#fff;border:1px solid #e5eaf1;border-radius:12px;padding:14px 18px;
margin-bottom:18px;font-size:13px;color:#4b5563}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5eaf1;border-radius:12px;overflow:hidden}}
th,td{{padding:9px 11px;border-bottom:1px solid #eef2f7;text-align:left;font-size:12.5px;vertical-align:top}}
td:nth-child(3),th:nth-child(3){{white-space:nowrap}}
td:nth-child(1){{min-width:96px}}
thead th{{background:#fafbfd;color:#6b7686;font-size:12px;white-space:nowrap}}
.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.gap{{color:#b03a2e;font-weight:700}}
.sub{{font-size:11px;color:#9aa5b4}}
.chip{{display:inline-block;margin:0 5px 4px 0;padding:1px 8px;border-radius:6px;
background:#eef2f7;color:#4b5563;font-size:11.5px}}
</style></head><body><div class="wrap">
<h1>漏报解剖</h1>
<div class="meta">FinHunter {e(result['version'])} · 财报分 &lt; {result['band']:.0f} 的造假年度 ·
与 joint 同口径（不含同业层）</div>
<div class="note">{result['n_missed']} 个年度没到操作点。<b>缺口 = {result['band']:.0f} − 实得分</b>：
1–3 分是阈值边缘，可通过阈值权衡处理；10 分以上说明这类案子在比率上几乎不留痕，靠加规则很难救。
"完全没有证据的族"指该族一条规则都没命中——它比"差几分"更能说明缺的是哪类证据。<br>
各规则族缺席次数：{tally}</div>
<table><thead><tr><th>公司</th><th class="num">年度</th><th>组</th><th class="num">财报分</th>
<th class="num">缺口</th><th class="num">命中</th><th>完全没有证据的族</th><th>最高权重证据（前 5）</th></tr></thead>
<tbody>{''.join(trs)}</tbody></table>
</div></body></html>"""


def write(result: dict, out_dir: str = "reports") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {}
    jp = os.path.join(out_dir, "misses.json")
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    mp = os.path.join(out_dir, "misses.md")
    with open(mp, "w", encoding="utf-8") as f:
        f.write(render_markdown(result))
    hp = os.path.join(out_dir, "misses.html")
    with open(hp, "w", encoding="utf-8") as f:
        f.write(render_html(result))
    paths.update({"json": jp, "markdown": mp, "html": hp})
    return paths
