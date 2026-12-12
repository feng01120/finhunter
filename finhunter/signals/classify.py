"""标题分类：一个纯函数，输入标题，输出命中的信号。

规则简单到可以手算：按关键词最长匹配、一类只记一次、命中"回复/摘要"打折。
没有模型，所以也没有"为什么这么判"的黑箱——报告里会把命中的关键词原样列出来。
"""

from __future__ import annotations

from . import dictionary as config


def _dampen(title: str) -> float:
    factor = 1.0
    for word, f in config.DAMPENERS.items():
        if word in title:
            factor = min(factor, f)
    return factor


def classify(title: str) -> list[dict]:
    """返回 [{cat,name,weight,keyword,factor}]；同一类别只保留最长关键词。"""
    title = title or ""
    hits = []
    for cat, spec in config.CATEGORIES.items():
        best = None
        for kw in spec["keywords"]:
            if kw in title and (best is None or len(kw) > len(best)):
                best = kw
        if best is None:
            continue
        factor = _dampen(title)
        hits.append({
            "cat": cat,
            "name": spec["name"],
            "weight": round(spec["weight"] * factor, 3),
            "keyword": best,
            "factor": factor,
        })
    return hits


def is_routine(title: str, hits: list[dict]) -> bool:
    """例行披露判定：命中强信号的一律保留，其余命中例程词的丢弃。"""
    # 只有"立案/处罚"这种新闻性事件能绕过例行过滤；审计意见、资金占用、退市
    # 这些词每年都会出现在专项说明的标题里，不能一概放行。
    if any(h["cat"] in ("CASE", "PEN") for h in hits):
        return False
    return any(word in title for word in config.ROUTINE)


def classify_rows(rows: list[dict]) -> list[dict]:
    """公告 -> 事件流。没有命中的公告直接丢掉（报告只关心有信号的）。"""
    events = []
    seen = set()
    for row in rows:
        key = row.get("art_code") or (row.get("date"), row.get("title"))
        if key in seen:
            continue
        seen.add(key)
        title = row.get("title", "")
        hits = classify(title)
        if not hits or is_routine(title, hits):
            continue
        for hit in hits:
            events.append({
                "date": row.get("date", ""),
                "title": row.get("title", ""),
                "code": row.get("code", ""),
                "name": row.get("name", ""),
                "column": row.get("column", ""),
                **hit,
                "strong": hit["cat"] in config.STRONG,
            })
    events.sort(key=lambda e: e["date"])
    return events
