# my-vps

一台 VPS，一个出口 IP，给 Mac（Clash Verge Rev）和 iPhone（Shadowrocket）用。
目标场景：在大陆驻场几个月，国内站点直连，其余一律从服务器出去，**对外只暴露服务器的 IPv4**。

## 结构

```
你的 Mac / iPhone
  ├─ 订阅（Clash / Shadowrocket） ── HTTPS 2096 ─ Nginx ─ 随机路径下的静态文件
  ├─ 规则镜像 ────────────────────── HTTPS 2096 /rules/ ─ Nginx（服务器每天从上游同步，客户端不用连 GitHub）
  └─ 代理节点 Reality ────────────── TCP 443  ─ Xray（认证失败的连接回落到 127.0.0.1:8443 的正常 HTTPS 站点）
管理：ssh <名称>（TCP 22，只允许密钥）　开放端口：22 / 80 / 443 / 2096
```

| 目录 | 内容 |
| --- | --- |
| `local/` | 在 Mac 上跑：`connect.sh` 免密登录、`remote.sh` 部署/同步/验收、`check-mac.sh` 出差自检 |
| `server/` | 上传到服务器执行：`vps.py`（部署）、`dns_priority.py`（可选 DNS）、`templates/`（Xray 与 Clash 模板） |
| `rules/` | **你自己维护的**：`proxy-always.list`、`direct-extra.list`；`sources.json` 是上游规则集 |

仓库里**没有任何密钥**：UUID、Reality 密钥、订阅路径都在服务器上现生成，用 `remote.sh <名称> save` 取回。

## 分流规则

只有两个结果：**代理**或**直连**，兜底走代理。匹配顺序，从上到下，先命中先生效：

1. 服务器自己的 IP、局域网 → 直连
2. `rules/proxy-always.list`（必走代理：Claude、OpenAI、Gemini 等）→ **代理**
3. `rules/direct-extra.list`（你额外要直连的）→ 直连
4. 基础直连（连通性检测、几个常用国内站）→ 直连
5. 上游规则集，顺序见 `rules/sources.json`：局域网 → `category-ai-!cn`（代理）→ UnBan / GoogleCN → **Apple / 微软 / OneDrive（直连）** → GFW 列表（代理）→ 国内域名 / 国内 IP（直连）
6. `GEOIP,CN` 直连 → 腾讯海外网络 `IP-ASN,132203` 直连（修微信图片发不出去）→ `MATCH` 代理

要点：
- **必走代理清单排在所有直连规则前面**，所以即使 Claude/Gemini 的某个域名混进了国内列表、Apple 或微软规则集，也不会让对方看到大陆 IP。
- Apple / 微软 / OneDrive 保持直连（它们在 GFW 列表之前）。要改回代理，把 `sources.json` 里这三项的 `policy` 改成 `PROXY` 再 `sync`。
- 上游维护的 AI 规则集 `ai-non-cn` 放在直连规则之前，防止新出的 AI 域名落进微软/Google 直连规则。不想要就从 `sources.json` 里删掉那一行。
- 所有 IP 类规则都带 `no-resolve`，不在名单里的海外域名不会先被国内 DNS 解析（防 DNS 泄露）。代价：没收录进国内名单、却托管在国内的网站会绕道服务器——能打开，只是慢；把它加进 `direct-extra.list` 即可。
- DNS：fake-ip；**默认走境外 DoH（1.1.1.1 / 8.8.8.8，经代理）**，只有最终直连的域名才用阿里 / 腾讯 DoH。

### 日常增删规则

```bash
# 编辑 rules/proxy-always.list 或 rules/direct-extra.list，一行一条，# 开头是注释：
#   example.com            这个域名及全部子域名
#   DOMAIN,www.example.com 只匹配这一个
#   DOMAIN-KEYWORD,xxx / IP-CIDR,1.2.3.0/24 / IP-ASN,13335
./local/remote.sh tw sync        # 上传 → 重新渲染订阅 → 校验 → 发布；节点不断线
# 然后在 Clash Verge Rev 里更新订阅
```
写错了（域名不合法、写了 `,PROXY`）会指出行号并**拒绝发布**，线上订阅保持原样。

## 首次部署

**服务器要求**：独立公网 IPv4；**80 端口能从公网访问**（IP 证书续期必需，服务商有安全组/防火墙要放行 TCP 80、443、2096）；
Ubuntu 22.04+ / Debian 12+（x86_64 或 arm64，Python ≥ 3.10）；有 root。

```bash
# 1. 建立 ssh 名称（以后 ssh tw 直接登录）。两种登录方式选一种：
./local/connect.sh --alias tw --host 1.2.3.4 --password-prompt     # 终端里输入密码
./local/connect.sh --alias tw --host 1.2.3.4 --key ~/Desktop/key   # 服务商给的是私钥
# 2. 一键部署：上传 → 初始化 → 系统加固 → 证书 → Xray → 订阅 → 定时任务 → 验收，保存订阅地址后分别询问两个可选设置
./local/remote.sh tw deploy --ip 1.2.3.4 --timezone Asia/Taipei
```

每个阶段都可以重复执行；报错时先看「停止：」后面的原因，修好后重跑同一阶段（`remote.sh tw cert` 等）。
部署完成后服务器**关闭密码登录**，只能用 `~/.ssh/my-vps/<名称>/` 里的密钥。

### 部署后的两个可选项

验收通过后，终端会分别询问是否设置 **VPS 系统 DNS**、是否安装 **Mac 断网开关**。每次直接回车都跳过该项。无人值守部署会跳过两项，之后可以单独运行下列命令。

**VPS 的 DNS 优先级**。以 SSH 名称 `tw` 为例，在项目目录运行：

```bash
./local/remote.sh tw dns          # 查看当前 DNS 和建议顺序
./local/remote.sh tw dns apply    # 设置首选 1.1.1.1、次选 8.8.8.8
./local/remote.sh tw dns restore  # 恢复本工具修改前的配置
```

适用于已经部署的机器。工具会备份原配置，在 VPS 上请求 Google Fonts 的真实字体样式表，验证失败会尝试恢复并报告结果。Mac 导入订阅并开启 TUN 后，可用 `./local/check-mac.sh tw --fonts` 从客户端复测同一资源。修改作用于 VPS 的系统解析器，Clash 的客户端 DNS 仍由订阅管理。

支持静态 `resolv.conf`（同步默认 IPv4 接口的静态 ifupdown DNS 行）和使用 systemd-resolved 的系统（通过独立配置设置全局 DNS 和默认 DNS 路由）。resolved 会按服务器可用性选择上游。遇到其他管理器接管的文件、DHCP 生成的配置或冲突的默认 DNS 路由时，工具会说明原因。备份保存在 VPS 的 `/etc/my-vps/dns-priority.json`，恢复时会检查这些文件有无后续人工修改。

**Mac 断网开关**。在运行 Clash Verge Rev 的 **Mac 终端**，进入本项目目录后运行：

```bash
./local/install-clash-guard.sh    # 首次安装工具，默认关闭；兼容已有的 local.clash-guard 安装
clash-guard                      # 等同于 clash-guard status，查询防火墙、TUN 和开机自启
clash-guard on                   # 开启保护并随 Mac 启动
clash-guard off                  # 关闭保护并取消开机自启
clash-guard help                 # 离线查看用法
```

需要 Apple 命令行工具提供的 `/usr/bin/python3`。安装、查看实时 PF 状态和切换保护会按需请求 Mac 管理员密码。当前支持 Clash Verge Rev 服务模式的 root 核心和 `utun1024`（IPv4 地址 `198.18.0.1`）。开启前建议先导入订阅、打开 TUN。隧道未就绪时，命令会让你确认是否进入拦截模式。

保护范围是普通应用新建的公网 TCP/UDP 连接，包含 IPv4 和 IPv6。允许局域网、规则列出的保留地址、root 进程以及隧道内的流量。守护服务会定期检查并补回自己的 PF 规则。代理节点失效时的分流由 Clash 决定。离线时仍可用 `clash-guard off`；原有急救命令 `sudo sh "/Library/Application Support/clash-guard/off.sh"` 也可用。

### 一定要备份的两样东西

- **`~/.ssh/my-vps/<名称>/`**：这把密钥丢了就进不去服务器（只能去服务商后台重装系统）。
- **服务器配置备份**：`./local/remote.sh tw pull-backup`，拉到本机 `backups/`（含密钥，已在 `.gitignore`）。服务器每天自动备份 7 份，但只留在服务器本机；服务器坏了重装后，靠本机这份可以保持 UUID 和订阅地址不变。

## 客户端

**Mac · Clash Verge Rev**（旧的 Clash for Windows 不支持 Reality）
1. 订阅 → 粘贴桌面 `my-server-<名称>.md` 里的 Clash 订阅地址。
2. 选「**规则**」模式（不要用全局，否则国内站也走代理）。
3. 打开「**虚拟网卡模式（TUN）**」。只开系统代理的话，浏览器 WebRTC 的 UDP 会从本地网络直接出去，泄露真实 IP。
4. Clash 设置里的「IPv6」保持关闭；仍然泄露时见下面的 `check-mac.sh`。

**iPhone · Shadowrocket**
1. 添加订阅 → 粘贴 Shadowrocket 订阅地址，得到一个节点。
2. 分流规则在手机上自己设。**至少把「必走代理」对照一遍**：桌面文件里有一个 `proxy-always.list` 地址，
   可以在 Shadowrocket 的「配置 → 规则 → 添加规则 → RULE-SET」里用它，策略选「代理」，放在最前面；`direct-extra.list` 同理，策略选「直连」。
3. iPhone 用的是**另一套 UUID**（不带 vision 流控），Mac 的订阅不能导进去。

## 出发前的硬性关口

Xray 配置和 Clash 的 DNS 设计是新写的，**没有在真实服务器和真实客户端上跑过**。必须在台湾验收通过再出发：

1. `./local/remote.sh tw verify --full`：服务器端验收，全部 PASS。其中「端到端」两项是用 Xray 自己当客户端，实测 Mac / iPhone 两种身份都能通过 Reality 上网、出口是服务器的 IPv4、IPv6 目标连不上。
2. Mac 上开 TUN、规则模式，跑 `./local/check-mac.sh tw`：TCP 连通、证书剩余天数、出口 IPv4、IPv6、WebRTC/STUN、DNS 都 PASS。
3. 手动：`ipinfo.io` 国家不是 CN；Claude / ChatGPT / Gemini 能正常登录和使用；淘宝、微信、B 站直连正常；微信发图片正常。
4. iPhone：连上节点，出口 IP 是服务器。
5. 用手机热点（另一家运营商）再跑一遍步骤 2——台湾到大陆的线路质量只能这样提前看到。
6. 重启一次服务器（`ssh tw reboot`），等 2 分钟后再跑 `verify`，确认 Xray、Nginx、定时器都自己回来了。

**到了大陆之后**：每换一个网络（酒店、公司、家里宽带）先跑 `check-mac.sh tw`。大陆的电信、联通、移动很多已有 IPv6，
如果 IPv6 那一项 FAIL，说明 IPv6 绕过了虚拟网卡，网站会看到你的大陆 IPv6；按脚本提示用 `networksetup` 暂时关掉当前网络服务的 IPv6，回台湾后再恢复。

## 出问题怎么办

先在 Mac 上跑 `./local/check-mac.sh tw`，再跑 `./local/remote.sh tw verify`，看哪一项 FAIL。

| 现象 | 先做 |
| --- | --- |
| 连不上，`check-mac.sh` 里 TCP 443 不通 | 换手机热点试。热点能通：当前网络的问题；都不通：服务器或 IP 的问题，`ssh tw` 能登录的话 `verify` 看服务是否在运行 |
| `ssh tw` 也登录不了 | 服务商后台看服务器是否开机；还不行用后台的 VNC 控制台 |
| 订阅更新失败 / 规则下载不了 | `check-mac.sh` 的证书项，剩余 < 2 天就是续期失败：`ssh tw 'journalctl -u my-vps-cert-renew -n 30'`，通常是 80 端口被安全组拦了 |
| 某个网站走错了（该直连的走了代理，或反过来） | 加进 `direct-extra.list` 或 `proxy-always.list`，`remote.sh tw sync`，客户端更新订阅 |
| 订阅地址发给了别人 | `./local/remote.sh tw rotate-sub`，再 `save`，客户端重新导入；旧地址立刻失效 |
| 服务器被重装 / 换了新服务器 | 用 `pull-backup` 拉到的备份恢复，或直接重新 `deploy`（会生成新的 UUID 和订阅地址，客户端要重新导入） |

不要为了「修好」去关证书校验、改用自签名证书或开全局模式。

## 已知风险与未验证项

- 如果大陆的网络到这个 IP 不通，配置层面没有办法（换 IP / 线路只能找服务商）。单台服务器、单个节点是最大的单点风险；出发前建议再备一台不同服务商、不同网段的机器。
- 证书是 Let's Encrypt IP 证书，约 6 天有效，**没有邮件通知**。靠 `check-mac.sh`（剩余 < 2 天会 WARN）和 `verify` 发现续期失败。Reality 节点本身不用证书，证书失效时先坏的是订阅和规则更新（以及探测 443 时看到的回落站点），代理还能用，但要尽快处理。
- Xray 固定 v26.7.28，SHA-256 已写在脚本里（该版本已在生产环境同时验证过 Shadowrocket 与 Mihomo）。升级前必须先在测试机上用真实客户端验证。
- Reality 的 `serverNames` 同时含服务器 IP 和空字符串：客户端不会把 IP 当 SNI 发送。
- DNS 泄露检测用第三方 `bash.ws`，不可用时是 SKIP，请改用 <https://browserleaks.com/dns> 人工查看。
- 规则上游（ACL4SSR、MetaCubeX、chnroutes2）的内容我在编写时没能下载到，格式一致性由服务器上的 `sub` 和 `verify` 检查（声明的 behavior 与文件实际内容不符会直接报错，不会发布）。

## 第三方许可

本项目沿用了 [xiaoxiaodong-vps](https://github.com/nevertoday/xiaoxiaodong-vps) 的部分内容。相应内容适用以下 MIT 许可。

<details>
<summary>查看许可全文</summary>

```text
MIT License

Copyright (c) 2026 Xiaoxiaodong

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

</details>
