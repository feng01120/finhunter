"""自检：这套东西现在能不能用、对外数字是不是同一套口径。

为什么需要
----------
项目到 2.21 已经有三类"会悄悄坏掉"的东西：

1. **版本漂移**：`config.VERSION`、`pyproject.toml`、报告页脚三处各写一遍，改一处忘两处。
2. **口径分叉**：`external_check.py` 和 `joint` 曾经默认值不同，同一批样本给出 19 与 18。
3. **产物缺失**：报告是脚本生成的，删了缓存、跳过某一步，目录里就会少一页，
   而 `index.html` 仍然链着它。

`finhunter doctor` 把这些检查各自写死成一条，跑一遍给出通过/失败，任一条失败返回退出码 1。
它不修任何东西——修要人决定；它只保证"你看到的数字是同一次运行、同一套口径"。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

from . import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(ROOT, "reports")

# 必须存在的产物：缺一个就说明某一步没跑或报告目录被清理过
REQUIRED = [
    "joint.html", "joint.md", "joint.json",
    "misses.html", "misses.json",
    "signals_audit.html", "signal_weights.html",
    "watch.html", "watch_summary.json",
    "index.html", "external.md", "joint_bench.md",
]


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def check_version() -> dict[str, Any]:
    pyproject = os.path.join(ROOT, "pyproject.toml")
    want = config.VERSION
    try:
        with open(pyproject, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        return _check("版本一致", False, f"读不到 pyproject.toml：{e}")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    got = m.group(1) if m else "?"
    return _check("版本一致", got == want, f"config={want} · pyproject={got}")


def check_artifacts() -> dict[str, Any]:
    missing = [f for f in REQUIRED if not os.path.exists(os.path.join(REPORTS, f))]
    if missing:
        return _check("产物齐全", False, "缺：" + "、".join(missing))
    return _check("产物齐全", True, f"{len(REQUIRED)} 个必需文件都在")


def check_report_version() -> dict[str, Any]:
    """报告页脚写的是哪一版：与 config.VERSION 不符说明报告是旧版本生成的。"""
    path = os.path.join(REPORTS, "joint.html")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        return _check("报告版本", False, f"读不到 joint.html：{e}")
    m = re.search(r"FinHunter\s+(\d+\.\d+\.\d+)", text) or re.search(r"v(\d+\.\d+\.\d+)", text)
    got = m.group(1) if m else "?"
    return _check("报告版本", got == config.VERSION, f"页面={got} · 代码={config.VERSION}")


def check_caliber() -> dict[str, Any]:
    """同一批外样本，`joint.json` 与 `reports/external.md` 的"≥32 命中数"必须相等。"""
    jpath = os.path.join(REPORTS, "joint.json")
    mpath = os.path.join(REPORTS, "external.md")
    try:
        with open(jpath, encoding="utf-8") as fh:
            joint = json.load(fh)
        rows = joint["external"]["rows"]
        n_joint = sum(1 for r in rows if r["fin"] >= 32)
    except (OSError, KeyError, ValueError) as e:
        return _check("口径一致", False, f"joint.json 读不出外样本：{e}")
    try:
        with open(mpath, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        return _check("口径一致", False, f"读不到 external.md：{e}")
    m = re.search(r"≥32 分[^0-9]{0,12}(\d+)\s*个", text)
    if not m:
        return _check("口径一致", False, "external.md 里找不到 ≥32 命中数")
    n_ext = int(m.group(1))
    ok = n_ext == n_joint
    detail = f"joint={n_joint}/{len(rows)} · external.md={n_ext}"
    if ok:
        bench_line = re.search(r"同业层(开启|关闭)", text)
        detail += f" · external.md 口径：{bench_line.group(0) if bench_line else '未标注'}"
    else:
        detail += "（多半是 external_check 用了不同的 bench 开关）"
    return _check("口径一致", ok, detail)


def check_cache() -> dict[str, Any]:
    cache = os.path.join(ROOT, "data", "cache")
    try:
        names = os.listdir(cache)
    except OSError:
        # 干净克隆里 data/cache 根本不存在（被 .gitignore 排除在仓库外），
        # 这不是故障，只是"还没抓"。首次 scan / signals fetch 会自动建目录。
        return _check("缓存可用", True, "尚未抓取（首次 scan / signals fetch 会联网生成）")
    ann = [n for n in names if n.startswith("ann_") and n.endswith(".json")]
    fin = [n for n in names if n.startswith("fin_") or n.endswith("_balance.json")]
    if ann and fin:
        return _check("缓存可用", True, f"公告 {len(ann)} 份 · 财报 {len(fin)} 份")
    # data/cache 不在仓库里（.gitignore，约 30MB）：干净克隆没有数据是常态，
    # 只跑了 scan 也只有财报、没有公告。这里只是提示，不算故障——
    # 判失败会把"新人第一次 clone"和"缓存真的坏了"混成一件事。
    if not ann and not fin:
        return _check("缓存可用", True, "尚未抓取（首次 scan / signals fetch 会联网生成）")
    return _check("缓存可用", True,
                  f"公告 {len(ann)} 份 · 财报 {len(fin)} 份（不完整；跑 signals fetch 可补齐公告）")


def check_git() -> dict[str, Any]:
    try:
        out = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return _check("工作区干净", True, "无 git 或不可用，跳过")
    if out.returncode != 0:
        return _check("工作区干净", True, "不是 git 仓库，跳过")
    # reports/ 下的改动不算脏：它们本来就是上一轮刚生成的产物（尤其是刚跑完 report）。
    # 真正要拦的是源码/文档/配置的未提交改动——那意味着"页面和代码可能不是同一个版本"。
    generated: list[str] = []
    dirty: list[str] = []
    for ln in out.stdout.splitlines():
        if not ln.strip() or "__pycache__" in ln:
            continue
        path = ln[3:].strip().strip('"')
        norm = path.replace("\\", "/")
        if norm.startswith("reports/"):
            generated.append(norm)
        else:
            dirty.append(norm)
    if dirty:
        return _check("工作区干净", False,
                      f"{len(dirty)} 个未提交改动：" + "、".join(dirty[:3]))
    note = "源码无未提交改动"
    if generated:
        note += f"（reports/ 下 {len(generated)} 个是本轮产物）"
    return _check("工作区干净", True, note)


def _health_module():
    """tools/ 不是包，只能按路径加载。加载失败就让这一项失败，而不是让 doctor 崩。"""
    import importlib.util

    path = os.path.join(ROOT, "tools", "code_health.py")
    spec = importlib.util.spec_from_file_location("_fh_code_health", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check_code() -> dict:
    """代码干净：死代码与多余 import 必须为 0，重复块只报告不拦。

    为什么放进自检：前六项查的是"产物对不对"，这一项查"产物是怎么长出来的"。
    两者都过，才算这一轮真的可以交。重复块不设阈值——它可能是合理的并列结构，
    交给 `tools/code_health.py` 的详细清单去人看。
    """
    try:
        rep = _health_module().scan(str(ROOT))
    except Exception as e:  # noqa: BLE001 - 体检工具本身坏了也要说清楚
        return _check("代码干净", False, f"体检工具不可用：{type(e).__name__}: {e}")
    dead, unused = len(rep["dead"]), len(rep["unused_imports"])
    detail = f"死代码 {dead} · 多余 import {unused} · 重复块 {len(rep['duplicates'])}"
    if dead:
        detail += "（" + "、".join(d["name"] for d in rep["dead"][:3]) + "）"
    return _check("代码干净", dead == 0 and unused == 0, detail)


CHECKS = [check_version, check_artifacts, check_report_version, check_caliber, check_cache,
          check_code, check_git]


def run(verbose: bool = True) -> dict[str, Any]:
    results = [fn() for fn in CHECKS]
    failures = [r for r in results if not r["ok"]]
    if verbose:
        for r in results:
            mark = "通过" if r["ok"] else "失败"
            print(f"  [{mark}] {r['name']}：{r['detail']}")
        print(f"\n{len(results) - len(failures)}/{len(results)} 项通过"
              + ("" if not failures else f"，{len(failures)} 项需要处理"))
    return {"version": config.VERSION, "checks": results, "failures": len(failures)}


def render_markdown(result: dict[str, Any]) -> str:
    lines = ["# 自检", "", f"FinHunter {result['version']}", "",
             "| 项 | 结果 | 详情 |", "|---|---|---|"]
    for r in result["checks"]:
        lines.append(f"| {r['name']} | {'通过' if r['ok'] else '失败'} | {r['detail']} |")
    lines.append("")
    lines.append(f"{len(result['checks']) - result['failures']}/{len(result['checks'])} 项通过。")
    return "\n".join(lines) + "\n"


def write(result: dict[str, Any], out_dir: str = "reports") -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "doctor.md")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_markdown(result))
    return path
