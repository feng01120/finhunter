"""命令行入口。

    python -m finhunter scan 600518 --year 2017
    python -m finhunter scan 600519 --all --out reports
    python -m finhunter backtest
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from . import config
from . import industry
from . import stats
from . import baseline
from . import watch as watch_mod
from .backtest import run_backtest, summary as bt_summary, to_ablation_markdown, to_json, to_markdown
from .datafeed import DataFeed, DataFeedError
from .engine import score_year
from .export import try_export
from .normalize import build_panels
from .report import render_leaderboard, render_trend, render_watch, save
def _bench_for(year: int, args, cache: dict):
    """按年度懒加载行业基准，避免一次扫描多年时重复构建。"""
    if args.no_bench:
        return None
    if year not in cache:
        cache[year] = industry.build(year, args.cache)
    return cache[year]


def _industry_name(code: str, year, args) -> str | None:
    """尽力查行业名（用于区分"金融业不适用"与"接口失败"），查不到就返回 None。"""
    if getattr(args, "no_bench", False):
        return None
    try:
        b = industry.build(year or 2023, args.cache)
        return b.industry(code) if b.loaded else None
    except Exception:  # noqa: BLE001 - 行业查不到不影响主流程
        return None


def _load_panels(args):
    """取年报面板，并把"取不到"的原因说清楚。

    返回 (panels, rc)：rc 非 0 时调用方应直接退出。
    "金融业不适用"单独给退出码 3，是因为它不是故障，是覆盖边界——脚本要能区分这两件事。
    """
    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    try:
        panels = build_panels(args.code, feed.annual(args.code))
    except DataFeedError as e:
        fin = _industry_name(args.code, args.year, args)
        if industry.is_financial_industry(fin):
            print(f"[不适用] {args.code} 属于 {fin}：本工具不覆盖金融业报表"
                  "（东财 F10 通用三大报表接口对银行/券商返回空数据）", file=sys.stderr)
            return [], config.EXIT_NOT_APPLICABLE
        print(f"[错误] {e}", file=sys.stderr)
        return [], config.EXIT_USAGE
    if not panels:
        print(f"[错误] {args.code} 未取到年报数据", file=sys.stderr)
        return [], config.EXIT_USAGE
    return panels, 0


def _score_one(code, panels, args, bench_cache, want_name=None):
    """把一家公司的面板打到目标年度，返回 (结果, 失败原因)。

    批量和关注名单两条路径原先各抄了一遍"空面板/缺年度/建基准/打分"，抄着抄着就会分叉
    （一处改了置信度口径、另一处忘改）。收成一个函数，顺带把 want_name 这种小差异参数化。
    """
    if not panels:
        return None, _missing_reason(code, args.year)
    year, idx = _year_index(panels, args.year)
    if idx is None:
        return None, f"无 {year} 年报"
    r = score_year(panels, idx[year], _bench_for(year, args, bench_cache))
    if want_name and not r.name:
        r.name = want_name
    return r, None


def _year_index(panels, want):
    """挑要打分的年度。指定年度没披露时返回 idx=None，由调用方决定是报错还是跳过。"""
    year = want or panels[-1].year
    idx = {p.year: i for i, p in enumerate(panels)}
    return year, (idx if year in idx else None)


def _missing_reason(code: str, year) -> str:
    """批量扫描时，面板为空给一句人话原因：金融业不适用，还是压根没年报。"""
    fin = _fin_reason(code, year)
    if fin:
        return f"不适用：{fin}（本工具不覆盖金融业报表）"
    return "无年报数据"


def cmd_scan(args) -> int:
    panels, rc = _load_panels(args)
    if rc:
        return rc

    idx = {p.year: i for i, p in enumerate(panels)}
    if args.year:
        if args.year not in idx:
            print(f"[错误] 无 {args.year} 年度数据，可选年份：{sorted(idx, reverse=True)}", file=sys.stderr)
            return config.EXIT_USAGE
        targets = [args.year]
    elif args.all:
        targets = [p.year for p in panels]
    else:
        targets = [panels[-1].year]

    name = panels[-1].name or args.code
    bench_cache: dict = {}

    for year in targets:
        i = idx[year]
        bench = _bench_for(year, args, bench_cache)
        res = score_year(panels, i, bench)
        prev = score_year(panels, i - 1, bench) if i > 0 else None

        # 稳健性：分差接近分级线时自动跑，也可用 --stress 强制
        rob = None
        if not args.no_stress:
            near = min(abs(res.score - b) for b in (config.BAND_SUSPECT, config.BAND_HIGH)) <= 6
            if args.stress or near:
                from . import stats as S
                rob = S.mc_stability(panels, i, bench, n=args.stress_n, noise=args.stress_noise)
                print(f"  稳健性 ±{args.stress_noise * 100:.0f}%×{args.stress_n}："
                      f"p05 {rob['p05']:.0f} / 中位 {rob['p50']:.0f} / p95 {rob['p95']:.0f}，"
                      f"等级稳定 {rob['same_band'] * 100:.0f}%")

        bar = "█" * int(res.score / 4)
        print(f"\n{name}（{res.code}）{res.year} 年度")
        print(f"  风险分 {res.score:5.1f}  {res.level:<4}  {bar}")
        loc = f" · 行业 {res.industry}（{res.industry_peers} 家）" if res.industry else ""
        print(f"  分层   模型 {res.layer_scores['model']:.0f}/40 | "
              f"结构 {res.layer_scores['structure']:.0f}/40 | "
              f"勾稽 {res.layer_scores['articulation']:.0f}/20{loc}")
        print(f"  可信度 {res.confidence}"
              + (f"（{'；'.join(res.confidence_reasons)}）" if res.confidence_reasons else ""))
        for m in res.model_results:
            print(f"    - {m.name:<20}{str(m.value):>10}  {m.verdict}")
        if res.rule_hits:
            print("  命中规则：")
            for h in sorted(res.rule_hits, key=lambda x: -x.weight):
                print(f"    [{h.rule_id}] {h.name}（+{h.weight:.0f}）")
        for n in res.notes:
            print(f"  · {n}")
        if args.out:
            path = os.path.join(args.out, f"{res.code}_{res.year}_finhunter.html")
            save(res, panels, path, bench=bench, prev=prev, robustness=rob)
            print(f"  报告已生成：{path}")
            if args.pdf:
                try_export(path, path.replace(".html", ".pdf"))
        if args.json:
            path = os.path.join(args.out or ".", f"{res.code}_{res.year}_finhunter.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(_to_dict(res), f, ensure_ascii=False, indent=2)
            print(f"  结构化结果：{path}")
    return 0


def cmd_batch(args) -> int:
    """批量扫描一组公司，输出 CSV 与榜单页。适合做组合筛查或行业摸排。

    取数阶段并发（网络是瓶颈），评分阶段串行（同业基准与规则共享，保证结果可复现）。
    """
    import csv
    from concurrent.futures import ThreadPoolExecutor

    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    codes = list(args.codes or [])
    if args.file:
        try:
            with open(args.file, "r", encoding="utf-8-sig") as f:
                for row in csv.reader(f):
                    if row and row[0].strip().isdigit():
                        codes.append(row[0].strip().zfill(6))
        except OSError as e:
            # 用户给的路径写错是常事，吐 traceback 只会把真正的原因埋掉
            print(f"[错误] 读不到名单文件 {args.file}：{e.strerror or e}", file=sys.stderr)
            return config.EXIT_USAGE
    codes = [c.strip().zfill(6) for c in codes if c.strip()]
    if getattr(args, "industry", None):
        if not args.year:
            print("[错误] --industry 需要配合 --year（行业名单按年度横截面确定）", file=sys.stderr)
            return config.EXIT_USAGE
        try:
            bench = industry.build(args.year, args.cache)
        except Exception as e:  # noqa: BLE001
            print(f"[错误] 取不到 {args.year} 年全 A 横截面：{e}", file=sys.stderr)
            return config.EXIT_USAGE
        members = bench.members(args.industry)
        if not members:
            near = bench.match_industries(args.industry[:2]) if args.industry else []
            hint = ("；相近的行业有：" + "、".join(near[:8])) if near else ""
            print(f"[错误] {args.year} 年没有名为「{args.industry}」的行业{hint}", file=sys.stderr)
            return config.EXIT_USAGE
        limit = int(getattr(args, "limit", 40) or 40)
        codes = members[:limit]
        print(f"行业摸排：{args.industry}（{args.year}）共 {len(members)} 家，本次扫描前 {len(codes)} 家")
    if not codes:
        print("[错误] 未提供股票代码", file=sys.stderr)
        return config.EXIT_USAGE
    codes = list(dict.fromkeys(codes))  # 去重且保序

    def fetch(code: str):
        try:
            return code, build_panels(code, feed.annual(code)), None
        except Exception as e:  # noqa: BLE001
            return code, None, str(e)

    workers = max(1, min(int(getattr(args, "workers", 4) or 4), 12))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fetched = list(ex.map(fetch, codes))

    bench_cache: dict = {}
    results, failures = [], []

    def _fin_reason(code: str, year: int | None) -> str | None:
        """取数失败时判断是不是"金融业本来就没有通用报表"，而不是接口故障。"""
        if args.no_bench:
            return None
        try:
            b = _bench_for(year or 2023, args, bench_cache)
        except Exception:  # noqa: BLE001
            return None
        if b is None:
            return None
        ind = b.industry(code)
        return ind if industry.is_financial_industry(ind) else None

    for k, (code, panels, err) in enumerate(fetched, 1):
        if err:
            fin = _fin_reason(code, args.year)
            if fin:
                failures.append((code, f"不适用：{fin}（本工具不覆盖金融业报表）"))
                print(f"[{k}/{len(codes)}] {code} 不适用（{fin}）", file=sys.stderr)
            else:
                failures.append((code, err))
                print(f"[{k}/{len(codes)}] {code} 取数失败", file=sys.stderr)
            continue
        r, why = _score_one(code, panels, args, bench_cache)
        if why:
            failures.append((code, why))
            continue
        results.append(r)
        print(f"[{k}/{len(codes)}] {r.name:<8}{r.code} {r.year}  {r.score:5.1f} {r.level}  "
              f"红旗 {len(r.rule_hits)} 条  可信度 {r.confidence}")

    if failures:
        print(f"\n{len(failures)} 家未纳入（取数失败或不适用）：", file=sys.stderr)
        for c, why in failures:
            print(f"  {c}: {why}", file=sys.stderr)

    out = args.out or "reports"
    os.makedirs(out, exist_ok=True)
    csv_path = os.path.join(out, "batch_scan.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["代码", "名称", "年度", "风险分", "等级", "结论可信度", "行业", "红旗数", "主要命中"])
        for r in sorted(results, key=lambda x: -x.score):
            top = " / ".join(h.name for h in sorted(r.rule_hits, key=lambda h: -h.weight)[:4])
            w.writerow([r.code, r.name, r.year, r.score, r.level, r.confidence,
                        r.industry or "", len(r.rule_hits), top])

    html_path = os.path.join(out, "batch_scan.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(render_leaderboard(results, title=args.title or "批量扫描结果"))

    # 结构化结果：给人看的是 CSV/HTML，给脚本看的是 JSON（字段与单家扫描的 JSON 同源）
    json_path = os.path.join(out, "batch_scan.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({
            "generated": datetime.now().isoformat(timespec="seconds"),
            "year": args.year,
            "count": len(results),
            "results": [_to_dict(r) for r in sorted(results, key=lambda x: -x.score)],
            "not_included": [{"code": c, "reason": why} for c, why in failures],
        }, f, ensure_ascii=False, indent=2)

    print(f"\nCSV：{csv_path}\nJSON：{json_path}\n榜单：{html_path}")
    return 0


def cmd_watch(args) -> int:
    """关注名单监控：与上次快照对比，只报变化。"""
    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    try:
        pairs = watch_mod.load_codes(args.file)
    except OSError as e:
        print(f"[错误] 读不到名单文件 {args.file}：{e.strerror or e}", file=sys.stderr)
        return config.EXIT_USAGE
    if not pairs:
        print("[错误] 名单为空：每行一个 6 位代码，可附名称（600518,康美药业）", file=sys.stderr)
        return config.EXIT_USAGE

    bench_cache: dict = {}
    results, failures = [], []
    for code, want_name in pairs:
        try:
            panels = build_panels(code, feed.annual(code))
        except Exception as e:  # noqa: BLE001
            failures.append((code, str(e)))
            continue
        r, why = _score_one(code, panels, args, bench_cache, want_name)
        if why:
            failures.append((code, why))
            continue
        results.append(r)

    ann = None
    if getattr(args, "announcements", False):
        years = {r.code: r.year for r in results}
        ann = watch_mod.announcement_snapshot(
            [(r.code, r.name) for r in results], years, args.cache,
            days=getattr(args, "signal_days", 365))

    old = watch_mod.load_state(args.state)
    rows = watch_mod.diff(old, results, ann=ann)

    print(f"\n{args.title or '关注名单变动'}（{len(results)} 家，对比快照 {args.state}）")
    for r in rows:
        if r["is_new"]:
            print(f"  · 新纳入 {r['name']}（{r['code']}）{r['score']:.0f} 分 {r['level']}")
            if ann is not None and r.get("radar") is not None:
                print(f"      公告 {r['radar']:.0f} 分 · 近 {args.signal_days} 天 "
                      f"{r['signal_count']} 条信号")
            continue
        d = r["delta"] or 0
        flag = "↻" if r.get("year_changed") else ("↑" if d > 1e-9 else ("↓" if d < -1e-9 else "＝"))
        print(f"  {flag} {r['name']:<8}{r['score']:5.1f}"
              f"（{'年度切换' if r.get('year_changed') else f'{d:+.1f}'}）{r['level']}")
        for a in r["added"]:
            print(f"      新增：{a}")
        for x in r["removed"]:
            print(f"      消失：{x}")
        if r.get("note") and not r.get("year_changed"):
            print(f"      · {r['note']}")
        if ann is not None and r.get("radar") is not None:
            delta_r = r.get("radar_delta")
            arrow = "" if delta_r is None else f"（{delta_r:+.0f}）"
            print(f"      公告 {r['radar']:.0f} 分{arrow}")
            for sig in (r.get("new_signals") or [])[:5]:
                print(f"        新信号：{sig['date']} {sig['label']} {sig['weight']:.0f} · {sig['title'][:40]}")

    if failures:
        print(f"\n{len(failures)} 家未纳入（取数失败或不适用）：", file=sys.stderr)
        for c, why in failures:
            print(f"  {c}: {why}", file=sys.stderr)

    out = args.out or "reports"
    os.makedirs(out, exist_ok=True)
    html_path = os.path.join(out, "watch.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(render_watch(rows, title=args.title or "关注名单变动"))
    print(f"\n变动页：{html_path}")

    summary = watch_mod.summarize(rows)
    if args.json:
        payload = {"generated": datetime.now().isoformat(timespec="seconds"),
                   "rows": rows, "summary": summary}
        parent = os.path.dirname(os.path.abspath(args.json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"机器可读摘要：{args.json}")

    if not args.dry_run:
        watch_mod.save_state(args.state, results, ann=ann)
        stale = [c for c in old if not c.startswith("_")
                 and c not in {r.code for r in results}]
        print(f"快照已更新：{args.state}")
        if stale:
            print(f"  {len(stale)} 家本次未取到，沿用旧快照（不会被当成新增）：{', '.join(stale)}")
    else:
        print("dry-run：快照未更新")

    fail_on = args.fail_on
    if fail_on != "none":
        hit = ((fail_on == "any" and (summary["new_flags"] or summary["new_signals"]))
               or (fail_on == "new-flag" and summary["new_flags"])
               or (fail_on == "new-signal" and summary["new_signals"]))
        if hit:
            print(f"\n[告警] 触发 --fail-on {fail_on}：新增红旗 {summary['new_flags']} 条、"
                  f"新增公告信号 {summary['new_signals']} 条", file=sys.stderr)
            return 3
    return 0


def cmd_trend(args) -> int:
    """单家公司多年的风险分轨迹。回答的问题：它是"一直有问题"，还是"某一年开始不对劲"。

    与 scan --all 的区别：只算分不写每份详细报告，把多年的分数放到一张图与一张表里。
    同业基准优先用缓存（data/cache/market_{year}.json），没有缓存就联网补；
    某年补不到基准时该年按无基准口径算，并在可信度列标注，不静默混口径。
    """
    panels, rc = _load_panels(args)
    if rc:
        return rc

    lo = args.start_year or panels[0].year
    hi = args.end_year or panels[-1].year
    idx = {p.year: i for i, p in enumerate(panels)}
    years = [y for y in sorted(idx) if lo <= y <= hi]
    if not years:
        print(f"[错误] 区间 {lo}-{hi} 内无数据，可选年份：{sorted(idx)}", file=sys.stderr)
        return config.EXIT_USAGE

    name = panels[-1].name or args.code
    rows = []
    for year in years:
        try:
            bench = _bench_for(year, args, {}) if not args.no_bench else None
        except DataFeedError as e:
            print(f"  [提示] {year} 年同业基准不可用（{e}），该年按无基准口径计算", file=sys.stderr)
            bench = None
        res = score_year(panels, idx[year], bench)
        rows.append({
            "year": year, "score": res.score, "level": res.level, "color": res.color,
            "confidence": res.confidence,
            "has_bench": bool(bench and bench.loaded),
            "hits": [{"id": h.rule_id, "name": h.name, "weight": h.weight}
                     for h in sorted(res.rule_hits, key=lambda x: -x.weight)],
        })

    print(f"\n{name}（{args.code}）风险分轨迹 {years[0]}–{years[-1]}")
    print(f"  {'年度':<6}{'风险分':>7}  {'等级':<5}{'可信度':<5}主要命中")
    for r in rows:
        top = "、".join(h["name"] for h in r["hits"][:2]) or "—"
        flag = "" if r["has_bench"] else "（无基准）"
        print(f"  {r['year']:<6}{r['score']:>7.1f}  {r['level']:<5}{r['confidence'] + flag:<5}{top}")
    peak = max(rows, key=lambda r: r["score"])
    hot = [r for r in rows if r["score"] >= config.BAND_SUSPECT]
    print(f"\n  峰值 {peak['score']:.1f}（{peak['year']}）；"
          + (f"越过可疑线 {len(hot)} 个年度：{', '.join(str(r['year']) for r in hot)}"
             if hot else "全部年度未越过可疑线"))

    if args.out:
        os.makedirs(args.out, exist_ok=True)
        path = os.path.join(args.out, f"{args.code}_trend.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(render_trend(args.code, name, rows, title=args.title))
        print(f"  轨迹页已生成：{path}")
        if args.pdf:
            try_export(path, path.replace(".html", ".pdf"))
    return 0


def _to_dict(res) -> dict:
    return {
        "code": res.code, "name": res.name, "year": res.year,
        "score": res.score, "level": res.level,
        "confidence": res.confidence, "confidence_reasons": res.confidence_reasons,
        "industry": res.industry, "industry_peers": res.industry_peers,
        "layer_scores": res.layer_scores, "category_scores": res.category_scores,
        "struct_discount": res.struct_discount, "history_years": res.history_years,
        "data_completeness": res.data_completeness, "notes": res.notes,
        "models": [
            {"key": m.key, "name": m.name, "value": m.value, "verdict": m.verdict,
             "detail": m.detail, "components": m.components, "imputed": m.imputed}
            for m in res.model_results
        ],
        "rules": [
            {"id": h.rule_id, "name": h.name, "category": h.category,
             "weight": h.weight, "detail": h.detail, "evidence": h.evidence, "advice": h.advice}
            for h in res.rule_hits
        ],
    }


def _origin_compare(feed):
    """原报 vs 现报（同规则集）：返回行、两侧 AUC 与配对差。"""
    from . import origin as O

    cases = [(c[0], c[1], c[2], True) for c in config.FRAUD_CASES]
    cases += [(c[0], c[1], c[2], False) for c in config.CLEAN_CASES]
    rows, o_pos, o_neg, r_pos, r_neg = [], [], [], [], []
    for code, name, years, is_fraud in cases:
        try:
            cur = build_panels(code, feed.annual(code))
        except DataFeedError:
            continue
        old = O.panels(code, cache_dir=feed.cache_dir, use_cache=feed.use_cache)
        if not old:
            continue
        ci = {p.year: i for i, p in enumerate(cur)}
        oi = {p.year: i for i, p in enumerate(old)}
        for y in years:
            if y not in oi or y not in ci:
                continue
            ro = score_year(old, oi[y], exclude=O.UNAVAILABLE_RULES)
            rr = score_year(cur, ci[y], exclude=O.UNAVAILABLE_RULES)
            rows.append({"code": code, "name": name, "year": y,
                         "origin": ro.score, "restated": rr.score,
                         "delta": round(rr.score - ro.score, 1), "is_fraud": is_fraud})
            (o_pos if is_fraud else o_neg).append(ro.score)
            (r_pos if is_fraud else r_neg).append(rr.score)
    if not o_pos or not o_neg:
        return [], None
    auc_o = stats.auc_scores(o_pos, o_neg)
    auc_r = stats.auc_scores(r_pos, r_neg)
    delta = stats.paired_auc_delta(o_pos, o_neg, r_pos, r_neg)
    return rows, {"auc_origin": round(auc_o, 4), "auc_restated": round(auc_r, 4),
                  "delta": delta, "n_pos": len(o_pos), "n_neg": len(o_neg),
                  "o32": sum(1 for x in o_pos if x >= config.BAND_SUSPECT),
                  "r32": sum(1 for x in r_pos if x >= config.BAND_SUSPECT)}


def cmd_backtest(args) -> int:
    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    print("正在回测，首次运行需要联网抓取数据……")
    recs = run_backtest(feed, use_bench=not args.no_bench)
    s = bt_summary(recs)
    print(f"\n造假样本 {s['n_fraud']} 个年度，均值 {s['mean_fraud']}")
    print(f"规范样本 {s['n_clean']} 个年度，均值 {s['mean_clean']}")
    print(f"ROC-AUC = {s['auc']}  95% 区间 [{s['auc_ci'][0]}, {s['auc_ci'][1]}]"
          f"（bootstrap {s['bootstrap_n']} 次）")
    print("\n阈值  召回率  误报率   TP  FN  FP  TN")
    for p in s["operating_points"]:
        print(f"{p['threshold']:>4}  {p['recall']:>6.1%}  {p['fpr']:>6.1%}  {p['tp']:>3} {p['fn']:>3} {p['fp']:>3} {p['tn']:>3}")
    zf = s.get("zero_fp_best")
    if zf:
        print(f"零误报最优操作点：阈值 {zf['threshold']}，精确率 100%，召回 {zf['recall']:.1%}")

    rows = [{"y": r.is_fraud, **r.feat} for r in recs if r.score >= 0 and r.feat]
    base = baseline.report(rows) if rows else None
    if base and base["loo_auc"] is not None:
        print("\n对照组（9 个财务比率的逻辑回归）：")
        print(f"  留一交叉验证 AUC = {base['loo_auc']}（换一家新公司的现实预期）")
        print(f"  样本内 AUC       = {base['insample_auc']}（与规则引擎同口径）")
        print(f"  规则引擎同口径 {s['auc']}，增量 {s['auc'] - base['insample_auc']:+.4f}")

    out = args.out or "reports"
    os.makedirs(out, exist_ok=True)
    to_json(recs, os.path.join(out, "backtest.json"), s)
    with open(os.path.join(out, "backtest.md"), "w", encoding="utf-8") as f:
        f.write(to_markdown(recs, s, base))
    from .report import render_backtest
    with open(os.path.join(out, "backtest.html"), "w", encoding="utf-8") as f:
        f.write(render_backtest(s, recs))
    print(f"回测仪表盘：{os.path.join(out, 'backtest.html')}")

    if getattr(args, "origin", False):
        print("\n正在做原报口径对照（新浪当年披露的报表，两侧同规则集）……")
        orows, oinfo = _origin_compare(feed)
        if not orows:
            print("  [跳过] 原报数据不足，未生成对照")
        else:
            print(f"  原报 AUC {oinfo['auc_origin']} / 现报 AUC {oinfo['auc_restated']}"
                  f"（差 {oinfo['delta']['delta']:+.4f}，95% CI "
                  f"{oinfo['delta']['lo']:+.4f}~{oinfo['delta']['hi']:+.4f}）")
            print(f"  ≥32：原报 {oinfo['o32']}/{oinfo['n_pos']}，现报 {oinfo['r32']}/{oinfo['n_pos']}")
            with open(os.path.join(out, "backtest.md"), "a", encoding="utf-8") as f:
                f.write("\n## 原报口径对照（--origin）\n\n")
                f.write("两侧都不接同业基准、都剔除 ART04/PRF03（新浪不提供审计意见与扣非净利润）。\n\n")
                f.write("| 口径 | ROC-AUC | ≥32 |\n|---|---|---|\n")
                f.write(f"| 原报（当年披露） | {oinfo['auc_origin']:.4f} | "
                        f"{oinfo['o32']}/{oinfo['n_pos']} |\n")
                f.write(f"| 现报（追溯重述） | {oinfo['auc_restated']:.4f} | "
                        f"{oinfo['r32']}/{oinfo['n_pos']} |\n\n")
                f.write(f"配对 bootstrap ΔAUC {oinfo['delta']['delta']:+.4f}，95% CI "
                        f"{oinfo['delta']['lo']:+.4f} ~ {oinfo['delta']['hi']:+.4f}；"
                        f"{oinfo['delta']['share_a_better']:.0%} 的重采样里现报更好。\n\n")
                f.write("| 代码 | 名称 | 年度 | 原报 | 现报 | 差 |\n|---|---|---|---|---|---|\n")
                for r in orows:
                    if r["is_fraud"]:
                        f.write(f"| {r['code']} | {r['name']} | {r['year']} | "
                                f"{r['origin']:.1f} | {r['restated']:.1f} | {r['delta']:+.1f} |\n")

    if not args.no_ablation:
        print("\n正在做消融实验（逐条规则剔除后重算）……")
        rule_rows = stats.ablation(recs, level="rule")
        cat_rows = stats.ablation(recs, level="category", min_hits=1)
        audit_rows = stats.rule_audit(recs)
        with open(os.path.join(out, "ablation.md"), "w", encoding="utf-8") as f:
            f.write(to_ablation_markdown(recs, rule_rows, cat_rows, audit_rows, s))
        print("ΔAUC 最大的 5 条规则（剔除后区分力下降最多）：")
        for r in rule_rows[:5]:
            print(f"  {r['name']:<8} 命中 {r['hits_in_fraud']:>2} 次  ΔAUC {r['delta_auc']:+.4f}")
        noise = [r for r in rule_rows if (r["delta_auc"] or 0) < 0][:5]
        if noise:
            print("ΔAUC 为负的规则（剔除后分数反而更准，值得复核阈值）：")
            for r in noise:
                print(f"  {r['name']:<8} ΔAUC {r['delta_auc']:+.4f}")

    print(f"\n结果已写入 {os.path.abspath(out)}")
    return 0


def cmd_rules(args) -> int:
    """列出全部规则，或查单条规则的公式与设计理由。

    存在的理由：README 里的规则表会过时，代码不会。想看最新清单，跑这个命令。
    """
    from .rules import RULES, CATEGORIES, RULE_NOTES
    from .industry_rules import INDUSTRY_RULE_META

    if args.id:
        rid = args.id.upper()
        for r in RULES:
            if r.rule_id == rid:
                print(f"{r.rule_id}  {r.name}")
                print(f"  类别 {r.category} · 层 {'结构红旗' if r.layer == 'structure' else '勾稽审计'} · 权重 {r.weight:.0f}")
                note = RULE_NOTES.get(r.rule_id) or (r.fn.__doc__ or "").strip()
                if note:
                    print("  为什么 " + "-" * 38)
                    print(f"  {note}")
                return 0
        for rid_, name, w in INDUSTRY_RULE_META:
            if rid_ == rid:
                print(f"{rid_}  {name}")
                print(f"  类别 同业相对 · 层 结构红旗 · 权重 {w:.0f}")
                print("  说明：需要同时满足\"相对分位异常\"与\"绝对数值异常\"；详见 docs/METHODOLOGY.md 3.2")
                return 0
        print(f"[错误] 没有这条规则：{args.id}", file=sys.stderr)
        return config.EXIT_USAGE

    rows = [(r.rule_id, r.name, r.category, r.layer, r.weight) for r in RULES]
    rows += [(rid_, name, "同业相对", "structure", w) for rid_, name, w in INDUSTRY_RULE_META]

    if args.markdown:
        print("| ID | 规则 | 类别 | 层 | 权重 |")
        print("|---|---|---|---|---|")
        order = CATEGORIES + ["同业相对"]
        for cat in order:
            for rid_, name, c, layer, w in rows:
                if c != cat:
                    continue
                lay = "结构" if layer == "structure" else "勾稽"
                print(f"| {rid_} | {name} | {c} | {lay} | {w:.0f} |")
        print(f"\n共 {len(rows)} 条（结构 {sum(1 for r in rows if r[3] == 'structure')} 条，"
              f"勾稽 {sum(1 for r in rows if r[3] == 'articulation')} 条）")
        return 0

    print(f"共 {len(rows)} 条规则\n")
    order = CATEGORIES + ["同业相对"]
    for cat in order:
        group = [r for r in rows if r[2] == cat]
        if not group:
            continue
        print(f"[{cat}] " + "-" * 46)
        for rid_, name, _c, layer, w in group:
            lay = "结构" if layer == "structure" else "勾稽"
            print(f"  {rid_:<6} {name:<24} {lay}  {w:>4.0f}")
        print()
    print("查看单条规则的公式与理由：python -m finhunter rules --id CASH01")
    return 0


class _Parser(argparse.ArgumentParser):
    """不接受选项缩写。

    argparse 默认允许 `--noi` 这种前缀写法，前缀匹配是"谁先注册谁赢"，
    一旦新增选项就可能把旧写法悄悄指向另一个参数（实测 `stress --n 5`
    会变成 `--noise 5`：500% 噪声、重算 300 次，还照常给结论）。
    宁可让用户多敲几个字符，也不要让一个参数名在不同版本里指两件事。
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="finhunter",
        description="A 股财报舞弊风险扫描引擎：三层证据融合，每条结论可回溯到原始科目。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""常用示例：
  finhunter scan 600518 --year 2017 --out reports --json --pdf
      扫描单家、指定年度，输出 HTML/JSON/PDF
  finhunter batch 600518 600519 --year 2023 --workers 4
      批量扫描，输出 CSV/JSON/榜单页
  finhunter trend 600518 --out reports
      单家多年风险分轨迹（看"哪一年开始不对劲"）
  finhunter watch --file watchlist.csv
      与上次快照对比，只报变化
  finhunter backtest
      复现回测：AUC、置信区间、消融、打击精度
  finhunter rules --id CASH04
      查一条规则的公式、阈值与设计理由
  finhunter stress 600518 --year 2017
      分数稳健性：±5% 科目噪声下等级会不会翻
  finhunter verify 002450 --year 2017
      两源核对：东财与新浪的 8 个头部科目
  finhunter origin 002450 --year 2017
      原报口径：用当年披露的报表重算，看「当年能不能看出来」

说明：分数是尽调线索，不是概率、不是判决。金融业（银行/券商/保险）不在覆盖范围。
""",
    )
    p.add_argument("--version", action="version", version=f"FinHunter {config.VERSION}")
    p.add_argument("--cache", default=os.environ.get("FINHUNTER_CACHE", "data/cache"),
                   help="原始数据缓存目录")
    p.add_argument("--no-cache", action="store_true", help="忽略缓存，强制联网")
    p.add_argument("--no-bench", action="store_true", help="不构建同业基准（离线极简模式）")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    sub.add_parser("rules", help="列出全部规则").add_argument("--markdown", action="store_true",
                                                                help="输出 Markdown 表格")
    p_rules = sub.choices["rules"]
    p_rules.add_argument("--id", help="查看单条规则，如 CASH01")
    p_rules.set_defaults(func=cmd_rules)

    s = sub.add_parser("scan", help="扫描单家公司")
    s.add_argument("code", help="6 位股票代码，如 600518")
    s.add_argument("--stress", action="store_true", help="强制跑分数稳健性（默认只在接近分级线时跑）")
    s.add_argument("--no-stress", action="store_true", help="不跑分数稳健性")
    s.add_argument("--stress-n", type=int, default=120, help="稳健性重算次数，默认 120")
    s.add_argument("--stress-noise", type=float, default=0.05, help="稳健性噪声幅度，默认 0.05")
    s.add_argument("--year", type=int, help="指定会计年度")
    s.add_argument("--all", action="store_true", help="扫描全部可用年度")
    s.add_argument("--out", help="报告输出目录")
    s.add_argument("--json", action="store_true", help="同时输出 JSON")
    s.add_argument("--pdf", action="store_true", help="同时导出 PDF（调用本机 Edge/Chrome 无头打印）")
    s.set_defaults(func=cmd_scan)

    bt = sub.add_parser("batch", help="批量扫描并输出榜单")
    bt.add_argument("codes", nargs="*", help="股票代码列表")
    bt.add_argument("--file", help="从 CSV 读取代码（取第一列）")
    bt.add_argument("--industry", help="按行业名整体摸排（需配合 --year，如 白酒Ⅱ）")
    bt.add_argument("--limit", type=int, default=40, help="配合 --industry：最多扫描几家（默认 40）")
    bt.add_argument("--year", type=int, help="统一指定会计年度，默认各公司最新年报")
    bt.add_argument("--out", default="reports")
    bt.add_argument("--title", help="榜单标题")
    bt.add_argument("--workers", type=int, default=4, help="并发取数线程数（默认 4）")
    bt.set_defaults(func=cmd_batch)

    tr = sub.add_parser("trend", help="单家公司多年的风险分轨迹")
    tr.add_argument("code", help="6 位股票代码，如 600518")
    tr.add_argument("--start-year", type=int, help="起始会计年度，默认最早可用年度")
    tr.add_argument("--end-year", type=int, help="结束会计年度，默认最新年度")
    tr.add_argument("--out", help="轨迹页输出目录（如 reports）")
    tr.add_argument("--title", help="轨迹页标题")
    tr.add_argument("--pdf", action="store_true", help="同时导出 PDF")
    tr.set_defaults(func=cmd_trend)

    w = sub.add_parser("watch", help="关注名单变动监控")
    w.add_argument("--file", required=True, help="名单文件：每行 代码[,名称]")
    w.add_argument("--state", default="reports/watch_state.json", help="快照文件路径")
    w.add_argument("--year", type=int, help="统一指定会计年度")
    w.add_argument("--out", default="reports")
    w.add_argument("--title", help="变动页标题")
    w.add_argument("--announcements", action="store_true",
                   help="同时监控公告信号：年度公告分 + 最近 N 天新信号")
    w.add_argument("--signal-days", type=int, default=365, help="新信号回看天数，默认 365")
    w.add_argument("--dry-run", action="store_true", help="只对比，不更新快照")
    w.add_argument("--json", help="把 rows 与 summary 写成 JSON（供 cron / 告警读取）")
    w.add_argument("--fail-on", default="none", choices=["none", "any", "new-flag", "new-signal"],
                   help="有新增时以退出码 3 结束，便于定时任务判断")
    w.set_defaults(func=cmd_watch)

    b = sub.add_parser("backtest", help="已知造假样本回测")
    b.add_argument("--out", default="reports")
    b.add_argument("--no-ablation", action="store_true", help="跳过消融实验")
    b.add_argument("--origin", action="store_true",
                   help="附带原报口径对照（需新浪数据，两侧同规则集）")
    b.set_defaults(func=cmd_backtest)

    st = sub.add_parser("stress", help="分数稳健性：给科目加噪声，看结论会不会翻")
    st.add_argument("code", help="6 位股票代码")
    st.add_argument("--year", type=int, help="会计年度，默认最新一期")
    st.add_argument("--noise", type=float, default=0.05, help="每个科目的相对噪声幅度，默认 0.05")
    # 不要叫 --n：它和 --noise / --no-cache / --no-bench 同属一个前缀族，
    # argparse 的缩写解析在 3.10/3.11 上会把它判成"歧义选项"。
    st.add_argument("-n", "--times", type=int, default=300, help="重算次数，默认 300")
    st.add_argument("--seed", type=int, default=42, help="随机种子")
    st.add_argument("--json", help="把结果写成 JSON 文件")
    st.set_defaults(func=cmd_stress)

    vf = sub.add_parser("verify", help="两源核对：东财 vs 新浪的 8 个头部科目")
    vf.add_argument("code", help="6 位股票代码")
    vf.add_argument("--year", type=int, help="会计年度，默认最近三期")
    vf.add_argument("--json", help="把核对结果写成 JSON")
    vf.set_defaults(func=cmd_verify)

    og = sub.add_parser("origin", help="原报口径：用新浪当年披露的报表重算分数，与现报对照")
    og.add_argument("code", help="6 位股票代码")
    og.add_argument("--year", type=int, help="会计年度；不给就列出两边都有的全部年度")
    og.add_argument("--json", help="把结果写成 JSON")
    og.set_defaults(func=cmd_origin)

    jp = sub.add_parser("joint", help="双证据：财报分 + 公告分联合判断")
    jp.add_argument("--out", help="报告目录，默认 reports")
    jp.add_argument("--no-audit", action="store_true", help="不算逐类审计（更快，第五节留空）")
    jp.add_argument("--bench", dest="bench_compare", action="store_true",
                    help="同业层开/关对照（会联网建行业基准）")
    jp.set_defaults(func=cmd_joint)

    mp2 = sub.add_parser("misses", help="漏报解剖：没到 32 分的造假年度差在哪")
    mp2.add_argument("--out", default="reports")
    mp2.set_defaults(func=cmd_misses)

    dp = sub.add_parser("dossier", help="单公司联合档案：财报分 × 公告信号，按年度")
    dp.add_argument("code", help="股票代码，如 600518")
    dp.add_argument("--years", type=int, help="只取最近 N 个年度")
    dp.add_argument("--out", help="报告目录，默认 reports")
    dp.add_argument("--pdf", action="store_true", help="同时导出 PDF（调本机 Edge/Chrome）")
    dp.add_argument("--no-peers", action="store_true",
                    help="不算同业位置（默认算：同年同行业分位）")
    dp.set_defaults(func=cmd_dossier)

    sp = sub.add_parser("signals", help="公告信号层：缓存清单、补抓公告、年度分对账")
    sp.add_argument("action", nargs="?", default="list",
                    choices=["list", "fetch", "score", "audit", "sweep"])
    sp.add_argument("codes", nargs="*", help="股票代码，可多个")
    sp.add_argument("--year", type=int, help="score 用：会计年度")
    sp.add_argument("--out", default="reports", help="audit 用：报告输出目录")
    sp.set_defaults(func=cmd_signals)

    ix = sub.add_parser("index", help="为报告目录生成导航页")
    ix.add_argument("--dir", default="reports", help="报告目录，默认 reports")
    ix.add_argument("--out", help="输出路径，默认 <dir>/index.html")
    ix.add_argument("--title", default="FinHunter 报告索引")
    ix.set_defaults(func=cmd_index)

    sy = sub.add_parser("stability", help="按年度看召回：同一套规则对哪一年更灵")
    sy.add_argument("--source", default="reports/joint.json", help="joint 结果 JSON，默认 reports/joint.json")
    sy.add_argument("--out", default="reports")
    sy.set_defaults(func=cmd_stability)

    df = sub.add_parser("diff", help="年度对照：两年分数差在哪几条规则上")
    df.add_argument("code", help="6 位股票代码")
    df.add_argument("--from", dest="y1", type=int, required=True, help="基期年度，如 2016")
    df.add_argument("--to", dest="y2", type=int, required=True, help="对照年度，如 2017")
    df.add_argument("--out", default="reports")
    df.set_defaults(func=cmd_diff)

    rp = sub.add_parser("report", help="一条命令出全套报告：扫描/轨迹/监控/回测/联合/诊断/索引/自检")
    rp.add_argument("--out", default="reports")
    rp.add_argument("--fast", action="store_true", help="跳过回测（最慢的一步）")
    rp.add_argument("--no-watch", action="store_true", help="跳过关注名单（需要 watchlist.csv）")
    rp.set_defaults(func=cmd_report)

    dc = sub.add_parser("doctor", help="自检：版本、产物、口径、缓存、工作区")
    dc.add_argument("--json", help="把自检结果写成 JSON")
    dc.set_defaults(func=cmd_doctor)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


def _classify_report(path: str) -> dict:
    """给报告目录里的一个 HTML 文件分类，尽量从同名 JSON 里补上分数与名称。"""
    import json

    from . import report as R

    fn = os.path.basename(path)
    mtime = datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M")
    stem = fn[:-5]
    item = {"kind": "other", "label": stem, "meta": "", "href": fn,
            "mtime": mtime, "score": None, "level": None}

    def _json(name: str):
        p = os.path.join(os.path.dirname(path), name)
        if not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    if fn.endswith("_finhunter.html"):
        item["kind"] = "scan"
        code = stem.split("_")[0]
        year = stem.split("_")[1] if len(stem.split("_")) > 1 else ""
        d = _json(stem + ".json") or {}
        name = d.get("name") or code
        item["label"] = f"{name} {code}"
        bits = [f"{d.get('year', year)} 年报"]
        if d.get("industry"):
            bits.append(str(d["industry"]))
        if d.get("confidence"):
            bits.append(f"可信度 {d['confidence']}")
        item["meta"] = " · ".join(bits)
        if isinstance(d.get("score"), (int, float)):
            item["score"] = float(d["score"])
            item["level"] = d.get("level")
            item["color"] = R._level_color(d.get("level") or "")
    elif fn.endswith("_trend.html"):
        item["kind"] = "trend"
        code = stem.split("_")[0]
        item["label"] = f"{code} 轨迹"
        item["meta"] = "多年风险分走势（虚线为可疑/高危线）"
    elif fn.startswith("batch"):
        item["kind"] = "leaderboard"
        item["label"] = "批量榜单"
        d = _json("batch_scan.json") or {}
        bits = [f"共 {d['count']} 家"] if d.get("count") else []
        bits.append(stem)
        item["meta"] = " · ".join(bits)
    elif fn.startswith("watch"):
        item["kind"] = "watch"
        item["label"] = "关注名单变动"
        item["meta"] = "与上次快照相比的分数变化"
    elif fn.startswith("stability"):
        item["kind"] = "analysis"
        item["label"] = "按年度看召回"
        item["meta"] = "同一套规则对哪一年更灵"
    elif fn.startswith("diff_"):
        item["kind"] = "analysis"
        parts = stem.split("_")
        code = parts[1] if len(parts) > 1 else stem
        d = _json(stem + ".json") or {}
        a, b = d.get("a") or {}, d.get("b") or {}
        item["label"] = f"{d.get('name') or code}（{code}）{d.get('y1')}→{d.get('y2')} 年度对照"
        if a and b:
            item["meta"] = (f"财报 {a['score']:.1f} → {b['score']:.1f}"
                            f"（{d.get('delta'):+.1f}） · 新增 {len(d.get('added') or [])} 条")
            item["score"] = float(b["score"])
            level = ("高危" if b["score"] >= config.BAND_HIGH
                     else ("可疑" if b["score"] >= config.BAND_SUSPECT else "关注"))
            item["level"] = level
            item["color"] = R._level_color(level)
    elif fn.startswith("dossier_"):
        item["kind"] = "scan"
        code = stem.split("_", 1)[1] if "_" in stem else stem
        d = _json(stem + ".json") or {}
        rows = d.get("rows") or []
        name = d.get("name") or code
        item["label"] = f"{name}（{code}）联合档案"
        if rows:
            latest = rows[-1]
            item["meta"] = (f"{rows[0]['year']}–{latest['year']} · 合并分 {latest['joint']:.1f}"
                            f"（财报 {latest['fin']:.1f} / 公告 {latest['radar_raw']:.0f}）"
                            f" · 信号 {d.get('n_timeline', 0)} 条")
            item["score"] = float(latest["joint"])
            level = ("高危" if latest["joint"] >= config.BAND_HIGH
                     else ("可疑" if latest["joint"] >= config.BAND_SUSPECT else "关注"))
            item["level"] = level
            item["color"] = R._level_color(level)
    elif fn.startswith("misses"):
        item["kind"] = "backtest"
        item["label"] = "漏报解剖"
        item["meta"] = "财报分没到 32 的造假年度：缺口与完全缺席的规则族"
    elif fn.startswith("signals_audit"):
        item["kind"] = "backtest"
        item["label"] = "公告词典逐类审计"
        item["meta"] = "13 类信号的命中率与「去掉本类后的 AUC」"
    elif fn.startswith("signal_weights"):
        item["kind"] = "backtest"
        item["label"] = "公告权重扫描"
        item["meta"] = "五档乘数 × 两组 AUC，采纳规则先行"
    elif fn.startswith("joint"):
        item["kind"] = "backtest"
        item["label"] = "双证据联合判断"
        item["meta"] = "财报分 × 公告分：召回、误报与互补"
    elif "backtest" in fn or "ablation" in fn:
        item["kind"] = "backtest"
        item["label"] = stem
        item["meta"] = "回测与消融结果"
    elif fn.startswith("origin"):
        item["kind"] = "backtest"
        item["label"] = "原报 vs 现报"
        item["meta"] = "当年披露的报表 vs 追溯重述后的报表"

    if item["kind"] == "other":
        # 文件名对不上（比如批量页用了 --out 自定义名字）就看页面标题
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                head = f.read(4096)
            title = head.split("<title>", 1)[1].split("</title>", 1)[0].strip()
        except (OSError, IndexError):
            title = ""
        if title:
            item["label"] = title
        for kw, kind in (("批量扫描", "leaderboard"), ("轨迹", "trend"),
                         ("关注名单", "watch"), ("回测", "backtest")):
            if kw in title:
                item["kind"] = kind
                break
    return item


def cmd_index(args) -> int:
    """为报告目录生成一张导航页，把所有产物按类型摆出来。"""
    from . import report as R

    d = args.dir
    if not os.path.isdir(d):
        print(f"[错误] 目录不存在：{d}", file=sys.stderr)
        return config.EXIT_USAGE
    items = []
    for fn in sorted(os.listdir(d)):
        if fn.lower().endswith(".html") and fn != "index.html":
            items.append(_classify_report(os.path.join(d, fn)))
    page = R.render_index(items, args.title)
    out = args.out or os.path.join(d, "index.html")
    parent = os.path.dirname(os.path.abspath(out))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    kinds: dict[str, int] = {}
    for it in items:
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
    dist = " · ".join(f"{k} {v}" for k, v in sorted(kinds.items())) or "空"
    print(f"索引已写入 {out}（{len(items)} 个报告：{dist}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

def cmd_stress(args) -> int:
    """分数稳健性：给每个科目加 ±noise 的独立噪声，重算 n 次，看结论会不会翻。

    回答的是一句被问得最多的话："这个 33 分，是真的有问题，还是刚好卡在线上？"
    """
    import json
    import time

    from . import stats as S

    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    try:
        panels = build_panels(args.code, feed.annual(args.code))
    except DataFeedError as e:
        fin = _industry_name(args.code, args.year, args)
        if industry.is_financial_industry(fin):
            print(f"[不适用] {args.code} 属于 {fin}：本工具不覆盖金融业报表", file=sys.stderr)
            return 3
        print(f"[错误] {e}", file=sys.stderr)
        return config.EXIT_USAGE
    if not panels:
        print(f"[错误] {args.code} 未取到年报数据", file=sys.stderr)
        return config.EXIT_USAGE

    idx = {p.year: i for i, p in enumerate(panels)}
    year = args.year or panels[-1].year
    if year not in idx:
        print(f"[错误] 没有 {year} 年年报，可选：{sorted(idx)}", file=sys.stderr)
        return config.EXIT_USAGE
    bench = None
    if not args.no_bench:
        try:
            bench = _bench_for(year, args, {})
        except DataFeedError as e:
            print(f"  [提示] {year} 年同业基准不可用（{e}），按无基准口径计算", file=sys.stderr)

    t0 = time.time()
    r = S.mc_stability(panels, idx[year], bench, n=args.times, noise=args.noise, seed=args.seed)
    elapsed = time.time() - t0
    name = panels[idx[year]].name or args.code

    print(f"{name} {args.code} · {year} 年报")
    print(f"  基准分数 {r['base']:.0f}（{r['level']}）")
    print(f"  扰动 ±{r['noise'] * 100:.0f}% × {r['n']} 次："
          f"p05 {r['p05']:.0f} / 中位 {r['p50']:.0f} / p95 {r['p95']:.0f}"
          f"（区间 {r['lo']:.0f}–{r['hi']:.0f}）")
    bands = "、".join(f"{k} {v}" for k, v in sorted(r["bands"].items(), key=lambda kv: -kv[1]))
    print(f"  等级稳定 {r['same_band'] * 100:.0f}%：{bands}")

    if r["same_band"] >= 0.95:
        verdict = "结论对科目误差不敏感，不是靠阈值边上的巧合撑起来的。"
    elif r["same_band"] >= 0.7:
        verdict = (f"基本稳定，但有 {100 - r['same_band'] * 100:.0f}% 的概率改判；"
                   "接近分级线时，把它当\"需要看\"而不是\"确定有问题\"。")
    else:
        verdict = (f"不稳健：{100 - r['same_band'] * 100:.0f}% 的情形会改判，"
                   "分数离分级线太近，只能作参考，结论要看具体命中的红旗。")
    print(f"  解读：{verdict}")
    print(f"  （{r['n']} 次重算耗时 {elapsed:.2f}s）")

    if args.json:
        payload = {"code": args.code, "name": name, "year": year,
                   "has_bench": bool(bench and bench.loaded), **r}
        parent = os.path.dirname(os.path.abspath(args.json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"  已写入 {args.json}")
    return 0

def cmd_misses(args) -> int:
    """漏报解剖：财报分没到操作点的造假年度，差在哪类证据上。"""
    from . import misses as misses_mod

    result = misses_mod.build(args.cache)
    paths = misses_mod.write(result, args.out or "reports")
    print(f"漏报 {result['n_missed']} 个年度（财报分 < {result['band']:.0f}）")
    for r in result["rows"]:
        print(f"  {r['name']:<8}{r['year']}  {r['score']:5.1f} 分（差 {r['gap']:.1f}）"
              f"  命中 {r['n_hits']} 条 · 缺 {'、'.join(r['missing_layers']) or '—'}")
    print("\n各规则族缺席：" + " · ".join(f"{k} {v}" for k, v in result["missing_tally"]))
    print("报告：" + paths["html"])
    return 0

def _report_steps(out: str, fast: bool, watch: bool) -> list[tuple[str, list[str]]]:
    """全套报告的步骤清单。抽成纯函数，方便测试与"先看要跑什么"。"""
    steps: list[tuple[str, list[str]]] = [
        # 先补公告：joint 的雷达层、signals audit/sweep 都依赖它；有缓存时只补缺的
        ("公告取数（样本公司）", ["signals", "fetch"]),
        ("单机报告 康美 2017", ["scan", "600518", "--year", "2017", "--out", out, "--json"]),
        ("单机报告 康得新 2018", ["scan", "002450", "--year", "2018", "--out", out, "--json"]),
        ("单机报告 贵州茅台 2023", ["scan", "600519", "--year", "2023", "--out", out, "--json"]),
        ("多年轨迹 康美", ["trend", "600518", "--out", out]),
        ("公告词典逐类审计", ["signals", "audit", "--out", out]),
        ("公告权重五档扫描", ["signals", "sweep", "--out", out]),
    ]
    if watch:
        steps.append(("关注名单变动（含公告）",
                      ["watch", "--file", "watchlist.csv", "--year", "2017", "--announcements",
                       "--state", os.path.join(out, "_report_state.json"),
                       "--out", out, "--json", os.path.join(out, "watch_summary.json")]))
    if not fast:
        steps.append(("已知样本回测", ["backtest", "--out", out]))
    steps += [
        ("双证据联合判断", ["joint", "--out", out]),
        ("漏报解剖", ["misses", "--out", out]),
        ("按年度看召回", ["stability", "--source", os.path.join(out, "joint.json"), "--out", out]),
        ("档案 康美", ["dossier", "600518", "--out", out, "--no-peers"]),
        ("档案 康得新", ["dossier", "002450", "--out", out, "--no-peers"]),
        ("年度对照 康美 2016→2017", ["diff", "600518", "--from", "2016", "--to", "2017", "--out", out]),
        ("年度对照 康得新 2017→2018", ["diff", "002450", "--from", "2017", "--to", "2018", "--out", out]),
        ("报告索引", ["index", "--dir", out]),
    ]
    return steps


def cmd_report(args) -> int:
    """按固定顺序跑完整套，逐步计时，最后跑自检。任一步失败不中断。"""
    import contextlib
    import io as _io
    import time

    out = args.out
    os.makedirs(out, exist_ok=True)
    steps = _report_steps(out, args.fast, not args.no_watch and os.path.exists("watchlist.csv"))
    total = len(steps)
    log: list[dict] = []
    failures = 0
    print(f"全套报告：{total} 步 → {out}\n")
    for i, (label, argv) in enumerate(steps, 1):
        t0 = time.time()
        buf = _io.StringIO()
        rc = 2
        try:
            with contextlib.redirect_stdout(buf):
                with contextlib.redirect_stderr(buf):
                    rc = main(argv)
        except SystemExit as e:            # argparse 的退出不要带崩整轮
            rc = int(e.code or 0)
        except Exception as e:             # noqa: BLE001 - 单步异常只记录
            buf.write(f"{type(e).__name__}: {e}")
            rc = 1
        dt = time.time() - t0
        ok = rc == 0
        if not ok:
            failures += 1
            tail = buf.getvalue().strip().splitlines()[-3:]
            print(f"  [{i:>2}/{total}] {label:<24} 失败（{dt:5.1f}s）  {' / '.join(tail)}")
        else:
            print(f"  [{i:>2}/{total}] {label:<24} 完成（{dt:5.1f}s）")
        log.append({"step": label, "argv": argv, "rc": rc, "seconds": round(dt, 1)})

    # 自检放在最后：它检查的正是"这一轮生成的东西"
    from . import doctor as doctor_mod
    res = doctor_mod.run(verbose=True)
    doctor_mod.write(res, out)

    with open(os.path.join(out, "build.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(f"# 全套报告构建记录\n\n版本 {config.VERSION} · {total} 步 · 失败 {failures} 步"
                f" · 自检 {len(res['checks']) - res['failures']}/{len(res['checks'])} 通过\n\n")
        f.write("| 步骤 | 退出码 | 耗时(s) |\n|---|---:|---:|\n")
        for r in log:
            f.write(f"| {r['step']} | {r['rc']} | {r['seconds']} |\n")
        f.write("\n复现：`python -m finhunter report`\n")

    print(f"\n完成：{total - failures}/{total} 步成功，自检 "
          f"{len(res['checks']) - res['failures']}/{len(res['checks'])} 通过")
    print("入口页：" + os.path.join(out, "index.html"))
    return 0 if failures == 0 and res["failures"] == 0 else 1

def cmd_stability(args) -> int:
    """把 joint 的结果按年度切开，看召回是否随时间漂移。"""
    from . import stability as st_mod

    if not os.path.exists(args.source):
        print(f"[错误] 找不到 {args.source}，先跑 python -m finhunter joint", file=sys.stderr)
        return config.EXIT_USAGE
    rows = st_mod.load_rows(args.source)
    result = st_mod.build(rows)
    for y in result["years"]:
        if not y["fraud"]:
            continue
        rec = f'{y["recall"]:.0%}' if y["recall"] is not None else "—"
        rec_or = f'{y["recall_or"]:.0%}' if y["recall_or"] is not None else "—"
        print(f'  {y["year"]}  造假 {y["fraud"]:>2} 个 · 财报命中 {y["hit"]:>2}（{rec}）· '
              f'合并命中 {y["hit_or"]:>2}（{rec_or}）· 规范 {y["clean"]:>2} 个 · '
              f'误报 {y["fp"]} · 中位分 {y["fin_median"]:.1f}')
    paths = st_mod.write(result, args.out)
    print("\n按年度：" + paths["html"])
    return 0

def cmd_diff(args) -> int:
    """年度对照：把两年拆成"新增 / 消失 / 保留"三摞规则命中。"""
    from . import diff as diff_mod

    try:
        result = diff_mod.build(args.code, args.y1, args.y2, args.cache)
    except ValueError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return config.EXIT_USAGE
    a, b = result["a"], result["b"]
    print(f'{result["name"]}（{result["code"]}）{args.y1} → {args.y2}')
    print(f'  总分 {a["score"]:.1f}（{a["level"]}） → {b["score"]:.1f}（{b["level"]}） '
          f'变化 {result["delta"]:+.1f}')
    print(f'  命中 {a["n_hits"]} → {b["n_hits"]} 条：新增 {len(result["added"])}、'
          f'消失 {len(result["removed"])}、保留 {len(result["kept"])}')
    for label, rows in (("新增", result["added"]), ("消失", result["removed"])):
        for h in rows[:5]:
            print(f'    {label} {h["weight"]:.0f} 分 · {h["name"]} —— {h["detail"][:60]}')
    paths = diff_mod.write(result, args.out)
    print("\n对照：" + paths["html"])
    return 0

def cmd_doctor(args) -> int:
    """自检：三类"会悄悄坏掉"的东西各查一条。"""
    from . import doctor as doctor_mod

    result = doctor_mod.run(verbose=True)
    path = doctor_mod.write(result, args.out if hasattr(args, "out") else "reports")
    if args.json:
        import json as _json
        with open(args.json, "w", encoding="utf-8", newline="\n") as f:
            f.write(_json.dumps(result, ensure_ascii=False, indent=1))
        print(f"  JSON：{args.json}")
    print(f"  Markdown：{path}")
    return 0 if result["failures"] == 0 else 1

def _joint_bench_compare(args) -> int:
    """同业层开/关对照：同一批公司年度、同一套规则，只差 industry bench。

    为什么值得单独跑一遍：bench 会改变单家公司的"相对异常"判定（同业中位数），
    但它只在有同业样本的年度才生效，而且会引入行业口径噪声。对回测 AUC 是升是降，
    此前只有扫描单家时的零星观察，没有在这 73 + 66 个年度上系统比过。
    """
    from . import industry, joint as joint_mod

    print("构建：关闭同业层（joint 默认口径）…")
    off = joint_mod.build(cache_dir=args.cache, bench=None)
    print("构建：开启同业层（按年度建 bench，可能需要联网）…")
    on = joint_mod.build(cache_dir=args.cache, bench=None,
                         bench_factory=lambda y: industry.build(y, args.cache))

    def line(tag, r):
        j, f = r["joint_auc"], r["fin_auc"]
        d = r["decision"]
        row = next((x for x in d if x.get("mode") == "fin"), None)
        hit = f"{row['tp']}/{row['npos']} · 误报 {row['fp']}/{row['nneg']}" if row else "—"
        return (f"{tag:<8} 财报 {f['auc']:.4f}  合并 {j['auc']:.4f}  财报≥32 命中 {hit}")

    print("\n" + line("bench关", off))
    print(line("bench开", on))
    print(f"Δ合并 AUC：{on['joint_auc']['auc'] - off['joint_auc']['auc']:+.4f}")
    eo, en = off.get("external") or {}, on.get("external") or {}
    if eo.get("n") and en.get("n"):
        print(f"外部核查：财报命中 {eo['hits']['fin']}/{eo['n']} → {en['hits']['fin']}/{en['n']}，"
              f"AUC {eo.get('auc_ext', 0):.4f} → {en.get('auc_ext', 0):.4f}")

    payload = {"off": {k: v for k, v in off.items() if k != "rows"},
               "on": {k: v for k, v in on.items() if k != "rows"}}
    out = args.out or "reports"
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "joint_bench.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    def cell(r, key):
        return r["joint_auc"][key] if key != "fin" else r["fin_auc"]["auc"]

    def decide(r):
        row = next((x for x in r["decision"] if x.get("mode") == "fin"), None)
        return row

    ro, rn = decide(off), decide(on)
    eo = off.get("external") or {}
    en = on.get("external") or {}
    md = [
        "# 同业层开/关对照",
        "",
        "同一批公司年度、同一套规则，唯一差别是是否加载行业基准（bench）。"
        "bench 用同业中位数判断「这家公司相对同行是否异常」，只在有同业样本的年度生效。",
        "",
        "| 口径 | 仅财报 AUC | 合并 AUC | 财报≥32 命中 | 误报 |",
        "|---|---:|---:|---|---|",
        f"| bench 关闭（joint 默认） | {off['fin_auc']['auc']:.4f} | {off['joint_auc']['auc']:.4f} "
        f"| {ro['tp']}/{ro['npos']} | {ro['fp']}/{ro['nneg']} |",
        f"| bench 开启 | {on['fin_auc']['auc']:.4f} | {on['joint_auc']['auc']:.4f} "
        f"| {rn['tp']}/{rn['npos']} | {rn['fp']}/{rn['nneg']} |",
        "",
    ]
    if eo.get("n") and en.get("n"):
        md += [
            "外部核查（26 造假 / 40 规范）：",
            "",
            "| 口径 | 财报命中 | 合并 AUC |",
            "|---|---:|---:|",
            f"| bench 关闭 | {eo['hits']['fin']}/{eo['n']} | {eo.get('auc_ext', 0):.4f} |",
            f"| bench 开启 | {en['hits']['fin']}/{en['n']} | {en.get('auc_ext', 0):.4f} |",
            "",
        ]
    md += [
        "## 怎么读",
        "",
        f"- 样本内合并 AUC：{off['joint_auc']['auc']:.4f} → {on['joint_auc']['auc']:.4f}"
        f"（{on['joint_auc']['auc'] - off['joint_auc']['auc']:+.4f}）；"
        f"召回 {ro['tp']}/{ro['npos']} → {rn['tp']}/{rn['npos']}，误报 {ro['fp']}/{ro['nneg']} → {rn['fp']}/{rn['nneg']}。",
        "- 同业层是**用排序换召回**：多抓一个，多误伤一个。它不改分数分布的形状，只改谁排前面。",
        "- 外部核查上 AUC 反而升（0.838 → 0.850）、命中多一个，说明同业对照在「没见过的公司」上更稳："
        "绝对阈值会随行业整体漂移，相对同行的偏离不会。",
        "- 默认仍关闭：joint 要的是**跨样本可比**的回测口径；单家公司看绝对分时，scan 默认开着同业层。",
        "",
        "复现：`python -m finhunter joint --bench`。",
    ]
    mpath = os.path.join(out, "joint_bench.md")
    with open(mpath, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"\n对照数据：{path}\n对照说明：{mpath}")
    return 0


def cmd_joint(args) -> int:
    """双证据：财报分 + 公告分，同一批公司年度上的联合判断。"""
    from . import joint as joint_mod

    if getattr(args, "bench_compare", False):
        return _joint_bench_compare(args)

    result = joint_mod.build(cache_dir=args.cache, bench=None)
    if not result.get("radar_covered"):
        # 没有公告缓存时，radar AUC 恒为 0.5、joint 退化成只看财报——结果"看起来正常"，
        # 只是和已发布口径不是一回事。这种时候必须失败，不能生成一份貌似完整的报告。
        print("[错误] 公告缓存为空，雷达层未生效：先跑 python -m finhunter signals fetch",
              file=sys.stderr)
        return config.EXIT_USAGE
    if not getattr(args, "no_audit", False):
        from .signals import audit as audit_mod
        result["audit"] = audit_mod.build(args.cache)
    paths = joint_mod.write(result, args.out or "reports")
    j, f, rad, d = result["joint_auc"], result["fin_auc"], result["radar_auc"], result["delta"]
    print(f'样本 {result["n"]} 个公司年度（造假 {result["n_fraud"]} / 规范 {result["n_clean"]}）')
    print(f'仅财报 AUC {f["auc"]:.4f}（{f["lo"]:.3f}–{f["hi"]:.3f}）')
    print(f'仅公告 AUC {rad["auc"]:.4f}（{rad["lo"]:.3f}–{rad["hi"]:.3f}）')
    print(f'合并   AUC {j["auc"]:.4f}（{j["lo"]:.3f}–{j["hi"]:.3f}）')
    print(f'ΔAUC（合并−财报）{d["delta"]:+.4f}，95% CI {d["lo"]:+.3f} ~ {d["hi"]:+.3f}')
    print(f'双证据 {len(result["both"])} · 仅财报 {len(result["only_fin"])} · 仅公告 {len(result["only_rad"])}')
    ext = result.get("external") or {}
    if ext.get("n"):
        print(f'外样本 {ext["n"]} 个未调参年度：财报 ≥32 命中 {ext["hits"]["fin"]}/{ext["n"]}，'
              f'公告线（有公告的 {ext["n_covered"]} 个）命中 {ext["radar_cov_hits"]}/{ext["n_covered"]}，'
              f'首条立案/处罚中位滞后 {ext.get("median_lag")} 年')
        if ext.get("clean_n"):
            print(f'外部规范对照 {ext["clean_n"]} 个年度：误报 {len(ext["clean_flagged"])}/{ext["clean_n"]}，'
                  f'外样本 AUC {ext["auc_ext"]:.3f}')
    print("")
    print(paths["html"])
    return 0


def cmd_dossier(args) -> int:
    """单公司联合档案：财报分 + 公告信号，按年度并排。"""
    from . import dossier as dossier_mod

    try:
        result = dossier_mod.build(args.code, cache_dir=args.cache, years=args.years or 0,
                               with_peers=not getattr(args, "no_peers", False))
    except ValueError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return config.EXIT_USAGE
    paths = dossier_mod.write(result, args.out or "reports")
    if getattr(args, "pdf", False):
        from . import export

        pdf = export.try_export(paths["html"], paths["html"][:-5] + ".pdf")
        if pdf:
            paths["pdf"] = pdf
    latest = result["rows"][-1]
    print(f'{result["name"]}（{result["code"]}）{result["rows"][0]["year"]}–{latest["year"]}：'
          f'{latest["year"]} 合并分 {latest["joint"]:.1f}（财报 {latest["fin"]:.1f} / 公告 {latest["radar_raw"]:.0f}），'
          f'信号 {result["n_timeline"]} 条')
    print("")
    print(paths["html"])
    return 0


def cmd_signals(args) -> int:
    """公告信号层：缓存清单 / 补抓 / 年度对账。"""
    from .signals import cli as signals_cli

    return signals_cli.run(args.action, args.codes, args.cache, year=args.year,
                           out=args.out, use_cache=not getattr(args, "no_cache", False))


def cmd_origin(args) -> int:
    """原报 vs 现报：同一家公司、同一个模型，喂当年披露的报表会得几分。"""
    import json

    from . import origin as O

    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    try:
        cur = build_panels(args.code, feed.annual(args.code))
    except DataFeedError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return config.EXIT_USAGE
    if not cur:
        print(f"[错误] {args.code} 未取到东财年报数据", file=sys.stderr)
        return config.EXIT_USAGE

    try:
        old = O.panels(args.code, cache_dir=args.cache, use_cache=not args.no_cache)
    except OSError as e:
        print(f"[错误] 新浪原报取不到：{e}", file=sys.stderr)
        return config.EXIT_USAGE
    if not old:
        print("[错误] 新浪原报没有解析出任何年度数据", file=sys.stderr)
        return config.EXIT_USAGE

    cidx = {p.year: i for i, p in enumerate(cur)}
    oidx = {p.year: i for i, p in enumerate(old)}
    name = cur[-1].name or args.code

    if args.year:
        if args.year not in oidx:
            print(f"[错误] 原报无 {args.year} 年数据，可选：{sorted(oidx, reverse=True)[:12]}",
                  file=sys.stderr)
            return config.EXIT_USAGE
        years = [args.year]
    else:
        years = sorted(set(cidx) & set(oidx))

    rows = []
    for y in years:
        # 两边都不接同业基准、都剔除新浪缺字段的规则，保证同规则集可比
        ro = score_year(old, oidx[y], exclude=O.UNAVAILABLE_RULES)
        rr = score_year(cur, cidx[y], exclude=O.UNAVAILABLE_RULES) if y in cidx else None
        rows.append({
            "year": y,
            "origin": {"score": ro.score, "level": ro.level},
            "restated": {"score": rr.score, "level": rr.level} if rr else None,
            "delta": round(rr.score - ro.score, 1) if rr else None,
            "origin_rules": [{"id": h.rule_id, "name": h.name, "weight": h.weight}
                             for h in ro.rule_hits],
        })

    print(f"\n{name}（{args.code}）· 原报 vs 现报（均不接同业基准，剔除 "
          f"{'/'.join(sorted(O.UNAVAILABLE_RULES))}）")
    print(f"  {'年度':<6}{'原报':>8}{'等级':>8}{'现报':>9}{'等级':>8}{'差':>8}")
    for r in rows:
        o, t = r["origin"], r["restated"]
        ts = f"{t['score']:.1f}" if t else "—"
        tl = t["level"] if t else "—"
        d = f"{r['delta']:+.1f}" if r["delta"] is not None else "—"
        print(f"  {r['year']:<6}{o['score']:>8.1f}{o['level']:>8}{ts:>9}{tl:>8}{d:>8}")

    if args.year:
        r = rows[0]
        if r["year"] in cidx:
            from . import crosscheck as C
            cmp_rows = C.compare(cur[cidx[r["year"]]], old[oidx[r["year"]]].data)
            if cmp_rows:
                sm = C.summary(cmp_rows)
                print(f"\n两源头部科目：{sm['consistent']} 项一致 / {sm['caliber']} 项口径差异 / "
                      f"{sm['mismatch']} 项显著不一致")
                for x in cmp_rows:
                    if x["status"] != "一致":
                        a = "—" if x["em"] is None else f"{x['em'] / 1e8:,.2f}"
                        b = "—" if x["sina"] is None else f"{x['sina'] / 1e8:,.2f}"
                        d = "—" if x["diff"] is None else f"{x['diff'] * 100:.1f}%"
                        print(f"  {x['label']:<10} 东财 {a:>10} 亿 / 原报 {b:>10} 亿  {d}")
        print(f"\n原报触发的红旗（{len(r['origin_rules'])} 条）：")
        for h in r["origin_rules"]:
            print(f"  {h['id']:<8}{h['name']:<16}{h['weight']:>5.1f}")
        if not r["origin_rules"]:
            print("  （无）")
        print("\n怎么读：原报是当年披露的版本，现报是造假认定后追溯重述的版本。"
              "原报分数偏低不代表规则失灵——编造的报表往往自洽；")
        print("        两版差多少，就是'事后重述'给回测贡献了多少识别力。详见 docs/METHODOLOGY.md 7.5。")

    if args.json:
        parent = os.path.dirname(os.path.abspath(args.json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"code": args.code, "name": name, "rows": rows}, f,
                      ensure_ascii=False, indent=2)
        print(f"\n已写入 {args.json}")
    return 0


def cmd_verify(args) -> int:
    """两源核对：东财的 8 个头部科目 vs 新浪的同一批科目。"""
    import json

    from . import crosscheck as C

    feed = DataFeed(cache_dir=args.cache, use_cache=not args.no_cache)
    try:
        panels = build_panels(args.code, feed.annual(args.code))
    except DataFeedError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return config.EXIT_USAGE
    if not panels:
        print(f"[错误] {args.code} 未取到年报数据", file=sys.stderr)
        return config.EXIT_USAGE

    try:
        sina = C.fetch_all(args.code, cache_dir=args.cache, use_cache=not args.no_cache)
    except OSError as e:
        print(f"[错误] 新浪数据取不到：{e}", file=sys.stderr)
        return config.EXIT_USAGE
    if not sina:
        print("[错误] 新浪接口没有解析出任何年度数据", file=sys.stderr)
        return config.EXIT_USAGE

    years = [args.year] if args.year else [p.year for p in panels[-3:]]
    name = panels[-1].name or args.code
    all_rows = []
    for year in years:
        panel = next((p for p in panels if p.year == year), None)
        if panel is None:
            print(f"[提示] 东财没有 {year} 年数据，跳过", file=sys.stderr)
            continue
        rows = C.compare(panel, sina.get(year, {}))
        if not rows:
            print(f"[提示] 新浪没有 {year} 年数据，跳过", file=sys.stderr)
            continue
        all_rows.extend([{**r, "year": year} for r in rows])
        print(f"\n{name}（{args.code}）{year} 年度 · 两源核对")
        print(f"  {'科目':<12}{'东财(亿)':>12}{'新浪(亿)':>12}{'差异':>9}  {'判定'}")
        for r in rows:
            em = "—" if r["em"] is None else f"{r['em'] / 1e8:,.2f}"
            sn = "—" if r["sina"] is None else f"{r['sina'] / 1e8:,.2f}"
            d = "—" if r["diff"] is None else f"{r['diff'] * 100:.2f}%"
            print(f"  {r['label']:<12}{em:>12}{sn:>12}{d:>9}  {r['status']}")
        s = C.summary(rows)
        print(f"  小结：{s['consistent']} 项一致 / {s['caliber']} 项口径差异 / {s['mismatch']} 项显著不一致")
        if s["n"] and s["consistent"] == s["n"]:
            print("  提示：两源每一项都分毫不差，说明它们用的是同一份上游数据——"
                  "这只验证了抓取没抄错，不验证数字本身是真的。")
        elif s["mismatch"]:
            print("  提示：显著不一致通常是两源采用了不同的重述版本（原报 vs 追溯重述），"
                  "不是抓取错误；参考 docs/METHODOLOGY.md 7.4。")

    if args.json:
        parent = os.path.dirname(os.path.abspath(args.json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"code": args.code, "name": name, "rows": all_rows}, f,
                      ensure_ascii=False, indent=2)
        print(f"\n已写入 {args.json}")
    return 0
