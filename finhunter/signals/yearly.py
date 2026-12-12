"""公告信号层：把公告标题变成"某公司某一年"的分数，供 joint 与财报分对齐。

和独立项目 radar 的区别只有一处：这里按**会计年度**取窗口，而不是按"今天"衰减。
对齐点是年报披露截止日（次年 4 月 30 日）——站在那一天，你能看到的所有公告。
"""

from __future__ import annotations

import os

from . import classify, dictionary


def events_for_year(events: list[dict], year: int) -> list[dict]:
    """[year-01-01, year+1-04-30] 内的信号。窗口与"年报披露时可知"对齐。"""
    start = f"{year}-01-01"
    end = f"{year + 1}-04-30"
    return [e for e in events if start <= e["date"] <= end]


def year_score(events: list[dict], year: int) -> tuple[float, dict[str, float]]:
    """年度信号分：窗口内每类取最大权重，求和。附带各类贡献。"""
    window = events_for_year(events, year)
    best: dict[str, float] = {}
    for ev in window:
        if ev["weight"] > best.get(ev["cat"], 0.0):
            best[ev["cat"]] = ev["weight"]
    return round(sum(best.values()), 2), best


def load_events(code: str, cache_dir: str) -> list[dict]:
    path = os.path.join(cache_dir, f"ann_{code}_{dictionary.START}_{dictionary.END}.json")
    if not os.path.exists(path):
        return []
    import json
    with open(path, encoding="utf-8") as fh:
        rows = json.load(fh)["rows"]
    return classify.classify_rows(rows)


def coverage(code: str, year: int, cache_dir: str) -> int:
    """窗口内**原始公告条数**（不过滤信号）。用来区分"没有信号"和"根本没有公告"。

    泽达易盛、紫晶存储都是 2020 年才上市，2016–2019 年没有公告可看，
    把它们算成"公告没响"会把召回率算低——这是数据覆盖问题，不是模型问题。
    """
    path = os.path.join(cache_dir, f"ann_{code}_{dictionary.START}_{dictionary.END}.json")
    if not os.path.exists(path):
        return 0
    import json
    with open(path, encoding="utf-8") as fh:
        rows = json.load(fh)["rows"]
    start, end = f"{year}-01-01", f"{year + 1}-04-30"
    return len([r for r in rows if start <= str(r.get("date", ""))[:10] <= end])


def has_announcements(code: str, cache_dir: str) -> bool:
    return os.path.exists(os.path.join(
        cache_dir, f"ann_{code}_{dictionary.START}_{dictionary.END}.json"))
