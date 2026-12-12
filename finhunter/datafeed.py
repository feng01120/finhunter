"""数据层：从东方财富公开 F10 接口抓取三大报表，落盘缓存为 JSON。

设计原则：
1. 零第三方依赖（只用标准库 urllib / json），避免环境差异。
2. 抓到的原始行原样缓存，后续任何解析变更都可以离线重跑。
3. 只保留年报（12-31），因为季报是年初至今累计值，跨期比较会失真。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import config

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


class DataFeedError(RuntimeError):
    pass


class DataFeed:
    def __init__(self, cache_dir: str | None = None, use_cache: bool = True):
        self.cache_dir = cache_dir or os.path.join(os.getcwd(), "data", "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.use_cache = use_cache

    # ------------------------------------------------------------ 原始请求
    def _url(self, report: str, code: str, page_size: int) -> str:
        q = {
            "reportName": report,
            "columns": "ALL",
            "pageSize": str(page_size),
            "pageNumber": "1",
            "filter": f'(SECUCODE="{config.secucode(code)}")',
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
            "source": "HSF10",
            "client": "PC",
        }
        return config.EM_BASE + "?" + urllib.parse.urlencode(q)

    def _http_json(self, url: str, retries: int = 3) -> dict[str, Any]:
        last = None
        for i in range(retries):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": UA, "Referer": "https://emweb.securities.eastmoney.com/"},
                )
                with urllib.request.urlopen(req, timeout=25) as r:
                    return json.loads(r.read().decode("utf-8"))
            except Exception as e:  # noqa: BLE001 - 网络异常统一重试
                last = e
                time.sleep(1.2 * (i + 1))
        raise DataFeedError(f"请求失败: {url} -> {last}")

    # ------------------------------------------------------------ 缓存读写
    def _cache_path(self, code: str, report: str) -> str:
        return os.path.join(self.cache_dir, f"{code}_{report}.json")

    def _read_cache(self, code: str, report: str) -> list[dict] | None:
        p = self._cache_path(code, report)
        if self.use_cache and os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)["rows"]
            except Exception:  # noqa: BLE001 - 缓存损坏则重新抓
                return None
        return None

    def _write_cache(self, code: str, report: str, rows: list[dict]) -> None:
        p = self._cache_path(code, report)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"code": code, "report": report, "rows": rows}, f, ensure_ascii=False)

    # ------------------------------------------------------------ 对外接口
    def raw(self, code: str, report: str, page_size: int = 60) -> list[dict]:
        """返回某张报表的全部报告期行（含季报）。"""
        cached = self._read_cache(code, report)
        if cached is not None:
            return cached
        rep_name = config.EM_REPORTS[report]
        payload = self._http_json(self._url(rep_name, code, page_size))
        if not payload.get("success"):
            raise DataFeedError(f"{code} {report} 接口返回失败: {payload.get('message')}")
        rows = (payload.get("result") or {}).get("data") or []
        if rows:
            self._write_cache(code, report, rows)
        return rows

    def annual(self, code: str) -> dict[str, list[dict]]:
        """只保留年报行，按会计年度升序返回四张表。"""
        out: dict[str, list[dict]] = {}
        for report in config.EM_REPORTS:
            rows = self.raw(code, report)
            annual: dict[int, dict] = {}
            for r in rows:
                d = (r.get("REPORT_DATE") or "")[:10]
                if not d.endswith("12-31"):
                    continue
                year = int(d[:4])
                # 同一会计年度若有多条（重述/更正），保留 UPDATE_DATE 最新的一条
                prev = annual.get(year)
                if prev is None or str(r.get("UPDATE_DATE")) > str(prev.get("UPDATE_DATE")):
                    annual[year] = r
            out[report] = [annual[y] for y in sorted(annual, reverse=True)][: config.FETCH_YEARS]
        return out

    def company_name(self, code: str) -> str:
        rows = self.raw(code, "main")
        if rows:
            return rows[0].get("SECURITY_NAME_ABBR") or code
        return code
