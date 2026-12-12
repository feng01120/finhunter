"""关注名单监控：同一批公司跑第二遍时，只告诉你"哪里变了"。

为什么单独做一个命令
--------------------
单次扫描回答"这家公司现在什么状态"；尽调真正需要的是"跟上次相比，
有没有新出现的红旗、分数是不是跳了"。把这件事做成状态差分，才能
嵌进周报/盯盘流程，而不是每次从头读 30 页报告。

状态文件存的是上一次的分数与命中规则集合，纯 JSON，可纳入版本管理。
"""

from __future__ import annotations

import json
import os
from datetime import datetime

from .engine import ScanResult


def load_codes(path: str) -> list[tuple[str, str]]:
    """读取关注名单：支持 CSV（代码[,名称]）或每行一个代码。"""
    out: list[tuple[str, str]] = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            code = parts[0].zfill(6)
            if not code.isdigit():
                continue
            name = parts[1] if len(parts) > 1 else ""
            out.append((code, name))
    return out


def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(path: str, results: list[ScanResult]) -> None:
    state = load_state(path)
    for r in results:
        state[r.code] = {
            "name": r.name, "year": r.year, "score": r.score, "level": r.level,
            "rules": sorted(h.rule_id for h in r.rule_hits),
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def _cap_note(r: ScanResult) -> str:
    """解释"新增了红旗但分数没动"这种看起来矛盾的情况。

    结构层封顶 40 分，一旦命中合计超过上限，再加一条红旗分数不变——
    这不是 bug，而是设计。但读者看到"新增红旗 + 分数 0 变化"会以为漏算了，
    所以这里把原因直接写出来。
    """
    raw = sum(h.weight for h in r.rule_hits if h.layer == "structure")
    cap = 40.0
    if raw > cap:
        return f"结构层已封顶（命中 {raw:.0f} 分 / 上限 {cap:.0f}），新增证据不改变分数"
    if r.struct_discount < 1.0:
        return f"结构层按 {r.struct_discount:.0%} 折扣计分（年内资产规模剧变）"
    return ""


def diff(old: dict, results: list[ScanResult]) -> list[dict]:
    """逐家比对：分数变化、新增红旗、消失红旗。首次出现的公司标 new。"""
    rows: list[dict] = []
    for r in results:
        prev = old.get(r.code)
        now_rules = {h.rule_id: h.name for h in r.rule_hits}
        if not prev:
            rows.append({
                "code": r.code, "name": r.name, "year": r.year, "score": r.score,
                "level": r.level, "prev_score": None, "delta": None,
                "added": sorted(now_rules.values()), "removed": [], "is_new": True,
                "note": _cap_note(r),
            })
            continue
        prev_rules = set(prev.get("rules", []))
        added = sorted(name for rid, name in now_rules.items() if rid not in prev_rules)
        removed = sorted(rid for rid in prev_rules if rid not in now_rules)
        # 年度切换（比如新一版年报出来）时，分数是跨年比较，不能当成"变了"：
        # 直接相减会让人误以为公司恶化/改善，实际只是口径换了一年。
        year_changed = prev.get("year") != r.year
        delta = None if year_changed else round(r.score - float(prev.get("score", 0.0)), 1)
        note = _cap_note(r) if (not year_changed and added and abs(delta or 0) < 1e-9) else ""
        if year_changed:
            note = (f"年度切换：上期 {prev.get('year')} → 本期 {r.year}，"
                    "分数不可与上期直接比较" + (f"；{note}" if note else ""))
        rows.append({
            "code": r.code, "name": r.name, "year": r.year, "score": r.score,
            "level": r.level, "prev_score": prev.get("score"), "delta": delta,
            "added": added, "removed": removed, "is_new": False,
            "year_changed": year_changed, "note": note,
        })
    rows.sort(key=lambda x: (-(x["delta"] or 0), -x["score"]))
    return rows
