#!/usr/bin/env python3
"""check-mac.sh 的辅助检测（只用标准库）。

    netcheck.py stun       # 用 STUN 查 UDP 出口 IP（浏览器 WebRTC 看到的就是它）
    netcheck.py dnsleak    # 用 bash.ws 查 DNS 解析器的国家（尽力而为，第三方服务不可用时返回 SKIP）

输出一行：OK <详情> / LEAK <详情> / SKIP <原因>，退出码 0 / 1 / 0。
"""
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request

MAGIC = 0x2112A442


def stun_request():
    txid = os.urandom(12)
    return txid, struct.pack('!HHI', 0x0001, 0, MAGIC) + txid


def parse_stun(data, txid):
    """从 Binding Response 里取出映射地址（XOR-MAPPED-ADDRESS 优先）。返回 IP 字符串或 None。"""
    if len(data) < 20:
        return None
    mtype, mlen, cookie = struct.unpack('!HHI', data[:8])
    if mtype != 0x0101 or cookie != MAGIC or data[8:20] != txid:
        return None
    pos, end, found = 20, min(20 + mlen, len(data)), None
    while pos + 4 <= end:
        atype, alen = struct.unpack('!HH', data[pos:pos + 4])
        val = data[pos + 4:pos + 4 + alen]
        if atype == 0x0020 and len(val) >= 8 and val[1] == 0x01:      # XOR-MAPPED-ADDRESS, IPv4
            raw = struct.unpack('!I', val[4:8])[0] ^ MAGIC
            return socket.inet_ntoa(struct.pack('!I', raw))
        if atype == 0x0020 and len(val) >= 20 and val[1] == 0x02:     # IPv6
            key = struct.pack('!I', MAGIC) + txid
            return socket.inet_ntop(socket.AF_INET6, bytes(b ^ k for b, k in zip(val[4:20], key)))
        if atype == 0x0001 and len(val) >= 8 and val[1] == 0x01:      # MAPPED-ADDRESS
            found = socket.inet_ntoa(val[4:8])
        pos += 4 + alen + (-alen % 4)
    return found


def stun_query(host, port, timeout=4):
    txid, req = stun_request()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(req, (host, port))
        data, _ = s.recvfrom(2048)
    return parse_stun(data, txid)


def cmd_stun(expect):
    for host, port in (('stun.l.google.com', 19302), ('stun.cloudflare.com', 3478)):
        try:
            ip = stun_query(host, port)
        except OSError:
            continue
        if ip:
            if expect and ip == expect:
                return 0, f'OK UDP 出口 {ip}（{host}）'
            return 1, f'LEAK UDP 出口是 {ip}，不是服务器 IP {expect or "?"}：TUN 虚拟网卡模式没开，或 UDP 没走代理'
    return 0, 'SKIP 两个 STUN 服务器都没有响应（UDP 可能被拦，浏览器 WebRTC 也就无从泄露）'


def dns_leak_verdict(entries):
    """entries 是 bash.ws 返回的 JSON 列表。返回 (退出码, 文字)。"""
    dns = [e for e in entries if e.get('type') == 'dns']
    if not dns:
        return 0, 'SKIP 没有收到任何 DNS 解析记录（第三方服务不可用，请改用 https://browserleaks.com/dns 人工查看）'

    def country(e):
        return (e.get('country_name') or e.get('country') or '').strip()
    bad = [e for e in dns if country(e).lower() in ('china', 'cn', 'hong kong', 'hk')]
    desc = '；'.join(f"{e.get('ip', '?')}（{country(e) or '?'}）" for e in dns[:6])
    if bad:
        return 1, 'LEAK 测试站收到了中国大陆（或香港）的 DNS 解析器：' + desc
    return 0, f'OK 测试站看到的解析器：{desc}'


def cmd_dnsleak():
    def get(url, timeout=8):
        req = urllib.request.Request(url, headers={'User-Agent': 'my-vps-check/1'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode('utf-8', 'replace')
    try:
        tid = get('https://bash.ws/id').strip()
        if not tid.isalnum() or len(tid) > 64:
            return 0, 'SKIP bash.ws 返回了意外内容'
        for i in range(1, 7):
            try:
                get(f'https://{i}.{tid}.bash.ws/', 4)      # 只为触发一次 DNS 解析，连接失败无所谓
            except Exception:
                pass
        time.sleep(1)
        return dns_leak_verdict(json.loads(get(f'https://bash.ws/dnsleak/test/{tid}?json')))
    except Exception as e:
        return 0, f'SKIP bash.ws 不可用（{type(e).__name__}），请改用 https://browserleaks.com/dns 人工查看'


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ('stun', 'dnsleak'):
        print('用法：netcheck.py stun|dnsleak', file=sys.stderr)
        return 2
    code, text = cmd_stun(os.environ.get('EXPECT_IP', '')) if sys.argv[1] == 'stun' else cmd_dnsleak()
    print(text)
    return code


if __name__ == '__main__':
    sys.exit(main())
