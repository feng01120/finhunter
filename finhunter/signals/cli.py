"""公告信号层的命令行入口：看缓存、补抓、按年度对账。

合并进来之后，信号层最容易被问的两个问题是"我手上到底有哪些公司的公告"和
"这个年度分是怎么算出来的"。这两个都有命令，不用翻代码。
"""

from __future__ import annotations

import json
import os
import sys

from .. import config
from . import classify, dictionary, fetch, yearly


def _codes_in_sample() -> dict[str, str]:
    tags = {}
    for code, _name, _years, *_ in config.FRAUD_CASES:
        tags[code] = "造假样本"
    for code, _name, _years in config.CLEAN_CASES:
        tags[code] = "规范样本"
    for code, _name, _years, *_ in config.EXTERNAL_CASES:
        tags[code] = "造假外样本"
    for code, _name, _years in config.EXTERNAL_CLEAN_CASES:
        tags[code] = "规范外样本"
    return tags


def cached_files(cache_dir: str) -> list[str]:
    if not os.path.isdir(cache_dir):
        return []
    suffix = f"_{dictionary.START}_{dictionary.END}.json"
    return sorted(f for f in os.listdir(cache_dir) if f.startswith("ann_") and f.endswith(suffix))


def summary(cache_dir: str) -> dict:
    """缓存清单：每家公司多少条公告、多少条信号、覆盖到哪一天。"""
    tags = _codes_in_sample()
    rows = []
    for fname in cached_files(cache_dir):
        code = fname[len("ann_"):-len(f"_{dictionary.START}_{dictionary.END}.json")]
        with open(os.path.join(cache_dir, fname), encoding="utf-8") as fh:
            payload = json.load(fh)
        raw = payload.get("rows", [])
        dates = [str(r.get("date", ""))[:10] for r in raw if r.get("date")]
        events = classify.classify_rows(raw)
        names = payload.get("name") or next(
            (str(r.get("name", "")) for r in raw if r.get("name")), "")
        rows.append({
            "code": code,
            "name": names or (raw[0].get("name", "") if raw else ""),
            "raw": len(raw),
            "signals": len(events),
            "first": min(dates) if dates else "",
            "last": max(dates) if dates else "",
            "tag": tags.get(code, "自选"),
        })
    order = {"造假样本": 0, "规范样本": 1, "造假外样本": 2, "规范外样本": 3, "自选": 4}
    rows.sort(key=lambda r: (order.get(r["tag"], 9), r["code"]))
    return {
        "rows": rows,
        "n_companies": len(rows),
        "n_raw": sum(r["raw"] for r in rows),
        "n_signals": sum(r["signals"] for r in rows),
    }


def score_detail(code: str, year: int, cache_dir: str) -> dict:
    """一个年度的公告分明细：窗口内每条信号、权重、日期、标题。"""
    events = yearly.load_events(code, cache_dir)
    window = yearly.events_for_year(events, year)
    window.sort(key=lambda e: (-e["weight"], e["date"]))
    raw = yearly.coverage(code, year, cache_dir)
    total, cats = yearly.year_score(events, year)
    return {"code": code, "year": year, "raw": raw, "score": total, "cats": cats, "events": window}


def render_summary(result: dict) -> str:
    lines = ["公告信号缓存", ""]
    width = max((len(r["name"]) for r in result["rows"]), default=4)
    for r in result["rows"]:
        lines.append(f'{r["code"]}  {r["name"]:<{width}}  {r["tag"]:<5}  '
                     f'{r["raw"]:>5} 条  信号 {r["signals"]:>4}  {r["first"]}~{r["last"]}')
    lines.append("")
    lines.append(f'{result["n_companies"]} 家公司 / {result["n_raw"]} 条公告 / '
                 f'{result["n_signals"]} 条信号')
    return "\n".join(lines)


def sample_codes() -> list[str]:
    """样本全集（10 造假 + 8 规范 + 11 外样本 + 8 外部规范），去重保序。"""
    return list(_codes_in_sample())


def run(action: str, codes: list[str], cache_dir: str, year: int | None = None,
        out: str = "reports", use_cache: bool = True) -> int:
    if action == "sweep":
        from . import sweep
        res = sweep.build(cache_dir)
        if not res["n_rows"]:
            print("[错误] 没有公告缓存，权重扫描无从谈起：先跑 finhunter signals fetch",
                  file=sys.stderr)
            return 2
        paths = sweep.write(res, out)
        print(f"基准 AUC：内 {res['base_auc']['in']:.4f} / 外 {res['base_auc']['ext']:.4f}"
              f"（{res['n_rows']} 个年度）")
        for p in res["picks"]:
            b = p["best"]
            if not p["change"]:
                print(f"  {p['name']:<10} 维持 ×1")
            else:
                print(f"  {p['name']:<10} ×{b['mult']:g} → 权重 {b['weight']:.0f}→{b['eff_weight']:g}"
                      f"  Δ内 {b['d_in']:+.4f} 外 {b['d_ext']:+.4f}")
        print("报告：" + paths["html"])
        return 0

    if action == "audit":
        from . import audit
        res = audit.build(cache_dir)
        if not res["n_covered"]:
            print("[错误] 没有公告缓存，逐类审计会全是 0：先跑 finhunter signals fetch",
                  file=sys.stderr)
            return 2
        paths = audit.write(res, out)
        print(f"公司年度 {res['n_covered']}/{res['n_cases']} 有公告覆盖，逐类结果：")
        for r in res["cats"]:
            d_in, d_ext = r.get("in_auc_delta"), r.get("ext_auc_delta")
            tags = []
            if d_in is not None and d_in > 0.002:
                tags.append("样本内拖后腿")
            if d_ext is not None and d_ext > 0.002:
                tags.append("外样本拖后腿")
            print(f"  {r['name']:<10} {r['weight']:>4.0f}  "
                  f"命中 内 {r.get('in_pos_rate') or 0:.0%}/{r.get('in_neg_rate') or 0:.0%}  "
                  f"外 {r.get('ext_pos_rate') or 0:.0%}/{r.get('ext_neg_rate') or 0:.0%}  "
                  f"AUCΔ 内 {d_in if d_in is not None else 0:+.4f} 外 {d_ext if d_ext is not None else 0:+.4f}"
                  + ("  ← " + "、".join(tags) if tags else ""))
        print("\n报告：" + paths["html"])
        return 0

    if action == "fetch":
        if not codes:
            codes = sample_codes()      # 不给代码就补抓样本全集，report 依赖这个默认
        ok, failed = fetch.fetch_many(codes, cache_dir=cache_dir, use_cache=use_cache)
        for code in codes:
            if code in ok:
                print(f"{code}: {len(ok[code])} 条")
        if failed:
            for code, err in failed:
                print(f"[错误] {code} 抓取失败：{err}", file=sys.stderr)
            return 1
        return 0

    if action == "score":
        if not codes:
            print("用法：finhunter signals score 600518 --year 2018")
            return 2
        for code in codes:
            if year is None:
                print("需要 --year")
                return 2
            detail = score_detail(code, year, cache_dir)
            print(f'{code} {year}：窗口内公告 {detail["raw"]} 条，信号分 {detail["score"]:.1f}')
            for key, value in sorted(detail["cats"].items(), key=lambda kv: -kv[1]):
                print(f'  {dictionary.CATEGORIES[key]["name"]:<8} {value:.0f}')
            seen = set()
            shown = []
            for ev in detail["events"]:
                if ev["cat"] in seen:
                    continue
                seen.add(ev["cat"])
                shown.append(ev)
            for ev in shown[:12]:
                print(f'    {ev["date"]}  {dictionary.CATEGORIES[ev["cat"]]["name"]:<8}'
                      f'{ev["weight"]:>5.0f}  {ev["title"][:52]}')
        return 0

    print(render_summary(summary(cache_dir)))
    return 0
