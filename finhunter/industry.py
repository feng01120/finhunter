"""同业基准层：用全市场横截面数据，给单个公司一个"相对位置"。

为什么必须有这一层
------------------
原先 32 条规则全是绝对阈值，这在行业之间不可比：
- 白酒的存货周转 1400 天是工艺，服装的 1400 天是压货；
- 创新药的毛利率 90% 是常态，贸易公司的 90% 就是异常；
- 重资产行业的资产负债率 70% 很正常，软件公司的 70% 就很危险。

绝对阈值只能回答"这个数大不大"，回答不了"相对同行大不大"。
这一层把同一报告期、同一行业的全部 A 股拉出来做横截面，算出中位数与分位，
让判断变成"这家公司在同行里排第几"。

数据来源：东方财富业绩报表接口（RPT_LICO_FN_CPD），按报告期分页拉取，
每页 500 条（接口上限），一次拉全 A 股约 23 页，落盘缓存后可完全离线使用。
"""

from __future__ import annotations

import json
import os
import statistics
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from . import config

BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
PAGE_SIZE = 500

# 内部指标名 → 接口字段
METRIC_FIELDS = {
    "gross_margin": "XSMLL",     # 销售毛利率(%)
    "roe": "WEIGHTAVG_ROE",      # 加权平均 ROE(%)
    "rev_growth": "YSTZ",        # 营收同比(%)
    "np_growth": "SJLTZ",        # 净利润同比(%)
    "ocf_ps": "MGJYXJJE",        # 每股经营现金流(元)
    "eps": "BASIC_EPS",          # 基本每股收益(元)
    "revenue": "TOTAL_OPERATE_INCOME",
    "net_profit": "PARENT_NETPROFIT",
}

METRIC_LABELS = {
    "gross_margin": "毛利率",
    "roe": "加权ROE",
    "net_margin": "归母净利率",
    "rev_growth": "营收同比",
    "np_growth": "净利润同比",
    "ocf_to_eps": "每股经营现金流/每股收益",
}


def _num(v: Any) -> float | None:
    if v in (None, "", "-", "--"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


FIN_INDUSTRY_KEYS = ("银行", "证券", "保险", "多元金融", "信托", "期货")


def is_financial_industry(name: str | None) -> bool:
    """东财行业名是否属于金融业。

    金融业的报表模板与工商企业不同：东财 F10 的通用三大报表接口对银行/券商
    直接返回空数据。与其让它表现为"取数失败"，不如在 CLI 层直接说明"不适用"。
    """
    return bool(name) and any(k in name for k in FIN_INDUSTRY_KEYS)


@dataclass
class IndustryBench:
    year: int
    by_industry: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    market: dict[str, list[float]] = field(default_factory=dict)
    industry_of: dict[str, str] = field(default_factory=dict)
    sample_size: dict[str, int] = field(default_factory=dict)
    loaded: bool = False

    # ---------------------------------------------------------- 查询
    def industry(self, code: str) -> str | None:
        return self.industry_of.get(code)

    def values(self, industry: str | None, metric: str) -> list[float]:
        src = self.by_industry.get(industry or "", {}) if industry else {}
        return src.get(metric) or self.market.get(metric) or []

    def median(self, industry: str | None, metric: str) -> float | None:
        vals = self.values(industry, metric)
        return statistics.median(vals) if vals else None

    def percentile(self, industry: str | None, metric: str, value: float | None) -> float | None:
        """返回 value 在该行业中处于第几百分位（0-100，越高越大）。"""
        vals = self.values(industry, metric)
        if not vals or value is None:
            return None
        below = sum(1 for v in vals if v < value)
        equal = sum(1 for v in vals if v == value)
        return (below + 0.5 * equal) / len(vals) * 100.0

    def peers(self, industry: str) -> int:
        return self.sample_size.get(industry, 0)

    def members(self, industry: str) -> list[str]:
        """该行业的全部股票代码（按代码升序）。用于"把一个行业整体扫一遍"。"""
        return sorted(c for c, ind in self.industry_of.items() if ind == industry)

    def match_industries(self, keyword: str) -> list[str]:
        """按关键词模糊匹配行业名，用于提示用户"你说的行业叫什么"。"""
        return sorted({ind for ind in set(self.industry_of.values()) if keyword in ind})


# ---------------------------------------------------------------- 抓取
def _fetch_page(year: int, page: int) -> list[dict]:
    q = {
        "reportName": "RPT_LICO_FN_CPD",
        "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,BOARD_NAME,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,"
                   "WEIGHTAVG_ROE,XSMLL,YSTZ,SJLTZ,MGJYXJJE,BASIC_EPS,REPORTDATE",
        "pageSize": str(PAGE_SIZE),
        "pageNumber": str(page),
        "sortColumns": "SECURITY_CODE",
        "sortTypes": "1",
        "filter": f"(REPORTDATE='{year}-12-31')",
    }
    url = BASE + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://data.eastmoney.com/"})
    with urllib.request.urlopen(req, timeout=40) as r:
        payload = json.loads(r.read().decode("utf-8"))
    if not payload.get("success"):
        return []
    return (payload.get("result") or {}).get("data") or []


def fetch_market_year(year: int, cache_dir: str) -> list[dict]:
    path = os.path.join(cache_dir, f"market_{year}.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)["rows"]
        except Exception:  # noqa: BLE001
            pass

    rows: list[dict] = []
    page = 1
    while page <= 40:
        batch = _fetch_page(year, page)
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        page += 1

    os.makedirs(cache_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"year": year, "rows": rows}, f, ensure_ascii=False)
    return rows


# ---------------------------------------------------------------- 构建
def build(year: int, cache_dir: str = "data/cache", min_peers: int = 8) -> IndustryBench:
    """构建某报告期的行业基准。行业样本少于 min_peers 时自动回落到全市场分位。"""
    bench = IndustryBench(year=year)
    try:
        rows = fetch_market_year(year, cache_dir)
    except Exception:  # noqa: BLE001 - 基准缺失不应阻断主流程
        return bench
    if not rows:
        return bench

    seen: set[str] = set()
    for r in rows:
        code = str(r.get("SECURITY_CODE") or "").zfill(6)
        if not code or code in seen:
            continue
        seen.add(code)
        ind = (r.get("BOARD_NAME") or "").strip() or "未分类"
        bench.industry_of[code] = ind
        bucket = bench.by_industry.setdefault(ind, {})
        bench.sample_size[ind] = bench.sample_size.get(ind, 0) + 1

        for metric, fld in METRIC_FIELDS.items():
            v = _num(r.get(fld))
            if v is None:
                continue
            if metric in ("gross_margin", "roe") and not (-100 <= v <= 200):
                continue
            if metric in ("rev_growth", "np_growth") and not (-10 <= v <= 20):
                continue
            bucket.setdefault(metric, []).append(v)
            bench.market.setdefault(metric, []).append(v)

        # 派生指标：归母净利率
        rev, np_ = _num(r.get("TOTAL_OPERATE_INCOME")), _num(r.get("PARENT_NETPROFIT"))
        if rev and np_ is not None and rev > 0:
            nm = np_ / rev * 100.0
            if -200 <= nm <= 100:
                bucket.setdefault("net_margin", []).append(nm)
                bench.market.setdefault("net_margin", []).append(nm)

        # 派生指标：每股经营现金流 / 每股收益，衡量利润的现金含量
        ocf, eps = _num(r.get("MGJYXJJE")), _num(r.get("BASIC_EPS"))
        if ocf is not None and eps is not None and eps > 0.01:
            ratio = ocf / eps
            if -10 <= ratio <= 20:
                bucket.setdefault("ocf_to_eps", []).append(ratio)
                bench.market.setdefault("ocf_to_eps", []).append(ratio)

    # 样本太薄的行业回落到全市场，避免用 3 家公司算出"行业中位数"
    for ind in list(bench.by_industry):
        if bench.sample_size.get(ind, 0) < min_peers:
            bench.by_industry.pop(ind, None)
    bench.loaded = True
    return bench
