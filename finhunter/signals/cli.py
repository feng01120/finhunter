"""公告信号层的命令行入口：看缓存、补抓、按年度对账。

合并进来之后，信号层最容易被问的两个问题是"我手上到底有哪些公司的公告"和
"这个年度分是怎么算出来的"。这两个都有命令，不用翻代码。
"""

from __future__ import annotations

import json
import os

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


def run(action: str, codes: list[str], cache_dir: str, year: int | None = None) -> int:
    if action == "fetch":
        if not codes:
            print("用法：finhunter signals fetch 600518 002415 …")
            return 2
        for code in codes:
            rows = fetch.fetch_announcements(code, cache_dir=cache_dir, use_cache=False)
            print(f"{code}: {len(rows)} 条")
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
