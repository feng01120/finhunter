# -*- coding: utf-8 -*-
"""代码体检：规模、跨文件重复块、未用 import、无人引用的顶层函数。

为什么需要它：这个项目 40 多个文件、一万多行，靠肉眼看不出"同一段统计被抄了两份"。
而两份 AUC 实现分开演化，正是"两页数字对不上"的典型来源——2.27 的清清洗就是它抓出来的。

用法：
    python tools/code_health.py            # 人看
    python tools/code_health.py --json     # 给 CI / 别的脚本
    python -m unittest tests.test_finhunter -k CodeHealth   # 回归：死代码必须为 0
"""

from __future__ import annotations

import argparse
import ast
import collections
import io
import json
import os
import re

SKIP_DIRS = {"__pycache__", ".git", "data", "reports", "docs", ".mypy_cache"}
DUMP_SIZE = 8          # 重复块的行窗口
DUMP_MIN_CHARS = 120   # 窗口太短（比如全是括号）没有比较价值


def _read(path: str) -> str:
    """统一读文件：不写 with 就会漏句柄，Windows 上还会锁文件（ResourceWarning）。"""
    with io.open(path, encoding="utf-8") as f:
        return f.read()


def py_files(root: str = ".") -> list[str]:
    out = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in sorted(files):
            if f.endswith(".py"):
                out.append(os.path.join(dirpath, f))
    return out


def _norm(line: str) -> str:
    s = re.sub(r"#[^\n]*$", "", line.strip())
    return re.sub(r"\s+", " ", s)


def blocks(path: str, size: int = DUMP_SIZE) -> list[tuple[str, int]]:
    """取连续 size 行（跳过空行/注释）拼成的窗口，用来找抄来抄去的段落。"""
    lines = [_norm(x) for x in _read(path).splitlines()]
    keep = [i for i, x in enumerate(lines) if x]
    out = []
    for k in range(len(keep) - size + 1):
        idx = keep[k:k + size]
        if idx[-1] - idx[0] != size - 1:      # 窗口必须物理连续，被空行打断的不算
            continue
        chunk = "|".join(lines[i] for i in idx)
        if len(chunk) >= DUMP_MIN_CHARS:
            out.append((chunk, idx[0] + 1))
    return out


def find_duplicates(files: list[str], root: str = ".") -> list[dict]:
    owner: dict[str, list[tuple[str, int]]] = collections.defaultdict(list)
    for p in files:
        for chunk, ln in blocks(p):
            owner[chunk].append((os.path.relpath(p, root), ln))
    groups = [{"count": len(v), "where": v, "sample": k[:120]}
              for k, v in owner.items() if len(v) > 1]
    groups.sort(key=lambda g: -g["count"])
    return groups


def _future_names(tree: ast.AST) -> set[str]:
    """`from __future__ import annotations` 不是"没用到的 import"。"""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            out |= {a.name for a in node.names}
    return out


def _exported(tree: ast.AST) -> set[str]:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            try:
                return set(ast.literal_eval(node.value))
            except (ValueError, SyntaxError):
                return set()
    return set()


def _used_names(tree: ast.AST) -> set[str]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.Attribute):
            # `metrics.growth(...)`：真正"被引用"的是 growth，
            # 只看根名字（metrics）会把所有以模块前缀调用的函数误判成死代码。
            out.add(node.attr)
            cur = node
            while isinstance(cur, ast.Attribute):
                cur = cur.value
            if isinstance(cur, ast.Name):
                out.add(cur.id)
    return out


def unused_imports(path: str) -> list[tuple[int, str]]:
    src = _read(path)
    tree = ast.parse(src)
    used = _used_names(tree) | _future_names(tree) | _exported(tree)
    lines = src.splitlines()
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if "noqa" in lines[node.lineno - 1]:
                continue
            for a in node.names:
                if a.name == "*":
                    continue
                nm = (a.asname or a.name).split(".")[0]
                if nm not in used:
                    bad.append((node.lineno, nm))
    return bad


def dead_functions(files: list[str], root: str = ".") -> list[tuple[str, str]]:
    """定义了但全项目没人调用的顶层函数/类（入口、测试辅助、main 除外）。"""
    trees = {}
    used: set[str] = set()
    for p in files:
        tree = ast.parse(_read(p))
        trees[p] = tree
        used |= _used_names(tree)
    dead = []
    for p, tree in trees.items():
        rel = os.path.relpath(p, root)
        if rel.startswith(("tests", "tools")) or rel.endswith("__main__.py"):
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                continue
            if node.name.startswith("__") or node.name in ("main",):
                continue
            if node.name not in used:
                dead.append((rel, node.name))
    return dead


def scan(root: str = ".") -> dict:
    files = py_files(root)
    sizes = []
    total = 0
    for p in files:
        n = len(_read(p).splitlines())
        total += n
        sizes.append({"lines": n, "path": os.path.relpath(p, root)})
    sizes.sort(key=lambda r: -r["lines"])
    unused = []
    for p in files:
        for ln, nm in unused_imports(p):
            unused.append({"file": os.path.relpath(p, root), "line": ln, "name": nm})
    return {
        "files": len(files),
        "lines": total,
        "largest": sizes[:10],
        "duplicates": find_duplicates(files, root),
        "unused_imports": unused,
        "dead": [{"file": f, "name": n} for f, n in dead_functions(files, root)],
    }


def write_markdown(rep: dict, path: str) -> None:
    """把体检结果落成 markdown：给提交留痕，也给下次对比一个基线。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    L = [f"# 代码体检\n\n文件 {rep['files']} 个 · 总行 {rep['lines']} · "
         f"重复块 {len(rep['duplicates'])} 组 · 未用 import {len(rep['unused_imports'])} 处 · "
         f"死代码 {len(rep['dead'])} 个\n"]
    L.append("## 最大的文件\n\n| 行数 | 文件 |\n|---:|---|")
    L += [f"| {r['lines']} | `{r['path']}` |" for r in rep["largest"][:10]]
    if rep["duplicates"]:
        L.append("\n## 跨文件重复块\n")
        for g in rep["duplicates"][:10]:
            where = " · ".join(f"`{p}:{ln}`" for p, ln in g["where"])
            L.append(f"- x{g['count']} {where}")
    if rep["unused_imports"]:
        L.append("\n## 未用 import\n")
        L += [f"- `{u['file']}:{u['line']}` {u['name']}" for u in rep["unused_imports"]]
    if rep["dead"]:
        L.append("\n## 死代码\n")
        L += [f"- `{d['file']}` {d['name']}" for d in rep["dead"]]
    if not (rep["duplicates"] or rep["unused_imports"] or rep["dead"]):
        L.append("\n三项均为 0：没有抄来抄去的段落，没有多余 import，没有没人调用的函数。")
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="代码体检：重复块、未用 import、死代码")
    ap.add_argument("--root", default=".")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="有死代码或未用 import 时返回 1")
    ap.add_argument("--markdown", metavar="PATH", help="另写一份 markdown 体检报告")
    args = ap.parse_args(argv)

    rep = scan(args.root)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 1 if args.strict and (rep["dead"] or rep["unused_imports"]) else 0

    print(f"== 规模 ==\n文件 {rep['files']} 个 · 总行 {rep['lines']}")
    for r in rep["largest"][:10]:
        print(f"  {r['lines']:5}  {r['path']}")

    print(f"\n== 跨文件重复块（{DUMP_SIZE} 行连续）== {len(rep['duplicates'])} 组")
    for g in rep["duplicates"][:10]:
        where = " · ".join(f"{p}:{ln}" for p, ln in g["where"])
        print(f"  x{g['count']} {where}")

    print(f"\n== 未用 import == {len(rep['unused_imports'])} 处")
    for u in rep["unused_imports"]:
        print(f"  {u['file']}:{u['line']}  {u['name']}")

    print(f"\n== 死代码（无人引用的顶层函数/类）== {len(rep['dead'])} 个")
    for d in rep["dead"]:
        print(f"  {d['file']}  {d['name']}")

    if args.markdown:
        write_markdown(rep, args.markdown)

    clean = not rep["dead"] and not rep["unused_imports"]
    print("\n" + ("干净：无死代码、无多余 import。" if clean else "有小问题，见上。"))
    return 0 if (clean or not args.strict) else 1


if __name__ == "__main__":
    raise SystemExit(main())
