#!/usr/bin/env bash
# 在 Mac 上自检：代理是否真的把出口、IPv6、UDP（WebRTC）、DNS 都管住了。
# 出发前、到达每一个新网络（酒店、公司、家里的宽带）之后都跑一遍。
#
#   check-mac.sh <名称> [--fonts]    # <名称> 是 ssh 名称；先在 Clash Verge Rev 里开启「虚拟网卡模式（TUN）」并选「规则」模式
#
# 判定：PASS 正常；FAIL 有泄露或不可用，必须处理；SKIP 无法判断（第三方服务不可用等）；WARN 提醒。
set -uo pipefail
ALIAS="${1:?用法：check-mac.sh <ssh名称>}"
HERE="$(cd "$(dirname "$0")" && pwd)"
IP=$(ssh -G "$ALIAS" 2>/dev/null | awk '$1=="hostname"{print $2}')
[[ "$IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "找不到 ssh 名称 $ALIAS 对应的服务器 IP（先跑 connect.sh）" >&2; exit 2; }

FAILS=0
row() { printf '%-5s %s\n' "$1" "$2"; [ "$1" = FAIL ] && FAILS=$((FAILS+1)); return 0; }

echo "服务器 $IP · 本机时区 $(date +%Z)（出差时本机时区以所在地为准即可，不影响出口 IP）"
echo

# 1. 到服务器的 TCP 连通性：规则里服务器 IP 是直连，所以这一项测的是你当前网络到服务器的真实线路
for port in 443 2096; do
  if nc -z -G 6 "$IP" "$port" >/dev/null 2>&1; then row PASS "TCP $port 可连"; else
    row FAIL "TCP $port 连不上：当前网络到这个 IP 不通，配置层面没有办法，换网络（手机热点）验证，必要时联系服务商换 IP / 线路"; fi
done

# 2. 证书（Let's Encrypt IP 证书只有约 6 天，续期悄悄失败要在这里被发现）
if echo | openssl s_client -connect "$IP:2096" -servername "$IP" 2>/dev/null | openssl x509 -noout -checkend 0 >/dev/null 2>&1; then
  if echo | openssl s_client -connect "$IP:2096" -servername "$IP" 2>/dev/null | openssl x509 -noout -checkend 172800 >/dev/null 2>&1; then
    row PASS "IP 证书有效，剩余超过 2 天"
  else
    row WARN "IP 证书 2 天内到期：续期可能失败了，ssh $ALIAS 'journalctl -u my-vps-cert-renew -n 30'，并跑 remote.sh $ALIAS verify"
  fi
else
  row FAIL "IP 证书已过期或读不到：订阅和规则更新会失败（Reality 节点本身不受影响，暂时还能用）。跑 remote.sh $ALIAS verify"
fi

# 3. 出口 IPv4 必须是服务器
OUT4=$(curl -4 -s -m 12 https://api.ipify.org 2>/dev/null || true)
if [ "$OUT4" = "$IP" ]; then row PASS "出口 IPv4 = 服务器 $IP"
elif [ -z "$OUT4" ]; then row FAIL "取不到出口 IP：代理没开或节点不通（先在 Clash Verge Rev 里切到另一个节点试）"
else row FAIL "出口 IPv4 是 $OUT4，不是服务器 $IP：TUN 虚拟网卡模式没开，或没选「规则」模式，或这个检测站被判成了直连"; fi

# 仅在能确认普通 IPv4 流量经过这台 VPS 时，才把字体请求计入代理验收。
# 两次请求都跳过显式系统代理，使用当前路由/TUN。
if [ "${2:-}" = --fonts ]; then
  font_url='https://fonts.googleapis.com/css2?family=Roboto'
  if /sbin/route -n get 1.1.1.1 2>/dev/null | grep -Eq 'interface: utun[0-9]+' &&
     [ "$(curl -q --noproxy '*' -4fsS --max-time 10 https://api.ipify.org 2>/dev/null)" = "$IP" ]; then
    css=$(curl -q --noproxy '*' -4fsS --max-time 15 "$font_url" 2>/dev/null) &&
      [[ "$css" == *'@font-face'* ]] && row PASS "Google Fonts 字体样式表可通过当前 TUN 获取" ||
      row FAIL "Google Fonts 请求失败；请比较 VPS 上的 DNS 和目标地址"
  else
    row SKIP "未确认 TUN 的出口是这台 VPS，跳过 Google Fonts 客户端验证"
  fi
fi

# 4. IPv6：访问纯 IPv6 目标必须失败；若成功说明 IPv6 绕过了虚拟网卡，网站会看到你的大陆 IPv6
OUT6=$(curl -6 -s -m 8 https://ipv6.icanhazip.com 2>/dev/null || true)
if [ -z "$OUT6" ]; then row PASS "IPv6 出口：没有（访问纯 IPv6 目标失败，符合预期）"
else
  row FAIL "IPv6 出口是 $OUT6：IPv6 绕过了代理。临时关掉当前网络服务的 IPv6：
        networksetup -listallnetworkservices        # 找到正在用的服务名，例如 Wi-Fi
        sudo networksetup -setv6off \"Wi-Fi\"            # 回台湾后恢复：sudo networksetup -setv6automatic \"Wi-Fi\""
fi

# 5. UDP / WebRTC：STUN 看到的出口必须是服务器
if command -v python3 >/dev/null 2>&1; then
  res=$(EXPECT_IP="$IP" python3 "$HERE/netcheck.py" stun 2>&1); code=$?
  case "$res" in OK*) row PASS "WebRTC/STUN ${res#OK }";; LEAK*) row FAIL "WebRTC/STUN ${res#LEAK }";; *) row SKIP "WebRTC/STUN ${res#SKIP }";; esac
  res=$(python3 "$HERE/netcheck.py" dnsleak 2>&1)
  case "$res" in OK*) row PASS "DNS ${res#OK }";; LEAK*) row FAIL "DNS ${res#LEAK }";; *) row SKIP "DNS ${res#SKIP }";; esac
else
  row SKIP "本机没有 python3，跳过 WebRTC 和 DNS 检测（请在浏览器打开 https://browserleaks.com/webrtc 和 /dns 人工查看）"
fi

echo
if [ "$FAILS" = 0 ]; then echo "全部通过（SKIP / WARN 请自己看一眼）。"; else echo "有 $FAILS 项 FAIL，处理完再重跑。"; fi
echo "还没覆盖的两件事请人工确认：① 浏览器打开 https://ipinfo.io 国家不是 CN；② 微信发图片正常（直连规则生效）。"
[ "$FAILS" = 0 ]
