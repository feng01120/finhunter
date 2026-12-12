"""第二个数据源：用新浪的财报 CSV 核对东财的数字。

存在的理由很直接——整条流水线只有一个数据源（东财 F10），而坊间最常见的质疑
就是"你是不是把 API 的脏数据当真了"。这里不引入第二个源来"投票"，只做一件事：
拿同一家公司同一年度的 6 个头部科目，两源各算一遍，差异超过 1% 就摆出来。

两个细节会影响结论的解读：

1. 新浪的接口返回的是**追溯重述后**的最新口径（和东财一样），所以康美 2017 的
   货币资金在两源里都是 42 亿，不是当年原报的 341 亿。两源一致不代表"当年没造假"，
   只代表"两家聚合商拿的是同一份重述报表"。
2. 差异 1%–10% 很常见，来源是合并范围、科目重分类、少数股东口径。真正的"数据
   坏了"通常表现为整列缺失或数量级差异（100 倍、1000 倍）。

所以这个模块的输出用"一致 / 口径差异 / 显著不一致"三级，而不是布尔值。
"""

from __future__ import annotations

import os
import re

BASE = "https://money.finance.sina.com.cn/corp/go.php/"
REPORTS = {
    "balance": "vDOWN_BalanceSheet/displaytype/4/stockid/{code}/ctrl/all.phtml",
    "income": "vDOWN_ProfitStatement/displaytype/4/stockid/{code}/ctrl/all.phtml",
    "cashflow": "vDOWN_CashFlow/displaytype/4/stockid/{code}/ctrl/all.phtml",
}

# 内部科目名 → 新浪行名（精确匹配，行名里带序号前缀的用 _contains）
FIELD_ROWS = {
    "balance": {
        "total_assets": "资产总计",
        "total_liab": "负债合计",
        "total_equity": "所有者权益(或股东权益)合计",
        "cash": "货币资金",
        "ar": "应收账款",
        "inventory": "存货",
    },
    "income": {
        "revenue": "营业收入",
        "net_profit": "净利润",
    },
    "cashflow": {
        "cfo": "经营活动产生的现金流量净额",
    },
}

FIELD_LABELS = {
    "total_assets": "资产总计",
    "total_liab": "负债合计",
    "total_equity": "所有者权益合计",
    "cash": "货币资金",
    "ar": "应收账款",
    "inventory": "存货",
    "revenue": "营业收入",
    "net_profit": "净利润",
    "cfo": "经营现金流净额",
}

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "https://finance.sina.com.cn/"}


def _num(s: str) -> float | None:
    s = (s or "").strip().replace(",", "")
    if not s or s in {"--", "-", "None", "null"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse(text: str, fields: dict[str, str] | None = None) -> dict[int, dict[str, float | None]]:
    """新浪 CSV（制表符分隔）→ {年份: {内部科目: 值}}。

    第一行是表头：报表日期 + 一串 YYYYMMDD；只保留 12-31 的年度列。
    行名里可能带"一、"这类序号，用去序号后的名字匹配。
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {}
    header = [c.strip() for c in lines[0].split("\t")]
    cols: list[tuple[int, int]] = []
    for i, h in enumerate(header[1:], start=1):
        m = re.match(r"(\d{8})", h)
        if m and m.group(1).endswith("1231"):
            cols.append((i, int(m.group(1)[:4])))
    if not cols:
        return {}

    wanted: dict[str, str] = {}
    if fields:
        wanted.update(fields)
    else:
        for fmap in FIELD_ROWS.values():
            for std, row in fmap.items():
                wanted[std] = row

    out: dict[int, dict[str, float | None]] = {y: {} for _, y in cols}
    for ln in lines[1:]:
        parts = ln.split("\t")
        label = re.sub(r"^[一二三四五六七八九十]+、", "", parts[0].strip())
        for std, row in wanted.items():
            if label != row:
                continue
            for idx, year in cols:
                out[year][std] = _num(parts[idx]) if idx < len(parts) else None
    return {y: v for y, v in out.items() if v}


def fetch(code: str, report: str, cache_dir: str = "data/cache",
          use_cache: bool = True) -> dict[int, dict[str, float | None]]:
    """取一家公司一张表的新浪数据，落盘缓存原始字节（gb18030）。"""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"sina_{code}_{report}.csv")
    if use_cache and os.path.exists(path) and os.path.getsize(path) > 200:
        with open(path, encoding="gb18030", errors="replace") as f:
            return parse(f.read(), FIELD_ROWS[report])

    import urllib.request

    url = BASE + REPORTS[report].format(code=code)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=25) as resp:  # noqa: S310
        raw = resp.read()
    text = raw.decode("gb18030", errors="replace")
    with open(path, "w", encoding="gb18030", errors="replace") as f:
        f.write(text)
    return parse(text, FIELD_ROWS[report])


def fetch_all(code: str, cache_dir: str = "data/cache",
              use_cache: bool = True) -> dict[int, dict[str, float | None]]:
    merged: dict[int, dict[str, float | None]] = {}
    for report in REPORTS:
        try:
            data = fetch(code, report, cache_dir=cache_dir, use_cache=use_cache)
        except OSError:
            continue
        for year, fields in data.items():
            merged.setdefault(year, {}).update({k: v for k, v in fields.items() if v is not None})
    return merged


def status_of(diff: float | None) -> str:
    if diff is None:
        return "缺一侧"
    if diff <= 0.01:
        return "一致"
    if diff <= 0.10:
        return "口径差异"
    return "显著不一致"


def compare(panel, sina_fields: dict[str, float | None]) -> list[dict]:
    """单年度的逐科目对照。差异按东财值为分母。"""
    rows = []
    for field, label in FIELD_LABELS.items():
        if field not in sina_fields:
            continue
        a = panel.get(field)
        b = sina_fields.get(field)
        if a is None and b is None:
            continue
        diff = None
        if a not in (None, 0) and b is not None:
            diff = abs(a - b) / abs(a)
        rows.append({
            "field": field, "label": label, "em": a, "sina": b,
            "diff": diff, "status": status_of(diff),
        })
    return rows


def summary(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0, "consistent": 0, "caliber": 0, "mismatch": 0, "max_diff": None}
    diffs = [r["diff"] for r in rows if r["diff"] is not None]
    return {
        "n": len(rows),
        "consistent": sum(1 for r in rows if r["status"] == "一致"),
        "caliber": sum(1 for r in rows if r["status"] == "口径差异"),
        "mismatch": sum(1 for r in rows if r["status"] == "显著不一致"),
        "max_diff": max(diffs) if diffs else None,
    }
