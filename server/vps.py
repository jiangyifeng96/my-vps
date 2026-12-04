#!/usr/bin/env python3
"""my-vps 服务器端部署工具。

在一台全新的 Debian / Ubuntu VPS 上以 root 运行（通常由 local/remote.sh 通过 ssh 调用）。
每个阶段都可以重复执行：做过的会跳过，失败后修好原因再跑同一个阶段即可。
凭据只写入 /etc/my-vps/credentials.json（0600），除 export 外不会打印到终端。

    vps.py init --ip 1.2.3.4 --alias tw [--timezone Asia/Taipei]
    vps.py all                 # base → cert → xray → sub → maint → verify
    vps.py sub                 # 改了 rules/ 或模板之后重新渲染订阅
    vps.py verify [--full]
    vps.py export              # 打印订阅地址（请重定向到本机文件）

阶段：init base cert xray sub maint verify | 其他：rules backup export cert-hook
"""
import argparse, base64, datetime, hashlib, http.client, ipaddress, json, os, pathlib, re, secrets
import shutil, socket, ssl, subprocess, sys, tarfile, tempfile, time, urllib.parse, urllib.request
import uuid, zipfile
import concurrent.futures

HERE = pathlib.Path(__file__).resolve().parent          # <仓库>/server
ROOT = HERE.parent                                       # 仓库根：上传目录或 /opt/my-vps/repo
TEMPLATES = HERE / 'templates'
USER_RULES = ROOT / 'rules'

ETC = pathlib.Path('/etc/my-vps')
DEPLOY = ETC / 'deploy.json'
CREDS = ETC / 'credentials.json'
OPT = pathlib.Path('/opt/my-vps')
REPO_DST = OPT / 'repo'
CERTBOT = OPT / 'certbot'
VAR = pathlib.Path('/var/lib/my-vps')
MIRROR = VAR / 'rules'                 # 上游规则镜像（Nginx 在 /rules/ 提供）
SUBDIR = VAR / 'sub'                   # 订阅文件（Nginx 在 /s/<随机令牌>/ 提供）
MIRROR_STATE = VAR / 'rules-state.json'
BACKUPS = pathlib.Path('/var/backups/my-vps')
XRAY_BIN = pathlib.Path('/usr/local/bin/xray')
XRAY_ASSETS = pathlib.Path('/usr/local/share/xray')
XRAY_ETC = pathlib.Path('/etc/xray')
XRAY_CERTS = XRAY_ETC / 'certs'
XRAY_CONF = XRAY_ETC / 'config.json'
TOOL_LINK = pathlib.Path('/usr/local/sbin/my-vps')

# 已在原作者生产环境验证的组合（同时测过 Shadowrocket 与 Mihomo）。Xray 26.9.x 起会拒绝不带 ML-KEM
# 的 ClientHello，Shadowrocket 连不上。升级前必须先在测试机上用真实的 Shadowrocket 和 Clash Verge Rev 实测，
# 再同时改这里的版本号和 SHA-256。
XRAY_VERSION = 'v26.7.28'
XRAY_ASSET = {'amd64': ('Xray-linux-64.zip', '8195d909f1109b8f3d99eefe401a3c451d7bf4af71f24d3815420f77e5dd2a40'),
              'arm64': ('Xray-linux-arm64-v8a.zip', 'f5698bb218ada3b4022db26fafc39601c5f53b46b19eb76c9616325985807501')}

PORT = {'http': 80, 'reality': 443, 'tls': 2443, 'sub': 2096, 'fallback': 8443}
SUB_FILES = {'clash': 'clash.yaml', 'shadowrocket': 'shadowrocket.txt',
             'proxy': 'proxy-always.list', 'direct': 'direct-extra.list'}
UA = 'my-vps/1'


# ---------------------------------------------------------------- helpers
def say(msg):
    print('[my-vps] ' + msg, flush=True)


def die(msg):
    print('[my-vps] 停止：' + msg, file=sys.stderr, flush=True)
    sys.exit(2)


def run(cmd, check=True, quiet=False, timeout=600, env=None, input=None):
    """运行命令；出错时只显示最后几行输出，不回显参数（参数里可能有密钥）。"""
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, input=input)
    if check and p.returncode:
        tail = (p.stderr or p.stdout).strip().splitlines()[-6:]
        die(f'{pathlib.Path(cmd[0]).name} 退出码 {p.returncode}\n' + '\n'.join(tail))
    if not quiet and p.stdout.strip() and os.environ.get('MYVPS_VERBOSE'):
        print(p.stdout.strip())
    return p


def write(path, text, mode=0o644, owner=None):
    """原子写入：先写同目录临时文件，再改名。"""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    with os.fdopen(fd, 'wb' if isinstance(text, bytes) else 'w') as f:
        f.write(text)
    os.chmod(tmp, mode)
    if owner:
        shutil.chown(tmp, *owner)
    os.replace(tmp, path)


def load(path):
    return json.loads(pathlib.Path(path).read_text())


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def download(url, dest):
    run(['curl', '--fail', '--silent', '--show-error', '--location', '--retry', '3', '--connect-timeout', '10',
         '--max-time', '300', '--user-agent', UA, '--output', str(dest), url])


def arch():
    m = os.uname().machine
    return {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(m) or die('不支持的 CPU 架构：' + m)


def systemctl(*args, check=True):
    return run(['systemctl', *args], check=check, quiet=True)


def active(unit_name):
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit_name]).returncode == 0


def unit(name, text):
    write(f'/etc/systemd/system/{name}', text)


def deploy():
    if not DEPLOY.exists():
        die('还没有初始化，请先运行 init')
    return load(DEPLOY)


def creds():
    return load(CREDS)


def save_creds(c):
    write(CREDS, json.dumps(c, indent=2, ensure_ascii=False), 0o600)


def mark(phase, **info):
    d = deploy()
    d.setdefault('done', {})[phase] = dict(info, at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
    write(DEPLOY, json.dumps(d, indent=2, ensure_ascii=False), 0o600)


def local_ipv4s():
    out = run(['ip', '-j', '-4', 'address', 'show'], quiet=True).stdout
    return {a['local'] for x in json.loads(out) for a in x.get('addr_info', [])}


def public_ipv4():
    for url in ('https://api.ipify.org', 'https://ifconfig.me/ip', 'https://ipv4.icanhazip.com'):
        try:
            p = subprocess.run(['curl', '-4', '-fsS', '--max-time', '8', url], capture_output=True, text=True)
            ip = p.stdout.strip()
            ipaddress.IPv4Address(ip)
            return ip
        except Exception:
            continue
    return None


def https_get(ip, port, path, headers=None, timeout=10, loopback=False):
    """对服务器 IP 发 HTTPS GET，完整校验证书（主机名按 IP 校验）。loopback=True 时改连 127.0.0.1，
    用于服务器连不到自己公网 IP 的网络环境（NAT 回环不通）。"""
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(ip, port, timeout=timeout, context=ctx)
    raw = socket.create_connection(('127.0.0.1' if loopback else ip, port), timeout=timeout)
    conn.sock = ctx.wrap_socket(raw, server_hostname=ip)
    conn.request('GET', path, headers=headers or {'User-Agent': UA})
    r = conn.getresponse()
    body = r.read()
    conn.close()
    return r.status, r.headers, body


def fetch(ip, port, path, headers=None):
    """先走公网 IP，网络层连不上再走回环；证书错误不重试（那是真问题）。"""
    try:
        return https_get(ip, port, path, headers)
    except (OSError, http.client.HTTPException) as e:
        if isinstance(e, ssl.SSLError):
            raise
        return https_get(ip, port, path, headers, loopback=True)


def ensure_user(name):
    if subprocess.run(['id', name], capture_output=True).returncode:
        run(['useradd', '--system', '--no-create-home', '--home-dir', '/nonexistent', '--shell', '/usr/sbin/nologin', name])


def install_tool():
    """把仓库（server/ + rules/）复制到 /opt/my-vps/repo，定时任务和 my-vps 命令都用这一份。"""
    if HERE.parent.resolve() != REPO_DST.resolve():
        OPT.mkdir(parents=True, exist_ok=True)
        tmp = OPT / 'repo.new'
        if tmp.exists():
            shutil.rmtree(tmp)
        shutil.copytree(HERE.parent, tmp, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if REPO_DST.exists():
            shutil.rmtree(REPO_DST)
        tmp.rename(REPO_DST)
    (REPO_DST / 'server' / 'vps.py').chmod(0o755)
    TOOL_LINK.unlink(missing_ok=True)
    TOOL_LINK.symlink_to(REPO_DST / 'server' / 'vps.py')


def fill(obj, mapping):
    """模板占位符替换：字符串恰好等于 {{KEY}} 时换成原始类型（数字、列表），否则做文本替换。"""
    if isinstance(obj, dict):
        return {k: fill(v, mapping) for k, v in obj.items()}
    if isinstance(obj, list):
        return [fill(v, mapping) for v in obj]
    if isinstance(obj, str):
        m = re.fullmatch(r'\{\{(\w+)\}\}', obj)
        if m and m.group(1) in mapping:
            return mapping[m.group(1)]
        for k, v in mapping.items():
            obj = obj.replace('{{' + k + '}}', str(v))
        return obj
    return obj


# ---------------------------------------------------------------- init
def cmd_init(a):
    try:
        ipaddress.IPv4Address(a.ip)
    except ValueError:
        die('--ip 必须是服务器的公网 IPv4')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9.-]{0,30}', a.alias):
        die('--alias 只能用字母、数字、点和连字符，并以字母开头')
    tz = a.timezone or run(['timedatectl', 'show', '--property=Timezone', '--value'], quiet=True).stdout.strip() or 'Etc/UTC'
    if not pathlib.Path('/usr/share/zoneinfo/' + tz).exists():
        die('无效时区：' + tz)
    osr = dict(l.split('=', 1) for l in pathlib.Path('/etc/os-release').read_text().splitlines() if '=' in l)
    os_id = osr.get('ID', '').strip('"')
    if os_id not in ('ubuntu', 'debian'):
        die(f'目前只支持 Ubuntu / Debian，这台是 {os_id}。请在服务商后台重装为 Ubuntu 24.04 LTS 或 Debian 12/13')
    if sys.version_info < (3, 10):
        die('系统 Python 低于 3.10，证书工具无法安装；请重装为 Ubuntu 22.04+ 或 Debian 12+')
    ar = arch()
    if a.ip not in local_ipv4s() and public_ipv4() != a.ip:
        die(f'这台机器的公网 IP 不是 {a.ip}，可能连错了服务器')
    old = load(DEPLOY) if DEPLOY.exists() else {}
    if old and old['ip'] != a.ip:
        die('这台服务器已按另一个 IP 初始化过')
    mem = int(re.search(r'MemTotal:\s+(\d+)', pathlib.Path('/proc/meminfo').read_text()).group(1)) // 1024
    ssh_port = a.ssh_port or int(os.environ.get('SSH_CONNECTION', '0 0 0 22').split()[3])
    d = {'ip': a.ip, 'alias': a.alias, 'timezone': tz, 'ssh_port': ssh_port,
         'os': f"{os_id} {osr.get('VERSION_ID', '').strip(chr(34))}", 'arch': ar, 'memory_mb': mem,
         'reality_name': f'{a.alias}-Reality', 'tls_name': f'{a.alias}-TLS',
         # 证书续期后是否重启 Xray：重启最稳（断线几秒），确认 Xray 能热加载新证书后可以改成 false
         'restart_xray_on_renew': old.get('restart_xray_on_renew', True),
         'done': old.get('done', {})}
    ETC.mkdir(mode=0o700, exist_ok=True)
    write(DEPLOY, json.dumps(d, indent=2, ensure_ascii=False), 0o600)
    if not CREDS.exists():
        save_creds({'uuid_mac': str(uuid.uuid4()), 'uuid_phone': str(uuid.uuid4()),
                    'short_id': secrets.token_hex(8), 'sub_token': secrets.token_urlsafe(24)})
        say('已为这台服务器生成全新的独立凭据（不会显示在终端）')
    else:
        say('沿用这台服务器已有的凭据')
    say(f'初始化完成：{d["os"]} / {ar} / {mem} MB / SSH 端口 {ssh_port} / 时区 {tz}')


# ---------------------------------------------------------------- base
SSHD_DROPIN = """# my-vps：只允许密钥登录。文件名以 01 开头，保证先于云镜像自带的 50-cloud-init.conf 生效
# （sshd 对每个参数只认第一次出现的值）。
PermitRootLogin prohibit-password
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
UseDNS no
"""

SYSCTL = """net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
net.ipv4.tcp_mtu_probing=1
net.ipv4.tcp_slow_start_after_idle=0
net.core.rmem_max=16777216
net.core.wmem_max=16777216
"""


def cmd_base(a):
    d = deploy()
    install_tool()
    say('时区与时间同步')
    run(['timedatectl', 'set-timezone', d['timezone']])
    run(['timedatectl', 'set-ntp', 'true'], check=False)

    say('安装系统依赖（apt）')
    env = dict(os.environ, DEBIAN_FRONTEND='noninteractive')
    run(['apt-get', 'update', '-q'], env=env, timeout=900)
    run(['apt-get', 'install', '-y', '-q', 'curl', 'ca-certificates', 'nginx', 'python3-venv', 'python3-yaml',
         'ufw', 'openssl', 'tar', 'iproute2'], env=env, timeout=1800)
    ensure_user('xray')

    say('网络调优（BBR + fq）')
    run(['modprobe', 'tcp_bbr'], check=False)
    write('/etc/sysctl.d/99-my-vps.conf', SYSCTL)
    run(['sysctl', '-p', '/etc/sysctl.d/99-my-vps.conf'], check=False)

    say('防火墙（UFW）：只开放 SSH、80、443、2443、2096')
    run(['ufw', 'allow', f"{d['ssh_port']}/tcp"])
    for p in ('http', 'reality', 'tls', 'sub'):
        run(['ufw', 'allow', f'{PORT[p]}/tcp'])
    run(['ufw', 'default', 'deny', 'incoming'])
    run(['ufw', 'default', 'allow', 'outgoing'])
    run(['ufw', '--force', 'enable'])

    say('SSH：关闭密码登录，只保留密钥')
    keys = pathlib.Path('/root/.ssh/authorized_keys')
    if not keys.exists() or not keys.read_text().strip():
        die('root 没有可用的 authorized_keys，关闭密码登录会把你锁在外面。请先用 local/connect.sh 完成密钥登录')
    main = pathlib.Path('/etc/ssh/sshd_config')
    text = main.read_text()
    if not re.search(r'^\s*Include\s+/etc/ssh/sshd_config\.d/\*\.conf', text, re.M):
        write(main, 'Include /etc/ssh/sshd_config.d/*.conf\n' + text, 0o644)
    write('/etc/ssh/sshd_config.d/01-my-vps.conf', SSHD_DROPIN, 0o644)
    run(['sshd', '-t'])
    eff = run(['sshd', '-T'], quiet=True).stdout.lower()
    if 'passwordauthentication no' not in eff or 'kbdinteractiveauthentication no' not in eff:
        die('sshd 生效配置仍允许密码登录，请检查 /etc/ssh/sshd_config.d/ 下的其他文件')
    for svc in ('ssh', 'sshd'):
        if subprocess.run(['systemctl', 'reload', svc], capture_output=True).returncode == 0:
            break
    mark('base')
    say('base 完成')


# ---------------------------------------------------------------- cert + nginx
def cert_paths(ip):
    live = pathlib.Path('/etc/letsencrypt/live') / ip
    return live / 'fullchain.pem', live / 'privkey.pem'


def cert_ok(ip, seconds=86400):
    full, _ = cert_paths(ip)
    if not full.exists():
        return False
    ok_ip = subprocess.run(['openssl', 'x509', '-in', str(full), '-noout', '-checkip', ip], capture_output=True).returncode == 0
    ok_time = subprocess.run(['openssl', 'x509', '-in', str(full), '-noout', '-checkend', str(seconds)], capture_output=True).returncode == 0
    return ok_ip and ok_time


def cert_days_left(ip):
    full, _ = cert_paths(ip)
    out = run(['openssl', 'x509', '-in', str(full), '-noout', '-enddate'], check=False, quiet=True).stdout.strip()
    m = re.match(r'notAfter=(.+)', out)
    if not m:
        return None
    end = datetime.datetime.strptime(m.group(1).replace('  ', ' '), '%b %d %H:%M:%S %Y %Z').replace(tzinfo=datetime.timezone.utc)
    return (end - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 86400


def sync_certs(d):
    """把 Let's Encrypt 的证书复制给 Xray 用（Xray 以普通用户运行，读不了 /etc/letsencrypt）。"""
    full, key = cert_paths(d['ip'])
    XRAY_ETC.mkdir(parents=True, exist_ok=True)
    XRAY_CERTS.mkdir(parents=True, exist_ok=True)
    for p in (XRAY_ETC, XRAY_CERTS):
        shutil.chown(p, 'root', 'xray')
        p.chmod(0o750)
    for src, name, mode in ((full, 'fullchain.pem', 0o644), (key, 'privkey.pem', 0o640)):
        write(XRAY_CERTS / name, pathlib.Path(src).read_bytes(), mode, owner=('root', 'xray'))


def nginx_reload():
    run(['nginx', '-t'])
    if active('nginx'):
        systemctl('reload', 'nginx')
    else:
        systemctl('enable', '--now', 'nginx')


def nginx_site(d, c):
    ip = d['ip']
    full, key = cert_paths(ip)
    tls = f"""    ssl_certificate {full};
    ssl_certificate_key {key};
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log off;"""
    return f"""# 由 my-vps 生成，不要手改（改仓库里的模板，重跑 sub 或 cert）
# Reality 回落目标：未通过 Reality 认证的连接，看到的是本机一个证书完全正常的 HTTPS 站点
server {{
    listen 127.0.0.1:{PORT['fallback']} ssl;
    server_name {ip};
{tls}
    location / {{ return 404; }}
}}
# 订阅与规则镜像入口。订阅文件在随机路径下；规则镜像是公开的上游数据
server {{
    listen {PORT['sub']} ssl;
    server_name {ip};
{tls}
    location ^~ /rules/ {{ alias {MIRROR}/; autoindex off; default_type application/octet-stream; limit_except GET {{ deny all; }} }}
    location ^~ /s/{c['sub_token']}/ {{ alias {SUBDIR}/; autoindex off; default_type text/plain; add_header Cache-Control "no-store" always; limit_except GET {{ deny all; }} }}
    location / {{ return 404; }}
}}
"""


def write_nginx(d, c):
    write('/etc/nginx/conf.d/my-vps.conf', 'server_tokens off;\n')
    write('/etc/nginx/sites-available/my-vps', nginx_site(d, c))
    link = pathlib.Path('/etc/nginx/sites-enabled/my-vps')
    if not link.exists():
        link.symlink_to('/etc/nginx/sites-available/my-vps')
    MIRROR.mkdir(parents=True, exist_ok=True)
    SUBDIR.mkdir(parents=True, exist_ok=True)
    for p in (VAR, MIRROR, SUBDIR):
        p.chmod(0o755)
    nginx_reload()


def cmd_cert(a):
    d, c = deploy(), creds()
    ip = d['ip']
    install_tool()
    say('Nginx：80 端口只用于证书校验')
    pathlib.Path('/var/www/acme').mkdir(parents=True, exist_ok=True)
    pathlib.Path('/etc/nginx/sites-enabled/default').unlink(missing_ok=True)
    write('/etc/nginx/sites-available/my-vps-acme', f"""server {{
    listen 80 default_server;
    server_name {ip};
    access_log off;
    location ^~ /.well-known/acme-challenge/ {{ root /var/www/acme; }}
    location / {{ return 404; }}
}}
""")
    link = pathlib.Path('/etc/nginx/sites-enabled/my-vps-acme')
    if not link.exists():
        link.symlink_to('/etc/nginx/sites-available/my-vps-acme')
    nginx_reload()

    say('Certbot 5.x（独立虚拟环境，不用系统自带的旧版）')
    if not (CERTBOT / 'bin/certbot').exists():
        run([sys.executable, '-m', 'venv', str(CERTBOT)])
        run([str(CERTBOT / 'bin/pip'), 'install', '-q', '--upgrade', 'pip'], timeout=900)
        run([str(CERTBOT / 'bin/pip'), 'install', '-q', 'certbot>=5.4,<6'], timeout=900)
    ver = run([str(CERTBOT / 'bin/certbot'), '--version'], quiet=True).stdout.strip()

    # 续期成功后的钩子：同步证书给 Xray → 重载 Nginx → 按配置重启 Xray
    write('/etc/letsencrypt/renewal-hooks/deploy/20-my-vps', f'#!/bin/sh\nset -eu\nexec {TOOL_LINK} cert-hook\n', 0o755)

    if not cert_ok(ip):
        say(f"申请 Let's Encrypt IP 证书（{ver}，shortlived）")
        p = run([str(CERTBOT / 'bin/certbot'), 'certonly', '--non-interactive', '--agree-tos',
                 '--register-unsafely-without-email', '--webroot', '-w', '/var/www/acme',
                 '--ip-address', ip, '--cert-name', ip, '--preferred-profile', 'shortlived',
                 '--key-type', 'ecdsa', '--preferred-challenges', 'http'], check=False)
        if p.returncode or not cert_ok(ip, 3600):
            tail = '\n'.join((p.stderr or p.stdout).strip().splitlines()[-8:])
            die('IP 证书申请失败（不会改用自签名证书继续）。常见原因：服务商安全组没放行 TCP 80。\n' + tail)
    else:
        say('IP 证书已存在且有效')

    unit('my-vps-cert-renew.service', f"""[Unit]
Description=Renew the trusted IP certificate
Wants=network-online.target
After=network-online.target nginx.service
[Service]
Type=oneshot
ExecStart={CERTBOT}/bin/certbot -q renew --no-random-sleep-on-renew
""")
    unit('my-vps-cert-renew.timer', """[Unit]
Description=Check IP certificate renewal every six hours
[Timer]
OnCalendar=*-*-* 00,06,12,18:00:00 UTC
RandomizedDelaySec=600
Persistent=true
[Install]
WantedBy=timers.target
""")
    systemctl('daemon-reload')
    systemctl('enable', '--now', 'my-vps-cert-renew.timer')
    sync_certs(d)
    write_nginx(d, c)
    mark('cert', certbot=ver)
    say('cert 完成')


def cmd_cert_hook(a):
    """certbot 续期成功后调用（也可手动运行）。--dry 只同步证书并检查 Nginx 配置，不重载、不重启。"""
    d = deploy()
    sync_certs(d)
    run(['nginx', '-t'])
    if a.dry:
        return say('cert-hook 自检通过（dry）')
    systemctl('reload', 'nginx', check=False)
    if d.get('restart_xray_on_renew', True):
        systemctl('try-restart', 'xray', check=False)
    say('证书已更新：Nginx 已重载' + ('，Xray 已重启' if d.get('restart_xray_on_renew', True) else '（Xray 由自己热加载新证书）'))


# ---------------------------------------------------------------- xray
def install_xray():
    ar = arch()
    asset, digest = XRAY_ASSET[ar]
    if XRAY_BIN.exists():
        first = (run([str(XRAY_BIN), 'version'], check=False, quiet=True).stdout.splitlines() or [''])[0]
        if XRAY_VERSION.lstrip('v') in first:
            return
    with tempfile.TemporaryDirectory(prefix='my-vps-xray-') as td:
        td = pathlib.Path(td)
        say(f'下载 Xray {XRAY_VERSION}（SHA-256 校验）')
        download(f'https://github.com/XTLS/Xray-core/releases/download/{XRAY_VERSION}/{asset}', td / asset)
        if sha256_file(td / asset) != digest:
            die('Xray 安装包校验失败')
        XRAY_ASSETS.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(td / asset) as z:
            names = set(z.namelist())
            if 'xray' not in names:
                die('Xray 安装包里找不到主程序')
            write(XRAY_BIN, z.read('xray'), 0o755)
            for dat in ('geoip.dat', 'geosite.dat'):
                if dat in names:
                    write(XRAY_ASSETS / dat, z.read(dat), 0o644)
    write(ETC / 'xray-pin.json', json.dumps({
        'version': XRAY_VERSION, 'sha256': sha256_file(XRAY_BIN),
        'reason': 'Xray 26.9.x rejects ClientHello without ML-KEM (Shadowrocket); 26.7.28 verified with Shadowrocket and Mihomo'},
        indent=2), 0o644)


def xray_env():
    return dict(os.environ, XRAY_LOCATION_ASSET=str(XRAY_ASSETS))


def reality_keys():
    out = run([str(XRAY_BIN), 'x25519'], quiet=True, env=xray_env()).stdout
    priv = re.search(r'Private\s*key:\s*(\S+)', out, re.I)
    pub = re.search(r'(?:Public\s*key|Password(?:\s*\(PublicKey\))?):\s*(\S+)', out, re.I)
    if not priv or not pub:
        die('无法解析 xray x25519 的输出')
    return priv.group(1), pub.group(1)


def build_xray_config(d, c):
    tpl = json.loads((TEMPLATES / 'xray.json').read_text())
    mac = {'id': c['uuid_mac'], 'email': 'mac'}
    phone = {'id': c['uuid_phone'], 'email': 'iphone'}
    return fill(tpl, {
        'IP': d['ip'], 'PORT_REALITY': PORT['reality'], 'PORT_TLS': PORT['tls'], 'PORT_FALLBACK': PORT['fallback'],
        # Mac（Clash）身份在 Reality 上带 vision 流控；iPhone（Shadowrocket）身份不带；TLS 入口都不带 flow
        'CLIENTS_REALITY': [dict(mac, flow='xtls-rprx-vision'), phone],
        'CLIENTS_TLS': [mac, phone],
        'REALITY_PRIVATE_KEY': c['reality_private'], 'REALITY_SHORT_ID': c['short_id'],
        'CERT_FILE': str(XRAY_CERTS / 'fullchain.pem'), 'KEY_FILE': str(XRAY_CERTS / 'privkey.pem')})


def xray_layout_problem(conf, d, c):
    """检查 Xray 配置的结构：两个入口、两种身份、flow、空 SNI，以及 IPv4 出站的每一层。返回 None 或问题描述。"""
    ib = {i.get('port'): i for i in conf.get('inbounds', [])}
    if set(ib) != {PORT['reality'], PORT['tls']}:
        return f'入口应当只有 {PORT["reality"]} 和 {PORT["tls"]}，实际是 {sorted(ib)}'
    want = {PORT['reality']: {'mac': 'xtls-rprx-vision', 'iphone': ''}, PORT['tls']: {'mac': '', 'iphone': ''}}
    for port, flows in want.items():
        got = {x.get('email'): x.get('flow', '') for x in ib[port]['settings'].get('clients', [])}
        if got != flows:
            return f'{port} 入口的身份或 flow 不对'
    rs = ib[PORT['reality']]['streamSettings']['realitySettings']
    if '' not in rs.get('serverNames', []) or d['ip'] not in rs.get('serverNames', []):
        return 'Reality 的 serverNames 必须同时包含服务器 IP 和空字符串（客户端不会把 IP 当 SNI 发送）'
    if rs.get('minClientVer') != '1.0.0':
        return 'Reality 没有放开客户端最低版本（Mihomo / Shadowrocket 会被拒）'
    if rs.get('target') != f'127.0.0.1:{PORT["fallback"]}':
        return 'Reality 的回落目标不是本机 Nginx'
    outs = conf.get('outbounds', [])
    if not outs or outs[0].get('tag') != 'direct-ipv4':
        return '第一个出站（默认出站）必须是 direct-ipv4'
    for o in outs:
        if o.get('protocol') != 'freedom':
            continue
        if o.get('streamSettings', {}).get('sockopt', {}).get('domainStrategy') != 'ForceIPv4':
            return f"出站 {o.get('tag')} 没有 ForceIPv4"
        rules = o.get('settings', {}).get('finalRules', [])
        if not any(r.get('action') == 'block' and '::/0' in r.get('ip', []) for r in rules):
            return f"出站 {o.get('tag')} 没有屏蔽 ::/0"
    rr = conf.get('routing', {}).get('rules', [])
    if not rr or rr[-1].get('outboundTag') != 'direct-ipv4' or rr[-1].get('network') != 'tcp,udp':
        return '路由最后一条规则必须把所有 tcp/udp 指向 direct-ipv4'
    if not any(r.get('outboundTag') == 'blocked' and 'geoip:private' in r.get('ip', []) for r in rr):
        return '路由里没有屏蔽私网地址（客户端不应能访问服务器内网）'
    return None


def xray_unit():
    unit('xray.service', f"""[Unit]
Description=Xray
After=network-online.target nginx.service
Wants=network-online.target
[Service]
User=xray
Group=xray
Environment=XRAY_LOCATION_ASSET={XRAY_ASSETS}
ExecStart={XRAY_BIN} run -config {XRAY_CONF}
Restart=on-failure
RestartSec=5s
LimitNOFILE=262144
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
""")
    systemctl('daemon-reload')


def cmd_xray(a):
    d, c = deploy(), creds()
    if not cert_ok(d['ip'], 3600):
        die('证书不可用，请先完成 cert 阶段')
    ensure_user('xray')
    install_xray()
    sync_certs(d)
    if 'reality_private' not in c:
        c['reality_private'], c['reality_public'] = reality_keys()
        save_creds(c)
        say('已生成这台服务器独立的 Reality 密钥对')
    conf = build_xray_config(d, c)
    problem = xray_layout_problem(conf, d, c)
    if problem:
        die('生成的 Xray 配置不符合预期：' + problem)
    new = XRAY_ETC / 'config.json.new'
    write(new, json.dumps(conf, indent=2), 0o640, owner=('root', 'xray'))
    t = run([str(XRAY_BIN), 'run', '-test', '-config', str(new)], check=False, env=xray_env())
    if t.returncode:
        tail = '\n'.join((t.stderr or t.stdout).strip().splitlines()[-8:])
        new.unlink(missing_ok=True)
        die('xray 拒绝了生成的配置（没有替换线上配置）：\n' + tail)
    os.replace(new, XRAY_CONF)
    xray_unit()
    systemctl('enable', 'xray')
    systemctl('restart', 'xray')
    for _ in range(20):
        listening = run(['ss', '-Hlnt'], quiet=True).stdout
        if f":{PORT['reality']} " in listening and f":{PORT['tls']} " in listening:
            break
        time.sleep(1)
    else:
        die(f'Xray 没有监听 {PORT["reality"]} / {PORT["tls"]}：journalctl -u xray -n 50')
    mark('xray', version=XRAY_VERSION)
    say('xray 完成')


# ---------------------------------------------------------------- rules: user lists
RULE_KINDS = ('DOMAIN', 'DOMAIN-SUFFIX', 'DOMAIN-KEYWORD', 'IP-CIDR', 'IP-CIDR6', 'IP-ASN')
_LABEL = r'[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?'
DOMAIN_RE = re.compile(rf'^{_LABEL}(?:\.{_LABEL})*$')


def parse_rule_text(text, where):
    """解析 proxy-always.list / direct-extra.list / direct-base.list。返回 [(类型, 值)]，写错了直接停止并指出行号。"""
    out, seen = [], set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split('#', 1)[0].strip()
        if not line:
            continue
        loc = f'{where} 第 {n} 行（{raw.strip()}）'
        parts = [p.strip() for p in line.split(',')]
        if parts[-1].lower() == 'no-resolve':
            parts.pop()
        if len(parts) == 2 and parts[1].upper() in ('PROXY', 'DIRECT', 'REJECT'):
            die(f'{loc}：不要写策略（,{parts[1]}），策略由所在文件决定')
        if len(parts) == 1:
            kind, val = 'DOMAIN-SUFFIX', parts[0]
        elif len(parts) == 2:
            kind, val = parts[0].upper(), parts[1]
        else:
            die(f'{loc}：每行只写「类型,值」，不要写策略（,PROXY / ,DIRECT），策略由所在文件决定')
        if kind not in RULE_KINDS:
            die(f'{loc}：不认识的规则类型 {kind}，可用：{", ".join(RULE_KINDS)}')
        if kind in ('DOMAIN', 'DOMAIN-SUFFIX'):
            val = val.lower()
            if kind == 'DOMAIN-SUFFIX':
                val = re.sub(r'^(\+\.|\*\.|\.)', '', val)
            if len(val) > 253 or not DOMAIN_RE.match(val):
                die(f'{loc}：不是合法的域名')
        elif kind == 'DOMAIN-KEYWORD':
            val = val.lower()
            if not re.fullmatch(r'[a-z0-9._-]+', val):
                die(f'{loc}：关键词只能包含字母、数字、点、下划线和连字符')
        elif kind in ('IP-CIDR', 'IP-CIDR6'):
            try:
                net = ipaddress.ip_network(val, strict=False)
            except ValueError:
                die(f'{loc}：不是合法的 IP 段')
            if net.version != (4 if kind == 'IP-CIDR' else 6):
                die(f'{loc}：{kind} 需要{"IPv4" if kind == "IP-CIDR" else "IPv6"}地址段')
            val = str(net)
        else:  # IP-ASN
            if not re.fullmatch(r'\d{1,10}', val):
                die(f'{loc}：ASN 只能是数字')
        if (kind, val) not in seen:
            seen.add((kind, val))
            out.append((kind, val))
    return out


def clash_rule_lines(rules, policy):
    return [f'- {k},{v},{policy}' + (',no-resolve' if k.startswith('IP-') else '') for k, v in rules]


def plain_rule_lines(rules):
    return [f'{k},{v}' + (',no-resolve' if k.startswith('IP-') else '') for k, v in rules]


# ---------------------------------------------------------------- rules: upstream mirror
def load_sources():
    src = json.loads((USER_RULES / 'sources.json').read_text())
    names, files = set(), set()
    for r in src['rules']:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', r['name']) or r['name'] in names:
            die(f"sources.json：规则集名 {r['name']} 不合法或重复")
        names.add(r['name'])
        if not re.fullmatch(r'[A-Za-z0-9._-]+', r['file']):
            die(f"sources.json：{r['name']} 的文件名不合法")
        files.add(r['file'])
        if r['behavior'] not in ('domain', 'ipcidr', 'classical') or r['policy'] not in ('DIRECT', 'PROXY'):
            die(f"sources.json：{r['name']} 的 behavior 或 policy 不合法")
        if r.get('format', 'yaml') not in ('yaml', 'mrs') or r.get('convert') not in (None, 'list', 'cidr'):
            die(f"sources.json：{r['name']} 的 format 或 convert 不合法")
        if not r['url'].startswith('https://'):
            die(f"sources.json：{r['name']} 的上游地址必须是 https")
        if r['behavior'] == 'ipcidr' and not r.get('no_resolve'):
            die(f"sources.json：IP 段规则集 {r['name']} 必须设 no_resolve:true，否则会造成 DNS 泄露")
    return src


def convert_rules(body, how):
    """ACL4SSR 的 .list / 纯 CIDR 列表 → rule-provider 的 YAML payload。"""
    lines = [l.strip() for l in body.decode('utf-8', 'replace').splitlines()]
    lines = [l for l in lines if l and not l.startswith(('#', '//', ';'))]
    if how == 'cidr':
        lines = [l for l in lines if re.fullmatch(r'[0-9a-fA-F:.]+/\d{1,3}', l)]
    elif how != 'list':
        raise RuntimeError('unknown convert ' + how)
    if not lines:
        raise RuntimeError('empty list')
    return ('payload:\n' + ''.join('  - ' + json.dumps(l, ensure_ascii=False) + '\n' for l in lines)).encode()


def fetch_one(item):
    name, url, how = item
    limit = 32 * 1024 * 1024
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=90) as r:
        body = r.read(limit + 1)
    if not 100 < len(body) <= limit:
        raise RuntimeError('unexpected size')
    if how:
        body = convert_rules(body, how)
    if name.endswith('.yaml') and b'payload' not in body[:4096]:
        raise RuntimeError('not a rule-provider payload')
    write(MIRROR / name, body, 0o644)
    return name


def refresh_rules():
    """从上游下载规则到本机镜像。某个下载失败就保留上一份，绝不会出现空规则。返回 (成功数, 失败名单, 缺失名单)。"""
    src = load_sources()
    items = [(r['file'], r['url'], r.get('convert')) for r in src['rules']]
    items += [(f, u, None) for f, u in src.get('data', {}).items()]
    MIRROR.mkdir(parents=True, exist_ok=True)
    VAR.chmod(0o755)
    MIRROR.chmod(0o755)
    ok, failed = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(fetch_one, i): i[0] for i in items}
        for f in concurrent.futures.as_completed(futs):
            try:
                ok.append(f.result())
            except Exception as e:
                failed.append(futs[f])
                print(f'WARN 保留上一份 {futs[f]}：{type(e).__name__}', flush=True)
    write(MIRROR_STATE, json.dumps({'at': time.time(), 'ok': sorted(ok), 'failed': sorted(failed)}, indent=2), 0o644)
    missing = [n for n, _, _ in items if not (MIRROR / n).exists()]
    return len(ok), sorted(failed), missing


def cmd_rules(a):
    install_tool() if HERE.parent.resolve() != REPO_DST.resolve() else None
    n, failed, missing = refresh_rules()
    say(f'规则镜像已刷新：{n} 个成功，{len(failed)} 个沿用上一份，{len(missing)} 个缺失')
    return 1 if missing else 0


def rule_problems(src):
    """每个规则集声明的 behavior 必须和镜像文件的实际格式一致，否则客户端会丢规则。"""
    bad = []
    for r in src['rules']:
        f = MIRROR / r['file']
        if not f.exists():
            bad.append(r['name'] + ' 缺文件')
            continue
        if r.get('format', 'yaml') == 'mrs':
            continue
        with open(f, 'r', encoding='utf-8', errors='replace') as fh:
            head = [next(fh, '') for _ in range(600)]
        items = [m.group(1) for l in head if (m := re.match(r"^\s*-\s*['\"]?([^'\"\n]+)", l))]
        kinds = set()
        for x in items:
            try:
                ipaddress.ip_network(x.strip(), strict=False)
                kinds.add('ipcidr')
            except ValueError:
                kinds.add('classical' if ',' in x else 'domain')
        if not kinds or kinds - {r['behavior']}:
            bad.append(f"{r['name']}（声明 {r['behavior']}，实际 {'/'.join(sorted(kinds)) or '空'}）")
    for fname in src.get('data', {}):
        if not (MIRROR / fname).exists():
            bad.append(fname + ' 缺文件')
    return bad


# ---------------------------------------------------------------- subscription rendering
def inject(text, marker, lines):
    tag = f'#@{marker}@'
    out, hit = [], False
    for ln in text.split('\n'):
        if ln.strip() == tag:
            hit = True
            out.extend(lines)
        else:
            out.append(ln)
    if not hit:
        die(f'模板里缺少插入点 {tag}')
    return '\n'.join(out)


def q(s):
    return json.dumps(str(s), ensure_ascii=False)


def clash_proxies(d, c):
    ip = d['ip']
    return [
        'proxies:',
        f"- name: {q(d['reality_name'])}", '  type: vless', f'  server: {q(ip)}', f"  port: {PORT['reality']}",
        f"  uuid: {q(c['uuid_mac'])}", '  network: tcp', '  udp: true', '  tls: true', '  flow: xtls-rprx-vision',
        f'  servername: {q(ip)}', '  client-fingerprint: chrome',
        '  reality-opts:', f"    public-key: {q(c['reality_public'])}", f"    short-id: {q(c['short_id'])}",
        f"- name: {q(d['tls_name'])}", '  type: vless', f'  server: {q(ip)}', f"  port: {PORT['tls']}",
        f"  uuid: {q(c['uuid_mac'])}", '  network: tcp', '  udp: true', '  tls: true',
        f'  servername: {q(ip)}', '  client-fingerprint: chrome', '  skip-cert-verify: false']


def render_clash(d, c, src, user_proxy, user_direct, base_direct):
    base = f"https://{d['ip']}:{PORT['sub']}"
    text = (TEMPLATES / 'clash.yaml').read_text()
    providers = ['rule-providers:']
    for r in src['rules']:
        providers += [f"  {r['name']}:", '    type: http', f"    behavior: {r['behavior']}",
                      f"    format: {r.get('format', 'yaml')}", f"    url: {base}/rules/{r['file']}",
                      f"    path: ./ruleset/my-vps-{r['file']}", '    interval: 86400', '    proxy: DIRECT']
    upstream = [f"- RULE-SET,{r['name']},{r['policy']}" + (',no-resolve' if r.get('no_resolve') else '') for r in src['rules']]
    cn_dns = [r['name'] for r in src['rules'] if r['behavior'] == 'domain' and r['policy'] == 'DIRECT']
    policy = []
    if cn_dns:
        policy = ['  nameserver-policy:']
        for n in cn_dns:
            policy += [f'    rule-set:{n}:', '    - https://dns.alidns.com/dns-query', '    - https://doh.pub/dns-query']
    text = inject(text, 'NAMESERVER_POLICY', policy)
    text = inject(text, 'PROXIES', clash_proxies(d, c))
    text = inject(text, 'RULE_PROVIDERS', providers)
    text = inject(text, 'USER_PROXY_RULES', clash_rule_lines(user_proxy, 'PROXY'))
    text = inject(text, 'USER_DIRECT_RULES', clash_rule_lines(user_direct, 'DIRECT'))
    text = inject(text, 'BASE_DIRECT_RULES', clash_rule_lines(base_direct, 'DIRECT'))
    text = inject(text, 'UPSTREAM_RULES', upstream)
    text = fill(text, {'SERVER_IP': d['ip'], 'SERVER_URL': base, 'REALITY_NAME': d['reality_name'], 'TLS_NAME': d['tls_name']})
    if '{{' in text or '#@' in text:
        die('渲染后的 Clash 配置里还有没替换的占位符')
    return text if text.endswith('\n') else text + '\n'


def clash_problems(text):
    """渲染结果的自检：能解析，分组引用都存在，规则集都已声明，策略都有效，最后一条是 MATCH。"""
    import yaml
    try:
        conf = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [f'不是合法 YAML：{e}']
    bad = []
    names = {p['name'] for p in conf.get('proxies', [])}
    groups = {g['name']: g for g in conf.get('proxy-groups', [])}
    if len(names) != 2:
        bad.append(f'节点数量应为 2，实际 {len(names)}')
    for g in groups.values():
        for p in g['proxies']:
            if p not in names and p not in groups:
                bad.append(f"分组 {g['name']} 引用了不存在的 {p}")
    providers = set(conf.get('rule-providers') or {})
    targets = {'DIRECT', 'REJECT'} | set(groups)
    rules = conf.get('rules') or []
    for r in rules:
        parts = [x.strip() for x in r.split(',')]
        pol = parts[1] if parts[0] == 'MATCH' else parts[2]
        if pol not in targets:
            bad.append(f'规则 {r} 的策略 {pol} 不存在')
        if parts[0] == 'RULE-SET' and parts[1] not in providers:
            bad.append(f'规则引用了未声明的规则集 {parts[1]}')
    if not rules or not rules[-1].startswith('MATCH,PROXY'):
        bad.append('最后一条规则必须是 MATCH,PROXY（兜底走代理）')
    for pol in (conf.get('dns', {}).get('nameserver-policy') or {}):
        if pol.startswith('rule-set:') and pol[9:] not in providers:
            bad.append(f'DNS 策略引用了未声明的规则集 {pol}')
    return bad


def vless_links(d, c):
    """Shadowrocket 订阅：两条 vless:// 链接（iPhone 身份，不带 flow）。"""
    ip = d['ip']

    def link(port, params, name):
        qs = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        return f"vless://{c['uuid_phone']}@{ip}:{port}?{qs}#{urllib.parse.quote(name)}"
    reality = {'type': 'tcp', 'encryption': 'none', 'security': 'reality', 'pbk': c['reality_public'],
               'fp': 'chrome', 'sni': ip, 'sid': c['short_id'], 'spx': '/'}
    tls = {'type': 'tcp', 'encryption': 'none', 'security': 'tls', 'fp': 'chrome', 'sni': ip, 'alpn': 'h2,http/1.1'}
    return [link(PORT['reality'], reality, d['reality_name']), link(PORT['tls'], tls, d['tls_name'])]


def sub_urls(d, c):
    base = f"https://{d['ip']}:{PORT['sub']}/s/{c['sub_token']}"
    return {k: f'{base}/{v}' for k, v in SUB_FILES.items()}


def cmd_sub(a):
    d, c = deploy(), creds()
    if 'reality_public' not in c:
        die('请先完成 xray 阶段')
    install_tool()
    say('规则镜像：从公开上游下载到本机，客户端只访问你自己的服务器')
    n, failed, missing = refresh_rules()
    if missing:
        die('规则下载不完整，缺：' + '、'.join(missing) + '。服务器暂时访问不了 GitHub 时，过几分钟重跑 sub')
    if failed:
        say('部分规则本次没下载到，沿用了上一份：' + '、'.join(failed))
    src = load_sources()
    bad = rule_problems(src)
    if bad:
        die('规则镜像与 sources.json 声明的格式不一致：' + '；'.join(bad))

    say('渲染订阅：读取 rules/proxy-always.list、rules/direct-extra.list')
    user_proxy = parse_rule_text((USER_RULES / 'proxy-always.list').read_text(encoding='utf-8'), 'proxy-always.list')
    user_direct = parse_rule_text((USER_RULES / 'direct-extra.list').read_text(encoding='utf-8'), 'direct-extra.list')
    base_direct = parse_rule_text((TEMPLATES / 'direct-base.list').read_text(encoding='utf-8'), 'direct-base.list')
    both = set(user_proxy) & set(user_direct)
    if both:
        say('提示：这些条目同时出现在两份清单里，必走代理优先：' + '、'.join(f'{k},{v}' for k, v in sorted(both)))
    clash = render_clash(d, c, src, user_proxy, user_direct, base_direct)
    bad = clash_problems(clash)
    if bad:
        die('渲染出的 Clash 配置有问题（线上订阅没有改动）：' + '；'.join(bad))

    SUBDIR.mkdir(parents=True, exist_ok=True)
    SUBDIR.chmod(0o755)
    links = '\n'.join(vless_links(d, c)) + '\n'
    write(SUBDIR / SUB_FILES['clash'], clash, 0o644)
    write(SUBDIR / SUB_FILES['shadowrocket'], base64.b64encode(links.encode()).decode() + '\n', 0o644)
    header = '# 由 my-vps 生成。Shadowrocket：配置 → 规则 → 添加 RULE-SET，类型选 RULE-SET，策略选 PROXY / DIRECT\n'
    write(SUBDIR / SUB_FILES['proxy'], header + '\n'.join(plain_rule_lines(user_proxy)) + '\n', 0o644)
    write(SUBDIR / SUB_FILES['direct'], header + '\n'.join(plain_rule_lines(user_direct)) + '\n', 0o644)
    write_nginx(d, c)

    time.sleep(1)
    res = check_subscriptions(d, c)
    if not all(res.values()):
        die('订阅发布后自检失败：' + json.dumps(res, ensure_ascii=False))
    mark('sub', proxy_rules=len(user_proxy), direct_rules=len(user_direct))
    say(f'sub 完成：必走代理 {len(user_proxy)} 条，额外直连 {len(user_direct)} 条，上游规则集 {len(src["rules"])} 个')


def check_subscriptions(d, c):
    """通过 HTTPS 取回线上订阅，和本地文件逐字比对；Shadowrocket 订阅必须解出两条 vless 链接。"""
    ip, token, res = d['ip'], c['sub_token'], {}
    try:
        st, _, body = fetch(ip, PORT['sub'], f"/s/{token}/{SUB_FILES['clash']}", {'User-Agent': 'mihomo'})
        res['clash'] = st == 200 and body == (SUBDIR / SUB_FILES['clash']).read_bytes() and not clash_problems(body.decode())
    except Exception:
        res['clash'] = False
    try:
        st, _, body = fetch(ip, PORT['sub'], f"/s/{token}/{SUB_FILES['shadowrocket']}", {'User-Agent': 'Shadowrocket'})
        text = base64.b64decode(body.strip() + b'=' * (-len(body.strip()) % 4)).decode('utf-8', 'replace')
        res['shadowrocket'] = st == 200 and text.count('vless://') == 2
    except Exception:
        res['shadowrocket'] = False
    try:
        st, _, _ = fetch(ip, PORT['sub'], '/s/not-the-token/' + SUB_FILES['clash'])
        res['wrong_token_404'] = st == 404
    except Exception:
        res['wrong_token_404'] = False
    return res


# ---------------------------------------------------------------- maintenance
def cmd_maint(a):
    install_tool()
    unit('my-vps-rules.service', f"""[Unit]
Description=Refresh local rule mirror
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
UMask=0022
ExecStart={TOOL_LINK} rules
""")
    unit('my-vps-rules.timer', """[Unit]
Description=Daily rule mirror refresh
[Timer]
OnCalendar=daily
RandomizedDelaySec=1800
Persistent=true
[Install]
WantedBy=timers.target
""")
    unit('my-vps-backup.service', f"""[Unit]
Description=Daily configuration backup
[Service]
Type=oneshot
UMask=0077
ExecStart={TOOL_LINK} backup
""")
    unit('my-vps-backup.timer', """[Unit]
Description=Daily configuration backup
[Timer]
OnCalendar=*-*-* 03:15:00
RandomizedDelaySec=15m
Persistent=true
[Install]
WantedBy=timers.target
""")
    systemctl('daemon-reload')
    for t in ('my-vps-rules.timer', 'my-vps-backup.timer'):
        systemctl('enable', '--now', t)
    cmd_backup(a)
    mark('maint')
    say('maint 完成')


BACKUP_PATHS = ['etc/my-vps', 'etc/xray', 'etc/nginx/sites-available', 'etc/nginx/conf.d', 'etc/letsencrypt',
                'etc/ssh/sshd_config.d', 'etc/sysctl.d/99-my-vps.conf', 'etc/ufw', 'etc/systemd/system',
                'var/lib/my-vps/sub', 'var/lib/my-vps/rules-state.json']


def cmd_backup(a):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    BACKUPS.chmod(0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    dest = BACKUPS / f'config-{stamp}.tar.gz'
    old = os.umask(0o077)
    try:
        with tarfile.open(dest, 'w:gz') as t:
            for rel in BACKUP_PATHS:
                if pathlib.Path('/' + rel).exists():
                    t.add('/' + rel, arcname=rel)
    finally:
        os.umask(old)
    dest.chmod(0o600)
    for p in sorted(BACKUPS.glob('config-*.tar.gz'))[:-7]:
        p.unlink()
    say(f'备份完成：{dest}（保留最近 7 份，仅 root 可读，里面有密钥）')


# ---------------------------------------------------------------- verify
def served_cert_sha(host, port, server_name):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=8) as s:
        with ctx.wrap_socket(s, server_hostname=server_name) as t:
            return hashlib.sha256(t.getpeercert(binary_form=True)).hexdigest()


def disk_cert_sha(ip):
    full, _ = cert_paths(ip)
    pem = re.search(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', full.read_text(), re.S).group(0)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def tls_trusted(ip, port):
    """证书受系统信任且包含这个 IP。先连公网 IP，连不上再连回环（证书主机名仍按 IP 校验）。"""
    for host in (ip, '127.0.0.1'):
        try:
            served_cert_sha(host, port, ip)
            return True
        except ssl.SSLError:
            return False
        except OSError:
            continue
    return False


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(('127.0.0.1', 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


def e2e_client_config(d, c, ports, flat):
    """用 Xray 自己当客户端，经本机回环连到 443 / 2443，模拟 Mac 和 iPhone 两种身份。"""
    paths = [('reality', c['uuid_mac'], 'xtls-rprx-vision'), ('reality', c['uuid_phone'], ''),
             ('tls', c['uuid_mac'], ''), ('tls', c['uuid_phone'], '')]
    inbounds, outbounds, rules = [], [], []
    for i, ((kind, uid, flow), port) in enumerate(zip(paths, ports)):
        user = {'id': uid, 'encryption': 'none'}
        if flow:
            user['flow'] = flow
        settings = dict(user, address='127.0.0.1', port=PORT[kind]) if flat else \
            {'vnext': [{'address': '127.0.0.1', 'port': PORT[kind], 'users': [user]}]}
        if kind == 'reality':
            stream = {'network': 'tcp', 'security': 'reality', 'realitySettings': {
                'serverName': d['ip'], 'fingerprint': 'chrome', 'publicKey': c['reality_public'],
                'shortId': c['short_id'], 'spiderX': '/'}}
        else:
            stream = {'network': 'tcp', 'security': 'tls', 'tlsSettings': {
                'serverName': d['ip'], 'fingerprint': 'chrome', 'alpn': ['h2', 'http/1.1']}}
        inbounds.append({'tag': f'in-{i}', 'listen': '127.0.0.1', 'port': port, 'protocol': 'socks', 'settings': {'udp': False}})
        outbounds.append({'tag': f'out-{i}', 'protocol': 'vless', 'settings': settings, 'streamSettings': stream})
        rules.append({'type': 'field', 'inboundTag': [f'in-{i}'], 'outboundTag': f'out-{i}'})
    return {'log': {'loglevel': 'warning'}, 'inbounds': inbounds, 'outbounds': outbounds, 'routing': {'rules': rules}}, \
        ['Reality + vision（Mac 身份）', 'Reality（iPhone 身份）', 'TLS（Mac 身份）', 'TLS（iPhone 身份）']


def curl_via(port, url, timeout=15):
    return run(['curl', '-sS', '-m', str(timeout), '-A', UA, '-x', f'socks5h://127.0.0.1:{port}', url], check=False, quiet=True)


def e2e_checks(d, c):
    """端到端实测：四条路径（两个节点 × 两种身份）都要能代理上网，出口是服务器的 IPv4，IPv6 目标必须连不上。"""
    rows = []
    ports = free_ports(4)
    with tempfile.TemporaryDirectory(prefix='my-vps-e2e-') as td:
        cfg_path = pathlib.Path(td) / 'client.json'
        for flat in (False, True):      # Xray 新旧版本的 vless 出站写法不同，哪个能过 -test 就用哪个
            cfg, labels = e2e_client_config(d, c, ports, flat)
            cfg_path.write_text(json.dumps(cfg))
            if run([str(XRAY_BIN), 'run', '-test', '-config', str(cfg_path)], check=False, quiet=True, env=xray_env()).returncode == 0:
                break
        else:
            return [('端到端：测试用的客户端配置', False, 'xray 拒绝了配置，请看 xray run -test 的输出')]
        proc = subprocess.Popen([str(XRAY_BIN), 'run', '-config', str(cfg_path)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, env=xray_env())
        try:
            for _ in range(40):
                try:
                    with socket.create_connection(('127.0.0.1', ports[-1]), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.25)
            for label, port in zip(labels, ports):
                out = ''
                for url in ('https://api64.ipify.org', 'https://ifconfig.me/ip', 'https://icanhazip.com'):
                    p = curl_via(port, url)
                    out = p.stdout.strip()
                    if p.returncode == 0 and out:
                        break
                if out == d['ip']:
                    rows.append((f'端到端 {label}：出口是服务器的 IPv4', True, ''))
                elif ':' in out:
                    rows.append((f'端到端 {label}：出口是服务器的 IPv4', False, f'出口是 IPv6（{out}），ForceIPv4 没生效'))
                else:
                    rows.append((f'端到端 {label}：出口是服务器的 IPv4', False, f'出口是 {out or "（没有响应）"}，不是 {d["ip"]}'))
                control = curl_via(port, 'https://1.1.1.1/', 10).returncode == 0
                v6 = curl_via(port, 'https://[2606:4700:4700::1111]/', 8).returncode != 0
                rows.append((f'端到端 {label}：IPv6 目标必须连不上', control and v6,
                             '' if control else '对照组（IPv4 目标）也不通，无法判断' if not v6 or not control else ''))
                if control and not v6:
                    rows[-1] = (rows[-1][0], False, '通过代理访问到了 IPv6 目标，::/0 没有被屏蔽')
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    return rows


def cmd_verify(a):
    d, c = deploy(), creds()
    ip, rows = d['ip'], []

    def check(name, ok, hint=''):
        rows.append((name, bool(ok), hint))

    for u in ('xray', 'nginx'):
        check(f'服务 {u}', active(u))
    for t in ('my-vps-cert-renew.timer', 'my-vps-rules.timer', 'my-vps-backup.timer'):
        check(f'定时器 {t}', active(t))
    days = cert_days_left(ip)
    check('IP 证书有效（含本机 IP，剩余超过 1 天）' + (f'：还剩 {days:.1f} 天' if days is not None else ''), cert_ok(ip),
          '续期不会提前发出邮件通知；看 journalctl -u my-vps-cert-renew，通常是 80 端口被安全组拦了')
    listening = run(['ss', '-Hlnt'], quiet=True).stdout
    for p in ('http', 'reality', 'tls', 'sub'):
        check(f'端口 {PORT[p]} 在监听', f':{PORT[p]} ' in listening)
    check(f'回落站点 127.0.0.1:{PORT["fallback"]} 在监听', f'127.0.0.1:{PORT["fallback"]} ' in listening)
    for p in ('reality', 'tls', 'sub'):
        check(f'{PORT[p]} 的 TLS 证书受系统信任（Reality 端口应当回落到正常站点）', tls_trusted(ip, PORT[p]))

    res = check_subscriptions(d, c)
    check('Clash 订阅可取回，且与本地渲染结果一致', res['clash'])
    check('Shadowrocket 订阅可取回（两条 vless 链接）', res['shadowrocket'])
    check('错误的订阅路径返回 404', res['wrong_token_404'])
    src = load_sources()
    bad = rule_problems(src)
    check('规则镜像完整且格式匹配', not bad, '；'.join(bad))

    try:
        conf = json.loads(XRAY_CONF.read_text())
        problem = xray_layout_problem(conf, d, c)
    except (OSError, ValueError):
        problem = '读不到 /etc/xray/config.json'
    check('Xray 配置结构（两种身份、flow、空 SNI、IPv4 出站每一层）', not problem, problem or '')
    first = (run([str(XRAY_BIN), 'version'], check=False, quiet=True, env=xray_env()).stdout.splitlines() or [''])[0]
    check(f'Xray 内核固定在 {XRAY_VERSION}', XRAY_VERSION.lstrip('v') in first)
    t = run([str(XRAY_BIN), 'run', '-test', '-config', str(XRAY_CONF)], check=False, quiet=True, env=xray_env())
    check('xray run -test 通过', t.returncode == 0, (t.stderr or t.stdout).strip()[-200:])

    eff = run(['sshd', '-T'], quiet=True).stdout.lower()
    check('SSH 已关闭密码登录', 'passwordauthentication no' in eff and 'kbdinteractiveauthentication no' in eff)
    check('SSH root 只能用密钥', re.search(r'permitrootlogin (prohibit-password|without-password)', eff))
    check('UFW 防火墙已启用', 'Status: active' in run(['ufw', 'status'], quiet=True).stdout)
    tz = run(['timedatectl', 'show', '--property=Timezone', '--value'], quiet=True).stdout.strip()
    check(f"时区为 {d['timezone']}", tz == d['timezone'])
    check('至少有一份配置备份', any(BACKUPS.glob('config-*.tar.gz')))

    rows += e2e_checks(d, c)

    if a.full:
        # 没有终端时 certbot 会随机睡眠最多 8 分钟，要加 --no-random-sleep-on-renew
        try:
            p = run([str(CERTBOT / 'bin/certbot'), 'renew', '--dry-run', '--no-random-sleep-on-renew', '--cert-name', ip],
                    check=False, timeout=300)
            ok = p.returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        check('证书续期演练（certbot renew --dry-run）', ok)
        p = run([str(TOOL_LINK), 'cert-hook', '--dry'], check=False, quiet=True)
        check('续期钩子自检（同步证书、nginx -t）', p.returncode == 0, (p.stderr or p.stdout).strip()[-200:])
        try:
            same = disk_cert_sha(ip) == served_cert_sha('127.0.0.1', PORT['tls'], ip) == served_cert_sha('127.0.0.1', PORT['sub'], ip)
        except Exception:
            same = False
        check('2443（Xray）和 2096（Nginx）正在使用磁盘上最新的证书', same,
              '续期后 Xray 没换上新证书：把 /etc/my-vps/deploy.json 里的 restart_xray_on_renew 设为 true')

    for name, ok, hint in rows:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  → ' + hint if hint and not ok else ''}")
    failed = [r for r in rows if not r[1]]
    write(ETC / 'last-verify.json', json.dumps({'at': time.time(), 'failed': [r[0] for r in failed], 'total': len(rows)},
                                              ensure_ascii=False, indent=2), 0o600)
    print(f'\n验收：{len(rows) - len(failed)}/{len(rows)} 通过')
    if not failed:
        say('服务器端全部通过。出发前还要在 Mac 和 iPhone 上各实测一遍：local/check-mac.sh')
    return 1 if failed else 0


# ---------------------------------------------------------------- export
def cmd_export(a):
    if sys.stdout.isatty() and not a.force:
        die('export 会输出订阅地址，请重定向到本机文件，例如：ssh 名称 "my-vps export" > 登录信息.md')
    d, c = deploy(), creds()
    u = sub_urls(d, c)
    print(f"""# my-vps · {d['alias']}

> 这份文件含订阅地址，等同于密码：不要发给别人，不要提交到 Git。

| 项目 | 内容 |
| --- | --- |
| SSH | `ssh {d['alias']}` |
| 服务器 IP | `{d['ip']}` |
| 时区 | `{d['timezone']}` |

## 订阅

| 用在 | 地址 |
| --- | --- |
| Mac · Clash Verge Rev | `{u['clash']}` |
| iPhone · Shadowrocket | `{u['shadowrocket']}` |
| iPhone · 必走代理清单（手机手动加规则时用） | `{u['proxy']}` |

## 节点

- `{d['reality_name']}`：Reality 主力节点（TCP {PORT['reality']}）
- `{d['tls_name']}`：VLESS + TLS 备用节点（TCP {PORT['tls']}）

## 日常

- 改规则：编辑仓库里的 `rules/proxy-always.list` / `rules/direct-extra.list`，运行 `local/remote.sh {d['alias']} sync`，客户端更新订阅即可。
- 出发前和到达新网络后：`local/check-mac.sh {d['alias']}`。
""")
    return 0


# ---------------------------------------------------------------- main
PHASES = ['base', 'cert', 'xray', 'sub', 'maint']


def main():
    ap = argparse.ArgumentParser(description='my-vps 服务器端部署工具')
    sp = ap.add_subparsers(dest='cmd', required=True)
    i = sp.add_parser('init')
    i.add_argument('--ip', required=True)
    i.add_argument('--alias', default='vps', help='节点名前缀，也是 ssh 名称（默认 vps）')
    i.add_argument('--timezone', help='时区；不填沿用服务器当前时区')
    i.add_argument('--ssh-port', type=int)
    for name in PHASES + ['all', 'backup', 'rules']:
        sp.add_parser(name)
    v = sp.add_parser('verify')
    v.add_argument('--full', action='store_true', help='额外做证书续期演练和证书一致性检查')
    h = sp.add_parser('cert-hook')
    h.add_argument('--dry', action='store_true')
    e = sp.add_parser('export')
    e.add_argument('--force', action='store_true')
    a = ap.parse_args()
    if os.geteuid() != 0:
        die('需要 root 权限运行')
    os.umask(0o022)
    if a.cmd == 'init':
        return cmd_init(a)
    if a.cmd == 'all':
        for ph in PHASES:
            globals()['cmd_' + ph](a)
        a.full = True
        return cmd_verify(a)
    return globals()['cmd_' + a.cmd.replace('-', '_')](a) or 0


if __name__ == '__main__':
    sys.exit(main())
