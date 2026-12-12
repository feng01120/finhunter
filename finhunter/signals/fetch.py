"""拉公告。只做一件事：把某只股票在一段时间内的公告列表拿全、落盘、可复现。

接口：东方财富公告搜索（np-anotice-stock）。分页 page_size 最大 100。
缓存文件 data/cache/ann_{code}_{start}_{end}.json，命中缓存不再请求网络。
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.parse

from . import dictionary as config


class FetchError(RuntimeError):
    pass


def _request(code: str, page: int, start: str, end: str, page_size: int = 100,
             timeout: int = 20, retries: int = 3) -> dict:
    params = {
        "sr": "-1",
        "page_size": str(page_size),
        "page_index": str(page),
        "ann_type": "A",
        "client_source": "web",
        "stock_list": code,
        "f_node": "0",
        "s_node": "0",
        "begin_time": start,
        "end_time": end,
    }
    import urllib.error
    import urllib.request

    url = config.API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": config.UA,
        "Referer": config.REFERER,
        "Accept": "application/json, text/plain, */*",
    })
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            last = exc
            time.sleep(0.8 * (attempt + 1))
    raise FetchError(f"{code} 第 {page} 页拉取失败：{last}")


def parse_payload(payload: dict) -> tuple[list[dict], int]:
    """把接口返回整理成 [{date,title,code,name,column}]，并返回总页数。"""
    if not payload or not payload.get("success"):
        raise FetchError("接口返回 success != 1")
    data = payload.get("data") or {}
    rows = []
    for item in data.get("list") or []:
        codes = item.get("codes") or [{}]
        rows.append({
            "date": (item.get("notice_date") or "")[:10],
            "title": (item.get("title") or "").strip(),
            "code": codes[0].get("stock_code", ""),
            "name": codes[0].get("short_name", ""),
            "column": ((item.get("columns") or [{}])[0]).get("column_name", ""),
            "art_code": item.get("art_code", ""),
        })
    total = int(data.get("total_hits") or 0)
    return rows, total


def cache_path(code: str, start: str, end: str, cache_dir: str) -> str:
    return os.path.join(cache_dir, f"ann_{code}_{start}_{end}.json")


def fetch_announcements(code: str, start: str = config.START, end: str = config.END,
                        cache_dir: str = "data/cache", use_cache: bool = True,
                        page_size: int = 100, max_pages: int = 40,
                        sleep: float = 0.25, log=print) -> list[dict]:
    """拉一只股票的全部公告。有缓存直接读，缓存里带 meta 便于审计。"""
    os.makedirs(cache_dir, exist_ok=True)
    path = cache_path(code, start, end, cache_dir)
    if use_cache and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
        return blob["rows"]

    rows: list[dict] = []
    total = None
    page = 1
    while page <= max_pages:
        payload = _request(code, page, start, end, page_size)
        batch, total = parse_payload(payload)
        rows.extend(batch)
        if len(rows) >= total or not batch:
            break
        page += 1
        time.sleep(sleep)

    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"code": code, "start": start, "end": end, "total": total,
                   "fetched_pages": page, "rows": rows}, fh, ensure_ascii=False, indent=1)
    log(f"  {code}: {len(rows)} 条公告（{page} 页）")
    return rows

def fetch_many(codes, start=config.START, end=config.END, cache_dir="data/cache",
               use_cache=True, workers=6, log=print):
    """并发拉多只股票的公告。

    纯网络等待，线程足够；单只内部仍串行翻页，避免对同一接口瞬时打太多请求。
    返回 (ok, failed)：ok 为 {code: rows}，failed 为 [(code, 错误文本)]。
    """
    ok, failed = {}, []
    todo = list(codes)
    if not todo:
        return ok, failed

    def _one(code):
        return code, fetch_announcements(code, start=start, end=end,
                                         cache_dir=cache_dir, use_cache=use_cache,
                                         log=log)

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futures = [(pool.submit(_one, c), c) for c in todo]
        for fut, code in futures:
            try:
                c, rows = fut.result()
                ok[c] = rows
            except Exception as exc:                      # noqa: BLE001 一只失败不拖垮整批
                failed.append((code, str(exc)[:160]))
    log(f"  公告抓取：成功 {len(ok)} 只，失败 {len(failed)} 只")
    return ok, failed
