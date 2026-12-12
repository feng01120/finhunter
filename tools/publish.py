# -*- coding: utf-8 -*-
"""发布通道：谁通走谁，推完当场验 sha。

为什么要有这个：本机直连 GitHub 时好时坏——curl 200、git 却握手失败；
clash 的节点有时整条死掉（7897 探测返回 000）；UU 加速器是 TUN 全局接管，
一开就把 git 的流量整个接走。靠人肉试错太慢，这里把"通道"写成可探测、可降级、
可核对的一串步骤，跑一次就知道现在哪条通。

用法：
    python tools/publish.py --check         # 只探测，出通道矩阵（不推、不改远端）
    python tools/publish.py --bench         # 各通道下载测速（codeload，2MB 封顶）
    python tools/publish.py --verify-only   # 只核对本地 HEAD 与远端 sha
    python tools/publish.py                 # 按优先级推当前分支，并核对 sha
    python tools/publish.py --tag v2.29.2   # 顺带把 tag 推上去

设计取舍：
  * 只用标准库，不引入 requests/psutil；进程探测在 Windows 走 tasklist。
  * 每个通道都显式传 `-c http.proxy=`，避免环境变量里的代理偷偷生效——
    "我以为是直连，其实走了别的代理"是最难查的一类问题。
  * sslBackend 固定 openssl + ASCII 路径的 CA 副本：schannel 在这台机器上
    会握手失败，而用户名含中文时 openssl 读不到默认 CA 路径。
  * 推完必须 `ls-remote` 核对 sha 才算成功，不看命令退出码就宣布"推上去了"
    是历史踩过的坑（push 失败后命令串里的 echo 照样会打印成功）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

PROBE_URL = "https://github.com/robots.txt"
EGRESS_URL = "https://ipinfo.io/json"
GOOGLE_URL = "https://www.google.com/generate_204"   # 轻量端点：根页面太大，一次抖动就判死
CLASH_PORTS = (7897, 7890, 7891, 7899, 1080, 10809)


@dataclass(frozen=True)
class Channel:
    """一条可尝试的发布通道。kind 决定 git 命令怎么拼。"""

    name: str
    kind: str            # https | ssh
    proxy: str | None
    note: str


def discover_channels(ports=CLASH_PORTS, system_proxy: str | None = None) -> list[Channel]:
    """按"代价从低到高"排：直连 → 本机代理 → 环境变量代理 → SSH/443。"""
    chans = [Channel("direct", "https", None, "直连（UU 开启时由 TUN 接管）")]
    for port in ports:
        chans.append(Channel(f"local:{port}", "https", f"http://127.0.0.1:{port}", "本机代理"))
    if system_proxy:
        chans.append(Channel("system", "https", system_proxy, "环境变量 HTTPS_PROXY"))
    chans.append(Channel("ssh443", "ssh", None, "git@ssh.github.com:443"))
    return chans


def probe_https(proxy: str | None, url: str = PROBE_URL, timeout: float = 8.0,
                tries: int = 2) -> tuple[bool, float, str]:
    """真发一个 HTTPS 请求，量握手+首字节耗时。空 proxy 表示显式绕过环境代理。

    UU 的加速线路会周期性抖一下（10s 超时那种），一次判死会误伤整条通道，
    所以默认给两次机会，只有两次都失败才算死。
    """
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    started, err = time.perf_counter(), ""
    for _ in range(max(1, tries)):
        try:
            with opener.open(url, timeout=timeout) as resp:
                resp.read(64)
            return True, (time.perf_counter() - started) * 1000, ""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            err = str(exc)[:90]
    return False, (time.perf_counter() - started) * 1000, err


def probe_tcp(host: str, port: int, timeout: float = 4.0) -> tuple[bool, float, str]:
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, (time.perf_counter() - started) * 1000, ""
    except OSError as exc:
        return False, (time.perf_counter() - started) * 1000, str(exc)[:90]


def probe_channel(ch: Channel, timeout: float = 8.0) -> dict:
    if ch.kind == "ssh":
        ok, ms, err = probe_tcp("ssh.github.com", 443, timeout=min(timeout, 6.0))
    else:
        ok, ms, err = probe_https(ch.proxy, timeout=timeout)
    return {"name": ch.name, "kind": ch.kind, "ok": ok, "ms": round(ms), "detail": err}


def rank_channels(rows: list[dict]) -> list[dict]:
    """先能用的（按延迟升序），再把探测失败的排后面当最后一搏。

    探测失败不等于一定推不动：ssh 握手偶发超时，推送本身却可能成功；
    反过来探测通过也可能缺公钥。所以排序只决定"先试谁"，不决定"要不要试"。
    """
    return sorted(rows, key=lambda r: (not r["ok"], r["ms"]))


def _open(proxy: str | None, url: str, timeout: float):
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    return opener.open(url, timeout=timeout)


def egress_info(proxy: str | None = None, timeout: float = 10.0) -> dict:
    """问 ipinfo：这次连接从哪个 IP、哪个城市出去。代理不可用时给 error。"""
    try:
        with _open(proxy, EGRESS_URL, timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {"ok": True, "ip": data.get("ip", ""), "city": data.get("city", ""),
                "region": data.get("region", ""), "country": data.get("country", ""),
                "org": data.get("org", ""), "error": ""}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"ok": False, "ip": "", "city": "", "region": "", "country": "",
                "org": "", "error": str(exc)[:80]}


def google_ok(proxy: str | None = None, timeout: float = 10.0) -> tuple[bool, str]:
    """Google 的 generate_204：能拿到 204 说明这条出口真的能到 Google。"""
    try:
        with _open(proxy, GOOGLE_URL, timeout) as resp:
            return (resp.status == 204), f"HTTP {resp.status}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)[:80]


def port_kind(port: int, host: str = "127.0.0.1", timeout: float = 2.0) -> str:
    """判断本地端口是 HTTP 代理、SOCKS5 代理，还是普通的自家端口。

    HTTP 代理认 CONNECT 的应答；SOCKS5 认握手第一条字节（05 00）。
    UU 的控制端口（16301 之类）两种都不答，就如实标成 "other"。
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as sk:
            sk.settimeout(timeout)
            sk.sendall(b"CONNECT github.com:443 HTTP/1.0\r\n\r\n")
            head = sk.recv(64)
            if head.startswith(b"HTTP/"):
                return "http"
    except OSError:
        return "closed"
    try:
        with socket.create_connection((host, port), timeout=timeout) as sk:
            sk.settimeout(timeout)
            sk.sendall(b"\x05\x01\x00")
            if sk.recv(2)[:1] == b"\x05":
                return "socks5"
    except OSError:
        return "other"
    return "other"


def parse_tasklist(text: str) -> list[str]:
    """从 tasklist 的 CSV 输出里挑出 UU 相关进程名（小写）。

    单独拆出来是为了能在 Linux 上测：CI 走不到 Windows 的 tasklist 分支，
    但"哪几个名字算 UU"这条规则本身跟平台无关。
    """
    names = [line.split('","')[0].strip('"').lower() for line in text.splitlines() if line.strip()]
    hits = [n for n in names if re.match(r"^(uu|uu[a-z]*booster|neteaseuu)", n) or "gamebooster" in n]
    return sorted(set(hits))


def uu_processes() -> list[str]:
    """UU 加速器在不在跑。只认明确的进程名，不做模糊匹配，免得把 uubluetooth 算进来。"""
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                                 text=True, errors="ignore", timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        return parse_tasklist(out)
    names = []
    proc = "/proc"
    if os.path.isdir(proc):
        for pid in os.listdir(proc):
            if not pid.isdigit():
                continue
            try:
                with open(os.path.join(proc, pid, "comm"), encoding="utf-8", errors="ignore") as fh:
                    names.append(fh.read().strip().lower())
            except OSError:
                continue
    hits = [n for n in names if re.match(r"^(uu|uu[a-z]*booster|neteaseuu)", n) or "gamebooster" in n]
    return sorted(set(hits))


def ascii_dir() -> str | None:
    """找一个纯 ASCII 且可写的目录：openssl 后端读不了含中文的 CA 路径。"""
    for cand in (tempfile.gettempdir(), os.environ.get("PROGRAMDATA"), r"C:\Windows\Temp", "/tmp"):
        if cand and cand.isascii() and os.path.isdir(cand) and os.access(cand, os.W_OK):
            return cand
    return None


def find_ca_bundle(git_exe: str | None = None) -> str | None:
    git_exe = git_exe or shutil.which("git")
    if not git_exe:
        return None
    roots, cur = [], os.path.abspath(git_exe)
    for _ in range(3):
        cur = os.path.dirname(cur)
        if not cur or cur in roots:
            break
        roots.append(cur)
    rel = ("etc/ssl/certs/ca-bundle.crt", "ucrt64/etc/ssl/certs/ca-bundle.crt",
           "mingw64/etc/ssl/certs/ca-bundle.crt", "ssl/certs/ca-bundle.crt")
    for root in roots:
        for sub in rel:
            path = os.path.join(root, sub)
            if os.path.exists(path):
                return path
    return None


def ca_for_git() -> str | None:
    """返回 git 能读的 CA 路径：本来就是 ASCII 就直接用，否则复制一份到 ASCII 目录。"""
    src = find_ca_bundle()
    if not src:
        return None
    if src.isascii():
        return src
    dest_dir = ascii_dir()
    if not dest_dir:
        return None
    dest = os.path.join(dest_dir, "finhunter_ca-bundle.crt")
    try:
        if not os.path.exists(dest) or os.path.getsize(dest) != os.path.getsize(src):
            shutil.copyfile(src, dest)
        return dest
    except OSError:
        return None


def ssh_identity() -> tuple[str, str]:
    """返回 (私钥路径, known_hosts 路径)，都保证是纯 ASCII 路径。

    git 调的是自带的 MSYS ssh，它的 HOME 遇到中文用户名会拼成 /c/Users/???，
    导致既读不到 ~/.ssh 下的私钥、也写不了 known_hosts——表现就是
    "Permission denied (publickey)" 且提示 Could not create directory。
    所以这里把私钥复制到 ASCII 目录，再显式 -i 指过去。
    """
    src = os.environ.get("FINHUNTER_SSH_KEY") or os.path.join(os.path.expanduser("~"), ".ssh", "id_ed25519")
    if not os.path.exists(src):
        alt = os.path.join(os.path.dirname(src), "id_rsa")
        src = alt if os.path.exists(alt) else src
    base = ascii_dir() or tempfile.gettempdir()
    home = os.path.join(base, "finhunter_ssh")
    os.makedirs(home, exist_ok=True)
    key, known = os.path.join(home, "id_ed25519"), os.path.join(home, "known_hosts")
    if os.path.exists(src) and (not os.path.exists(key) or os.path.getsize(key) != os.path.getsize(src)):
        shutil.copyfile(src, key)
        if os.name == "nt":                     # 私钥权限收紧，OpenSSH 对宽权限会直接拒用
            subprocess.run(["icacls", key, "/inheritance:r", "/grant:r", f"{os.environ.get('USERNAME')}:(R)"],
                           capture_output=True, text=True)
    return (key, known) if os.path.exists(key) else ("", "")


def ssh_command() -> str:
    key, known = ssh_identity()
    opts = ["ssh", "-p", "443", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15"]
    if key:
        opts += ["-i", key.replace(chr(92), "/"), "-o", f"UserKnownHostsFile={known.replace(chr(92), '/')}"]
    return " ".join(opts)


def repo_slug(remote_url: str) -> str:
    """https://github.com/a/b.git → a/b；git@github.com:a/b.git 同样吃。"""
    tail = remote_url.rstrip("/").split("github.com")[-1].lstrip(":/")
    return tail[:-4] if tail.endswith(".git") else tail


def git_cmd(ch: Channel, remote_url: str, refspec: str, ca: str | None) -> list[str]:
    if ch.kind == "ssh":
        url = f"ssh://git@ssh.github.com:443/{repo_slug(remote_url)}.git"
        return ["git", "-c", f"core.sshCommand={ssh_command()}", "push", url, refspec]
    cmd = ["git", "-c", f"http.proxy={ch.proxy or ''}"]
    if ca:
        cmd += ["-c", "http.sslBackend=openssl", "-c", f"http.sslCAInfo={ca.replace(chr(92), '/')}"]
    cmd += ["-c", "http.version=HTTP/1.1", "push", remote_url, refspec]
    return cmd


def ls_remote_cmd(ch: Channel, remote_url: str, ref: str, ca: str | None) -> list[str]:
    if ch.kind == "ssh":
        url = f"ssh://git@ssh.github.com:443/{repo_slug(remote_url)}.git"
        return ["git", "-c", f"core.sshCommand={ssh_command()}", "ls-remote", url, ref]
    cmd = ["git", "-c", f"http.proxy={ch.proxy or ''}"]
    if ca:
        cmd += ["-c", "http.sslBackend=openssl", "-c", f"http.sslCAInfo={ca.replace(chr(92), '/')}"]
    cmd += ["-c", "http.version=HTTP/1.1", "ls-remote", remote_url, ref]
    return cmd


FAIL_HINTS = (
    ("repository not found", "SSH 通道缺公钥（或私钥没配）：：把本机公钥加到 GitHub 账号，或继续用 https 通道"),
    ("permission denied", "SSH 通道缺公钥：把本机公钥加到 GitHub 账号，或继续用 https 通道"),
    ("unexpected_eof", "TLS 被中断：线路在抖，直接换下一条通道，别原地重试"),
    ("could not connect", "线路不通：开 UU 加速器或换代理节点"),
    ("sslcainfo", "CA 路径没读到：去掉 -- 直接跑，脚本会自己复制一份到 ASCII 目录"),
)


def explain(output: str) -> str:
    """把 git 的英文报错翻成"下一步做什么"，别让人对着 TLS 报错发呆。"""
    low = output.lower()
    for needle, hint in FAIL_HINTS:
        if needle.lower() in low:
            return hint
    return ""


def run(cmd: list[str], timeout: float = 180.0) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=timeout)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def local_sha(rev: str = "HEAD") -> str:
    code, out = run(["git", "rev-parse", rev])
    return out.split()[0] if code == 0 and out else ""


def remote_sha(ch: Channel, remote_url: str, ref: str, ca: str | None, timeout: float = 60.0) -> str:
    code, out = run(ls_remote_cmd(ch, remote_url, ref, ca), timeout=timeout)
    if code != 0 or not out:
        return ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0]
    return ""


def bench(ch: Channel, url: str, cap: int = 2 * 1024 * 1024, timeout: float = 60.0) -> dict:
    """下一段固定大小的字节，算 MB/s。下不动就算失败，不重试——测速要的是真实观感。"""
    proxies = {"http": ch.proxy, "https": ch.proxy} if ch.proxy else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    started, got = time.perf_counter(), 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "finhunter-publish"})
        with opener.open(req, timeout=timeout) as resp:
            while got < cap:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                got += len(chunk)
        secs = max(time.perf_counter() - started, 1e-6)
        return {"name": ch.name, "ok": True, "bytes": got,
                "seconds": round(secs, 2), "mb_s": round(got / secs / 1024 / 1024, 2), "detail": ""}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"name": ch.name, "ok": False, "bytes": got, "seconds": 0.0, "mb_s": 0.0,
                "detail": str(exc)[:90]}


def publish(chans: list[dict], remote_url: str, refspec: str, ref: str, ca: str | None,
            timeout: float = 180.0, tries: int = 2, log=print) -> tuple[bool, str]:
    """按探测顺序逐个试推，推完必须核对 sha 一致才算这条通道成功。"""
    want = local_sha(ref)
    for row in chans:
        ch = Channel(row["name"], row["kind"],
                     row.get("proxy"), "")
        code, out = 1, ""
        for attempt in range(max(1, tries)):        # UU 会抖，同一条通道给两次机会
            code, out = run(git_cmd(ch, remote_url, refspec, ca), timeout=timeout)
            if code == 0:
                break
            if attempt + 1 < tries:
                log(f"  [{ch.name}] 第 {attempt + 1} 次失败，稍等重试")
                time.sleep(3)
        if code != 0:
            tail = out.splitlines()[-1][:110] if out else "无输出"
            log(f"  [{ch.name}] push 失败：{tail}")
            hint = explain(out)
            if hint:
                log(f"  [{ch.name}] → {hint}")
            continue
        got = remote_sha(ch, remote_url, ref, ca)
        if want and got == want:
            log(f"  [{ch.name}] 已推送并核对：{want[:12]}")
            return True, ch.name
        log(f"  [{ch.name}] 推送返回 0，但远端 sha={got[:12] or '空'} ≠ 本地 {want[:12]}，继续换通道")
    return False, ""


def _fmt_matrix(rows: list[dict]) -> str:
    lines = ["通道            类型  结果   耗时    说明"]
    for row in rows:
        state = "OK  " if row["ok"] else "死  "
        lines.append(f"{row['name']:<15} {row['kind']:<5} {state} {row['ms']:>5}ms  {row['detail'] or '-'}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="GitHub 发布通道探测/推送/核对（谁通走谁）")
    ap.add_argument("--check", action="store_true", help="只探测通道，不推送")
    ap.add_argument("--bench", action="store_true", help="各通道下载测速")
    ap.add_argument("--verify-only", action="store_true", help="只核对本地与远端 sha")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--tag", default=None, help="顺带推这个 tag（例如 v2.29.2）")
    ap.add_argument("--remote", default=None, help="远端 URL，默认取 origin")
    ap.add_argument("--timeout", type=float, default=8.0, help="单次探测超时秒（每通道两次机会）")
    ap.add_argument("--ports", default=",".join(str(p) for p in CLASH_PORTS), help="要探测的本机代理端口")
    ap.add_argument("--egress", action="store_true", help="查出口 IP/地区、Google 可达性、本机代理端口")
    ap.add_argument("--force", action="store_true", help="强制覆盖远端 ref（tag 挪位时用，慎用）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    remote_url = args.remote or run(["git", "remote", "get-url", "origin"])[1] or ""
    if not remote_url:
        print("[错误] 没有 origin，也没有 --remote", file=sys.stderr)
        return 2
    ports = [int(p) for p in args.ports.split(",") if p.strip().isdigit()]
    proxy_env = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    chans = discover_channels(ports, proxy_env)
    ca = ca_for_git()
    uu = uu_processes()

    if uu:
        print(f"检测到 UU 加速器在跑：{', '.join(uu)}")
        print("  注意：游戏加速器按进程注入，未必接管浏览器/curl 的流量；出口到底在哪，用 --egress 实测")
    print(f"远端：{remote_url}  CA：{ca or '未找到（回落 schannel）'}\n")

    if args.egress:
        base = egress_info()
        if base["ok"]:
            print(f"直连出口：{base['ip']}  {base['city']} / {base['region']} / {base['country']}  {base['org']}")
        else:
            print(f"直连出口：取不到（{base['error']}）")
        ok_direct, why = google_ok()
        print(f"Google（直连）：{'可达' if ok_direct else '不可达'}  {why}")
        print("\n本机端口：")
        for port in ports:
            kind = port_kind(port)
            if kind == "closed":
                print(f"  {port:<6} 没开")
                continue
            tag = {"http": "HTTP 代理", "socks5": "SOCKS5 代理", "other": "非代理（自家端口）"}[kind]
            line = f"  {port:<6} {tag}"
            if kind in ("http", "socks5"):
                proxy = f"{'http' if kind == 'http' else 'socks5h'}://127.0.0.1:{port}"
                info = egress_info(proxy)
                g_ok, _ = google_ok(proxy)
                where = f"{info['city']}/{info['country']}" if info["ok"] else "未知"
                line += f"  出口 {info['ip'] or '-'} {where}  Google {'可达' if g_ok else '不可达'}"
            print(line)
        if not ok_direct:
            print("\n结论：直连出不去 Google。要让浏览器/curl 走香港，得有一条真正的系统代理"
                  "（clash 的香港节点，或 Tailscale 的海外 exit node）；"
                  "游戏加速器按进程注入，管不到这些流量。")
        return 0

    rows = []
    for ch in chans:
        row = probe_channel(ch, args.timeout)
        row["proxy"] = ch.proxy
        rows.append(row)
    print(_fmt_matrix(rows))
    live = rank_channels(rows)
    if uu and not any(r["name"] == "direct" and r["ok"] for r in rows):
        print("提示：UU 在跑但直连不通 → 在 UU 客户端确认加速分组里勾了 GitHub / 开源社区，或直接换节点")

    if args.check:
        alive = [r for r in rows if r["ok"]]
        print(f"\n可用 {len(alive)}/{len(rows)} 条（不通的通道仍会在推送时兜底试一次）")
        if args.json:
            print(json.dumps({"channels": rows, "uu": uu, "ca": ca}, ensure_ascii=False, indent=1))
        return 0 if alive else 2

    if args.bench:
        url = f"https://codeload.github.com/{repo_slug(remote_url)}/tar.gz/refs/heads/{args.branch}"
        results = []
        for row in live:
            if row["kind"] == "ssh":
                print(f"  {row['name']:<15} 跳过（SSH 通道不跑 HTTP 测速）")
                continue
            ch = Channel(row["name"], row["kind"], row.get("proxy"), "")
            res = bench(ch, url)
            results.append(res)
            print(f"  {res['name']:<15} {res['mb_s']:>6} MB/s  {res['bytes'] / 1024:.0f}KB  {res['detail']}")
        best = max([r for r in results if r["ok"]], key=lambda r: r["mb_s"], default=None)
        if best:
            print(f"\n最快：{best['name']}（{best['mb_s']} MB/s）")
        else:
            print("\n[错误] 没有通道能测出速度：线路正在抖，稍后重跑或换 UU 节点", file=sys.stderr)
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=1))
        return 0 if best else 2

    if not live:
        print("\n[错误] 四条通道全不通：先开 UU「开源社区加速」或换 clash 节点，再重跑", file=sys.stderr)
        return 2

    branch_ref = f"refs/heads/{args.branch}"
    if args.verify_only:
        want = local_sha(branch_ref)
        print()
        for row in live:
            ch = Channel(row["name"], row["kind"], row.get("proxy"), "")
            got = remote_sha(ch, remote_url, branch_ref, ca)
            if want and got == want:
                print(f"本地 {want[:12]} / 远端 {got[:12]} → 一致（{ch.name}）")
                return 0
            print(f"  [{ch.name}] 远端 {got[:12] or '取不到'} ≠ 本地 {want[:12] or '空'}")
        print("[错误] 没有通道能核对上 sha", file=sys.stderr)
        return 1

    plus = "+" if args.force else ""
    ok, used = publish(live, remote_url, f"{plus}{branch_ref}:{branch_ref}", branch_ref, ca)
    if not ok:
        print("\n[错误] 所有通道都试过，sha 未核对通过（不要对外说已发布）", file=sys.stderr)
        return 1
    if args.tag:
        tag_ref = f"refs/tags/{args.tag}"
        tag_ok, tag_used = publish(live, remote_url, f"{plus}{tag_ref}:{tag_ref}", tag_ref, ca)
        if not tag_ok:
            print(f"[错误] 分支已推，tag {args.tag} 未核对通过", file=sys.stderr)
            return 1
        print(f"tag {args.tag} 已推送并核对（{tag_used}）")
    print(f"\n完成：{args.branch} 走 {used} 通道推送并核对通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
