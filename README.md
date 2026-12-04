# my-vps

一台 VPS，一个出口 IP，给 Mac（Clash Verge Rev）和 iPhone（Shadowrocket）用。
目标场景：在大陆驻场几个月，国内站点直连，其余一律从服务器出去，**对外只暴露服务器的 IPv4**。

参考并精简自开源项目 [nevertoday/xiaoxiaodong-vps](https://github.com/nevertoday/xiaoxiaodong-vps)（MIT，见 `LICENSE-xiaoxiaodong-vps`）：
去掉了 3x-ui 面板、CLIProxyAPI、订阅中间层、流量显示和多语言，只保留代理本身。

## 结构

```
你的 Mac / iPhone
  ├─ 订阅（Clash / Shadowrocket） ── HTTPS 2096 ─ Nginx ─ 随机路径下的静态文件
  ├─ 规则镜像 ────────────────────── HTTPS 2096 /rules/ ─ Nginx（服务器每天从上游同步，客户端不用连 GitHub）
  ├─ 主力节点 Reality ────────────── TCP 443  ─ Xray（认证失败的连接回落到 127.0.0.1:8443 的正常 HTTPS 站点）
  └─ 备用节点 VLESS+TLS ──────────── TCP 2443 ─ Xray（同一张 Let's Encrypt IP 证书）
管理：ssh <名称>（TCP 22，只允许密钥）　开放端口：22 / 80 / 443 / 2443 / 2096
```

| 目录 | 内容 |
| --- | --- |
| `local/` | 在 Mac 上跑：`connect.sh` 免密登录、`remote.sh` 部署/同步/验收、`check-mac.sh` 出差自检 |
| `server/` | 上传到服务器执行：`vps.py`（全部逻辑）、`templates/`（Xray 与 Clash 模板） |
| `rules/` | **你自己维护的**：`proxy-always.list`、`direct-extra.list`；`sources.json` 是上游规则集 |

仓库里**没有任何密钥**：UUID、Reality 密钥、订阅路径都在服务器上现生成，用 `remote.sh <名称> save` 取回。

## 分流规则（已定稿）

只有两个结果：**代理**或**直连**，兜底走代理。匹配顺序，从上到下，先命中先生效：

1. 服务器自己的 IP、局域网 → 直连
2. `rules/proxy-always.list`（必走代理：Claude、OpenAI、Gemini 等）→ **代理**
3. `rules/direct-extra.list`（你额外要直连的）→ 直连
4. 基础直连（连通性检测、几个常用国内站）→ 直连
5. 上游规则集，顺序见 `rules/sources.json`：局域网 → `category-ai-!cn`（代理）→ UnBan / GoogleCN → **Apple / 微软 / OneDrive（直连）** → GFW 列表（代理）→ 国内域名 / 国内 IP（直连）
6. `GEOIP,CN` 直连 → 腾讯海外网络 `IP-ASN,132203` 直连（修微信图片发不出去）→ `MATCH` 代理

要点：
- **必走代理清单排在所有直连规则前面**，所以即使 Claude/Gemini 的某个域名混进了国内列表、Apple 或微软规则集，也不会让对方看到大陆 IP。
- Apple / 微软 / OneDrive 按你的决定保持直连（它们在 GFW 列表之前）。要改回代理，把 `sources.json` 里这三项的 `policy` 改成 `PROXY` 再 `sync`。
- 比讨论时多保留了一个上游维护的 AI 规则集 `ai-non-cn`（放在直连规则之前，防止新出的 AI 域名落进微软/Google 直连规则）。不想要就从 `sources.json` 里删掉那一行。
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

**服务器要求**：独立公网 IPv4；**80 端口能从公网访问**（IP 证书续期必需，服务商有安全组/防火墙要放行 TCP 80、443、2443、2096）；
Ubuntu 22.04+ / Debian 12+（x86_64 或 arm64，Python ≥ 3.10）；有 root。

```bash
# 1. 建立 ssh 名称（以后 ssh tw 直接登录）。三种登录方式选一种：
./local/connect.sh --alias tw --host 1.2.3.4 --password-prompt     # 终端里输入密码
./local/connect.sh --alias tw --host 1.2.3.4 --key ~/Desktop/key   # 服务商给的是私钥
# 2. 一键部署：上传 → 初始化 → 系统加固 → 证书 → Xray → 订阅 → 定时任务 → 验收
./local/remote.sh tw deploy --ip 1.2.3.4 --timezone Asia/Taipei
# 3. 把订阅地址存到桌面（不会打印在终端）
./local/remote.sh tw save
```

每个阶段都可以重复执行；报错时先看「停止：」后面的原因，修好后重跑同一阶段（`remote.sh tw cert` 等）。
部署完成后服务器**关闭密码登录**，只能用 `~/.ssh/my-vps/<名称>/` 里的密钥——请备份这个目录，也请定期 `remote.sh tw pull-backup`。

## 客户端

**Mac · Clash Verge Rev**（旧的 Clash for Windows 不支持 Reality）
1. 订阅 → 粘贴 `save` 导出文件里的 Clash 订阅地址。
2. 选「**规则**」模式（不要用全局，否则国内站也走代理）。
3. 打开「**虚拟网卡模式（TUN）**」。只开系统代理的话，浏览器 WebRTC 的 UDP 会从本地网络直接出去，泄露真实 IP。
4. Clash 设置里的「IPv6」保持关闭；仍然泄露时见下面 `check-mac.sh` 的处理办法。
5. 分组 `PROXY` 默认选 `AUTO`（Reality 不通时自动切到 TLS 备用节点），也可以手动指定。

**iPhone · Shadowrocket**
1. 添加订阅 → 粘贴 Shadowrocket 订阅地址，得到两个节点。
2. 分流规则按你的决定在手机上自己设。**至少把「必走代理」对照一遍**：`save` 导出文件里有一个 `proxy-always.list` 地址，
   可以在 Shadowrocket 的「配置 → 规则 → 添加规则 → RULE-SET」里用它，策略选「代理」，放在最前面；`direct-extra.list` 同理，策略选「直连」。
3. iPhone 用的是**另一套 UUID**（不带 vision 流控），Mac 的订阅不能导进去。

## 出发前的硬性关口

方案的 Xray 配置、Clash 的 DNS 设计是新写的，**没有在真实服务器和真实客户端上跑过**。必须在台湾验收通过再出发：

1. `./local/remote.sh tw verify --full`：服务器端验收，全部 PASS。其中「端到端」四项是用 Xray 自己当客户端，实测两个节点 × 两种身份（Mac / iPhone）都能上网、出口是服务器的 IPv4、IPv6 目标连不上。
2. Mac 上开 TUN、规则模式，跑 `./local/check-mac.sh tw`：TCP 连通、证书剩余天数、出口 IPv4、IPv6、WebRTC/STUN、DNS 都 PASS。
3. 手动：`ipinfo.io` 国家不是 CN；Claude / ChatGPT / Gemini 能正常登录和使用；淘宝、微信、B 站直连正常；微信发图片正常。
4. iPhone：两个节点各连一次，出口 IP 是服务器。
5. 在 Mac 上直接用手机热点（另一家运营商）再跑一遍步骤 2——台湾到大陆的线路质量只能这样提前看到。
6. 把服务器的 `restart_xray_on_renew` 保持 `true`（默认）。证书每约 6 天续期一次，续期后会重启 Xray（断线几秒，客户端自动重连）。
   想避免这几秒，等你实测确认 Xray 能热加载新证书（`verify --full` 里「正在使用磁盘上最新的证书」在一次真实续期后仍 PASS）再改成 `false`（`/etc/my-vps/deploy.json`）。

**到了大陆之后**：每换一个网络（酒店、公司、家里宽带）先跑 `check-mac.sh tw`。大陆的电信、联通、移动很多已有 IPv6，
如果 IPv6 那一项 FAIL，说明 IPv6 绕过了虚拟网卡，网站会看到你的大陆 IPv6；按脚本提示用 `networksetup` 暂时关掉当前网络服务的 IPv6，回台湾后再恢复。

## 已知风险与未验证项

- 如果大陆的网络到这个 IP 不通，配置层面没有办法（换 IP / 线路只能找服务商）。单台服务器是最大的单点风险；出发前建议再备一台不同服务商、不同网段的机器。
- 证书是 Let's Encrypt IP 证书，约 6 天有效，**没有邮件通知**。靠 `check-mac.sh`（剩余 < 2 天会 WARN）和 `verify` 发现续期失败；Reality 主节点不依赖证书，证书失效时坏掉的是 2443 备用节点和订阅更新。
- Xray 固定 v26.7.28，沿用原作者的 SHA-256（该版本已在生产环境同时验证过 Shadowrocket 与 Mihomo）。升级前必须先在测试机上用真实客户端验证。
- Reality 的 `serverNames` 同时含服务器 IP 和空字符串，原因同样沿用原作者：客户端不会把 IP 当 SNI 发送。
- DNS 泄露检测用第三方 `bash.ws`，不可用时是 SKIP，请改用 <https://browserleaks.com/dns> 人工查看。
- 规则上游（ACL4SSR、MetaCubeX、chnroutes2）的内容我在编写时没能下载到，格式一致性由服务器上的 `sub` 和 `verify` 检查（声明的 behavior 与文件实际内容不符会直接报错，不会发布）。

## 与原项目的差异

| | 原项目 | 本仓库 |
| --- | --- | --- |
| 面板 | 3x-ui | 无，Xray 直接由模板生成配置 |
| 订阅 | 3x-ui 订阅 + 中间层 | 脚本渲染成静态文件，Nginx 在随机路径下提供 |
| 分流 | 十几个分组 | 两组（代理 / 直连）+ 两份你自己维护的清单 |
| DNS | 国内 DoH 为主，87 个 AI 域名单独走境外 DoH | 境外 DoH 为主，只有直连域名走国内 DoH |
| 出站 | ForceIPv4 + 拦截 `::/0` | 同上，且 `direct-ipv4` 是**唯一**的 freedom 出站，并有 verify 和端到端实测 |
| Xray 运行用户 | root | 专用 `xray` 用户，证书由续期钩子复制给它 |
| Apple / 微软 | 默认直连的可选分组 | 直连规则集（按你的决定） |
| 证书续期后 | 重启 x-ui | 同步证书 → 重载 Nginx → 重启 Xray（可关） |
