# 发布通道：谁通走谁，推完当场验 sha

这个仓库的代码在国内网络下发布，最耗时间的不是写代码，而是**推不上去**。
这台机器上的症状很典型：`curl` 打 github.com 是 200，`git push` 的 TLS 握手却失败；
clash 的 7897 端口探测返回 `000`；开了 UU 加速器之后直连能过，但 HTTPS 会周期性抖一下
（某次探测 10s 超时，下一次 377ms 就通了）。

所以发布流程不写成"一条命令 + 祈祷"，写成四条通道 + 强制核对。

## 用法

```bash
python tools/publish.py --check         # 只探测：哪条通、多少毫秒
python tools/publish.py --bench         # 各通道下载测速（2MB 封顶，SSH 通道跳过）
python tools/publish.py --verify-only   # 只核对本地 HEAD 与远端 sha
python tools/publish.py                 # 按实测延迟排序逐条试推，sha 对不上就换下一条
python tools/publish.py --tag v2.30.0   # 顺带推 tag
```

退出码只有三种含义：

| 码 | 含义 | 该做什么 |
|---|---|---|
| 0 | 已推送且 sha 核对一致 | 可以对外说已发布 |
| 1 | 推了，但远端 sha 对不上 | 不要对外说已发布，先查 |
| 2 | 没有任何可用通道 | 开 UU / 换 clash 节点 / 再跑一次 |

## 四条通道

| 通道 | 实际路径 | 什么时候有用 |
|---|---|---|
| `direct` | 不走代理；UU 开启时由它的 TUN 接走 | UU 在跑时的默认路径 |
| `local:7897` | clash-verge 的混合端口 | 节点活着时最快 |
| `local:7890` / `local:1080` | 常见备用端口 | 换了代理软件时 |
| `system` | 环境变量 `HTTPS_PROXY` | CI 或公司网络 |
| `ssh443` | `ssh -p 443 git@ssh.github.com` | HTTPS 抖动时的兜底，实测最稳 |

## 实测（2026-12-12，本机，UU 在跑，clash 节点已死）

```
通道            类型  结果   耗时    说明
direct          https OK     377ms
local:7897      https 死    5002ms  SSL: UNEXPECTED_EOF_WHILE_READING
local:7890      https 死    2014ms  WinError 10061 积极拒绝
local:1080      https 死    2023ms  WinError 10061 积极拒绝
ssh443          ssh   OK     117ms
```

同一时段 `direct` 再探一次变成 7629ms、再探一次 10s 超时——**UU 的 HTTPS 线路是"能连但不稳"**，
而 `ssh443` 三次都在 110–130ms。这就是脚本按延迟排序、并且必须 sha 核对的原因：
延迟只说明"现在能握手"，不说明"这次推送真的成功了"。

同一轮实测里 `ssh443` 的 TCP 探测是通的（117–130ms），但真正 push 时返回
`ERROR: Repository not found.`——因为本机没把公钥加到 GitHub 账号。
**探测通 ≠ 能推**，这也是脚本必须逐条试推、并且把报错翻译成"缺公钥"的原因。

带宽侧（2MB 封顶，含 TLS 建连）：`direct` 0.72 MB/s；用 curl 抓完整 3.89MB 源码包是
1.58 MB/s、2.46s。也就是说 **UU 对 GitHub 的价值主要在"能连"和"拉大文件"**，
不在"推送快几十毫秒"。

## 怎么把 UU 用到位

1. **只给 GitHub 走 UU，别让抓数据的流量也走。** 本项目要抓东财的 37 家公告 + 49 份财报，
   那是国内接口，绕到加速节点反而更慢，也更容易被风控盯上。UU 里把加速范围限定在
   GitHub / codeload / raw 这类域名，抓数据时关掉或不让它接管。
2. **大文件给 UU，小 push 给兜底。** 一次 push 通常只有几十 KB，成败取决于握手，
   这时候 `ssh443` 的 120ms 比 UU 的 377ms 更划算；而 `git clone`、Release 资产、
   Actions 日志这种几 MB 起步的流量，才值得占用 UU 的带宽。
3. **别和 clash 的 TUN 叠着开。** 两个虚拟网卡抢路由，常见结果是两边都变慢，
  甚至出现"探测全 000、但 curl 又 200"的鬼状态。二选一。
4. **用数字重估，不靠感觉。** 换节点、换时段之后重跑 `--bench`，
   谁快用谁；`--check` 的毫秒数是当前时刻的事实，不是永久结论。
5. **抖的时候别死磕。** 遇到 `UNEXPECTED_EOF_WHILE_READING` 这类 TLS 报错，
   换通道比反复重试同一条更快——脚本默认就是这么做的（每条只试一次，失败立刻换）。

## 把 ssh443 真正接通（一次性配置）

`ssh443` 是这批通道里最稳的（实测 110–130ms，而 HTTPS 会在 377ms 和 10s 超时之间来回跳）。
接通只需要一次配置，之后 `publish.py` 会自动优先用它。

```bash
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N "" -C "your-name@host"     # 无口令，便于自动化
```

把**公钥**加到 GitHub。两种方式：

- 账号级（所有仓库可用）：`gh auth refresh -h github.com -s admin:public_key` 授权一次，
  然后 `gh ssh-key add ~/.ssh/id_ed25519.pub --title "my-laptop"`。
  注意 `gh` 默认 token 没有 `admin:public_key` 权限，不刷新会报 `HTTP 404`。
- 仓库级（只给一个仓库写权限，更小权限）：用已有 `repo` 权限直接建 deploy key：

```bash
gh api -X POST repos/<owner>/<repo>/keys   -f title="deploy-laptop" -f key="$(cat ~/.ssh/id_ed25519.pub)" -F read_only=false
```

验证：

```bash
ssh -o BatchMode=yes -T -p 443 git@ssh.github.com
# Hi <owner>/<repo>! You've successfully authenticated, but GitHub does not provide shell access.
```

### 三个必踩的坑

1. **中文用户名**：git 调用的是自带 MSYS ssh，`HOME` 遇到中文会拼成 `/c/Users/???`，
   于是既读不到私钥也写不了 known_hosts，报 `Permission denied (publickey)` 外加
   `Could not create directory`。解法是把私钥复制到纯 ASCII 目录并显式 `-i` 指过去
   （`publish.py` 已自动做，落在 `%PROGRAMDATA%\finhunter_ssh\`）。
2. **口令**：`-N ""` 才是空口令；写成 `-N '""'` 会得到两个字面引号当口令，
   于是每次 ssh 都在等输入——表现就是"卡住不动"。
3. **BatchMode**：脚本里必须加 `-o BatchMode=yes`，让缺密钥、缺口令这类问题立刻失败并换通道，
   而不是挂在那里等交互输入。

## 出口与"香港节点"：先测，再判断

`python tools/publish.py --egress` 会同时回答三件事：现在从哪个 IP 出去、Google 通不通、
本机哪些端口真的是代理。实测（UU 加速器在跑、clash 节点已死）：

```
直连出口：180.129.189.33  Kunming / Yunnan / CN  AS4837 CHINA UNICOM China169 Backbone
Google（直连）：不可达  WinError 10054
本机端口：
  7897   HTTP 代理  出口 - 未知  Google 不可达     ← clash 活着但节点死
  16301  非代理（自家端口）                          ← UU 控制端口
```

三条结论，都是有实测支撑的：

1. **UU 在跑 ≠ 流量走香港。** 出口 IP 仍是昆明联通。它按进程注入加速指定游戏，
   不是系统代理；浏览器、`curl`、`git` 的流量它管不到。所以"开 UU 就能上 Google"不成立。
2. **UU 的本地端口不是代理。** 16301 / 2013 / 1111 对 `CONNECT` 不应答、对 SOCKS5 握手
   也不应答；`127.2.163.x:60080` 是它给加速会话开的虚拟地址，同样不接受代理请求。
3. **要上 Google 只能用真代理。** 判据就是 `--egress` 里的国家字段：`HK` / `JP` / `US`
   才算出去了，`CN` 就是没出去——别凭客户端显示判断。

想在开着 UU 的同时上 Google，可行组合是：

- **clash（或同类）的香港节点**：必须先把死节点换掉，`--egress` 会告诉你 7897 到底通不通。
- **Tailscale 海外 exit node**：本机已在跑 Tailscale，`tailscale exit-node list` 里若有
  海外节点，直接 `tailscale up --exit-node=<节点>` 就能整机出国；用完 `--exit-node=` 撤销。
- **两者别和 UU 抢路由**：UU 不接管系统路由，冲突不大；但 clash 开 TUN 模式时，
  和 Tailscale 的 TUN 会互相打架，二选一。

游戏加速器的正确用法：只加速它支持的游戏，抓 A 股数据、推代码、下载大文件都走真代理或直连。

## 两个必须记住的坑

**反斜杠。** `git -c http.sslCAInfo=C:\ProgramData\ca.crt` 会读不到文件，
`git config` 把 `\` 当转义符；脚本统一转成正斜杠。

**中文路径。** git 的 openssl 后端拼默认 CA 路径时会因为用户名含非 ASCII 字符而失败：
`error adding trust anchors from file: C:/Users/??/AppData/.../ca-bundle.crt`。
脚本会自动找到 git 自带的 `ca-bundle.crt`，路径不是纯 ASCII 就复制一份到
`%PROGRAMDATA%` 再用，所以 `--check` 输出里会看到 `CA: C:\ProgramData\finhunter_ca-bundle.crt`。

另外每条通道都显式传 `-c http.proxy=`（空值）：环境变量里如果残留代理，
"我以为是直连、其实走了别的代理"这一类问题最难查。
