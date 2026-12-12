"""导出：把自包含 HTML 报告转成 PDF，便于归档、发邮件、附在尽调底稿里。

实现方式是调用本机已安装的 Chromium 系浏览器（Edge / Chrome）的无头打印，
不引入任何第三方依赖，也不上传任何数据。找不到浏览器时明确告知，不静默失败。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

_WINDOWS_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def find_browser() -> str | None:
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        p = shutil.which(name)
        if p:
            return p
    for p in _WINDOWS_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def html_to_pdf(html_path: str, pdf_path: str, browser: str | None = None,
                timeout: int = 90) -> str:
    """把本地 HTML 打印为 PDF。返回 PDF 路径；失败时抛 RuntimeError。"""
    exe = browser or find_browser()
    if not exe:
        raise RuntimeError("未找到 Edge/Chrome，无法导出 PDF（HTML 报告本身可直接打印）")
    src = os.path.abspath(html_path)
    dst = os.path.abspath(pdf_path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        os.remove(dst)
    url = "file:///" + src.replace("\\", "/")
    cmd = [
        exe, "--headless=new", "--disable-gpu", "--no-first-run",
        "--no-pdf-header-footer", "--print-to-pdf-no-header",
        f"--print-to-pdf={dst}", url,
    ]
    try:
        subprocess.run(cmd, check=False, timeout=timeout,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"浏览器打印超时（{timeout}s）") from e
    if not os.path.exists(dst) or os.path.getsize(dst) < 1024:
        raise RuntimeError("PDF 未生成，可能被浏览器策略阻止")
    return dst


def try_export(html_path: str, pdf_path: str) -> str | None:
    """CLI 友好版本：失败只打警告，不影响主流程。"""
    try:
        out = html_to_pdf(html_path, pdf_path)
        print(f"  PDF 已导出：{out}")
        return out
    except RuntimeError as e:
        print(f"  [警告] PDF 导出失败：{e}", file=sys.stderr)
        return None
