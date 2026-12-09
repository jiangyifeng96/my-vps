"""Optional VPS resolver preference. Called locally on the VPS, also via ssh stdin."""
import argparse
import fcntl
import glob
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

RESOLV = Path('/etc/resolv.conf')
DROPIN = Path('/etc/systemd/resolved.conf.d/90-my-vps-dns.conf')
INTERFACES = Path('/etc/network/interfaces')
STATE = Path('/etc/my-vps/dns-priority.json')
SERVERS = ['1.1.1.1', '8.8.8.8']
FONTS = 'https://fonts.googleapis.com/css2?family=Roboto'


def command(*args):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=30,
                          env={**os.environ, 'LC_ALL': 'C', 'SYSTEMD_COLORS': '0'}).stdout


def active(service):
    return subprocess.run(['systemctl', 'is-active', '--quiet', service]).returncode == 0


def backend():
    if RESOLV.resolve() in (Path('/run/systemd/resolve/stub-resolv.conf'),
                            Path('/usr/lib/systemd/resolv.conf'),
                            Path('/run/systemd/resolve/resolv.conf')):
        if active('systemd-resolved'):
            return 'resolved'
        raise ValueError('resolv.conf 指向 systemd-resolved，但该服务未运行')
    if RESOLV.is_symlink() or not RESOLV.is_file():
        raise ValueError('resolv.conf 由其他工具管理或缺失，请在该工具中选择 DNS')
    text = RESOLV.read_text()
    if (active('NetworkManager') or active('systemd-resolved') or
            re.search(r'(?im)^#.*(?:generated|managed|resolvconf|dhclient|dhcpcd|cloud-init)', text)):
        raise ValueError('检测到托管的 resolv.conf，请在网络管理器中设置 DNS')
    return 'static'


def servers(text):
    return re.findall(r'(?m)^[ \t]*nameserver[ \t]+([^#;\s]+)', text)


def display():
    print('resolv.conf：' + (' → '.join(servers(RESOLV.read_text())) or '无 nameserver'), flush=True)
    mode = backend()
    if mode == 'resolved':
        print(command('resolvectl', 'dns').strip())
    print('建议顺序：' + ' → '.join(SERVERS))
    return mode


def static_resolver(text):
    if servers(text) == SERVERS and not re.search(r'(?m)^\s*options[^#;\n]*\brotate\b', text):
        return text
    lines = []
    for line in text.splitlines(keepends=True):
        if re.match(r'\s*nameserver\s', line):
            continue
        if re.match(r'\s*options\s', line):
            line = re.sub(r'[ \t]+rotate(?=\s|$)', '', line)
        lines.append(line)
    return ''.join(f'nameserver {ip}\n' for ip in SERVERS) + ''.join(lines)


def interface_files():
    pending = [INTERFACES]
    visited = set()
    while pending:
        file = pending.pop()
        if file in visited or not file.is_file():
            continue
        visited.add(file)
        text = file.read_text()
        yield file, text
        for line in text.splitlines():
            fields = line.split('#', 1)[0].split()
            if not fields or fields[0] not in ('source', 'source-directory'):
                continue
            for pattern in fields[1:]:
                for name in glob.glob(str(file.parent / pattern)):
                    path = Path(name)
                    if fields[0] == 'source-directory' and path.is_dir():
                        pending.extend(f for f in path.iterdir() if re.fullmatch(r'[a-zA-Z0-9_-]+', f.name))
                    elif fields[0] == 'source':
                        pending.append(path)


def interface_changes():
    """Keep a static ifupdown stanza consistent without restarting the interface."""
    updates = {}
    if not INTERFACES.is_file():
        return updates
    routes = json.loads(command('ip', '-j', '-4', 'route', 'show', 'default'))
    devices = {route['dev'] for route in routes if 'dev' in route}
    for file, text in interface_files():
        lines = text.splitlines(keepends=True)
        selected = False
        for i, line in enumerate(lines):
            fields = line.split('#', 1)[0].split()
            if not fields:
                continue
            if fields[0] == 'iface':
                selected = len(fields) >= 4 and fields[1] in devices and fields[2] == 'inet'
                if selected and fields[3] != 'static':
                    raise ValueError('默认网卡使用动态配置，请在 DHCP/网络管理器中设置 DNS')
            elif fields[0] in ('auto', 'allow-hotplug', 'mapping', 'source', 'source-directory'):
                selected = False
            elif selected and fields[0] == 'dns-nameservers':
                lines[i] = re.sub(r'(dns-nameservers\s+)[^#\r\n]+',
                                  lambda m: m[1] + ' '.join(SERVERS) + (' ' if '#' in line else ''), line)
        updated = ''.join(lines)
        if updated != text:
            if file.is_symlink():
                raise ValueError(f'请在网卡配置的管理工具中更新 {file}')
            if 'cloud-init' in text.lower() and not cloud_network_disabled():
                raise ValueError(f'{file} 由 cloud-init 生成，请先在其网络配置中设置 DNS')
            updates[file] = updated
    return updates


def cloud_network_disabled():
    import yaml  # Installed by the my-vps base stage.
    cfg = Path('/etc/cloud/cloud.cfg')
    disabled = False
    for path in [cfg, *sorted(cfg.with_name('cloud.cfg.d').glob('*.cfg'))]:
        if path.is_file():
            data = yaml.safe_load(path.read_text()) or {}
            if isinstance(data, dict) and isinstance(data.get('network'), dict):
                disabled = data['network'].get('config') == 'disabled'
    return disabled


def resolved_configured():
    dns = command('resolvectl', 'dns')
    global_dns = re.search(r'^Global:[ \t]*([^\n]*)', dns, re.M)
    domains = command('resolvectl', 'domain')
    return (global_dns and global_dns[1].split() == SERVERS and
            re.search(r'^Global:[^\n]*[ \t]~\.(?:\s|$)', domains, re.M) and
            not any(line.startswith('Link ') and '~.' in line.split() for line in domains.splitlines()))


def desired(mode):
    if mode == 'resolved':
        # Clear earlier global DNS entries; ~. routes ordinary lookups to this scope.
        domains = command('resolvectl', 'domain')
        if any(line.startswith('Link ') and '~.' in line.split() for line in domains.splitlines()):
            raise ValueError('有网卡已经接管默认 DNS 路由（~.），请先在该网卡的管理器中处理')
        if resolved_configured():
            return {}
        return {DROPIN: '[Resolve]\nDNS=\nDNS=' + ' '.join(SERVERS) + '\nDomains=~.\n'}
    return {**interface_changes(), RESOLV: static_resolver(RESOLV.read_text())}


def write_file(path, data, mode, uid, gid):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(data)
            os.fchown(out.fileno(), uid, gid)
            os.fchmod(out.fileno(), mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def snapshot(updates, mode):
    files = []
    for path, after in updates.items():
        if path.is_symlink():
            raise ValueError(f'不能覆盖符号链接 {path}')
        st = path.stat() if path.exists() else None
        before = path.read_text() if st else None
        if before != after:
            files.append(dict(path=str(path), before=before, after=after,
                              mode=st.st_mode & 0o7777 if st else 0o644,
                              uid=st.st_uid if st else 0, gid=st.st_gid if st else 0))
    return {'backend': mode, 'files': files}


def check_files(state):
    for entry in state['files']:
        path = Path(entry['path'])
        if path.is_symlink() or (path.read_text() if path.exists() else None) not in (
                entry['before'], entry['after']):
            raise ValueError(f'{path} 已被其他工具更改，已保留当前内容和备份 {STATE}')


def put(state, key):
    check_files(state)
    for entry in state['files']:
        path = Path(entry['path'])
        if (path.read_text() if path.exists() else None) == entry[key]:
            continue
        if entry[key] is None:
            path.unlink(missing_ok=True)
        else:
            write_file(path, entry[key], entry['mode'], entry['uid'], entry['gid'])
    if state['backend'] == 'resolved':
        command('systemctl', 'restart', 'systemd-resolved')


def verify(mode):
    if mode == 'resolved' and not resolved_configured():
        raise ValueError('systemd-resolved 未采用所选全局 DNS 设置')
    if mode == 'static' or RESOLV.resolve() == Path('/run/systemd/resolve/resolv.conf'):
        if servers(RESOLV.read_text())[:2] != SERVERS:
            raise ValueError('系统解析器的前两个 DNS 不符合预期')
    css = command('curl', '-q', '--noproxy', '*', '-4fsS', '--max-time', '15', FONTS)
    if '@font-face' not in css:
        raise ValueError('Google Fonts 返回的内容不是字体样式表')


def change(action):
    if action == 'status':
        display()
        return
    STATE.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with STATE.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = json.loads(STATE.read_text()) if STATE.exists() else None
        if action == 'restore':
            if saved:
                put(saved, 'before')
                STATE.unlink()
                print('VPS 已恢复应用前的 DNS 配置。')
            else:
                print('没有由 my-vps 修改的 DNS 配置。')
            return
        mode = display()
        if saved:
            if saved['backend'] != mode:
                raise ValueError('DNS 管理方式已改变，原备份仍保留')
            check_files(saved)
        if saved and saved.get('verified') and all(
                Path(e['path']).is_file() and Path(e['path']).read_text() == e['after'] for e in saved['files']):
            verify(mode)
            print('已应用建议顺序，Google Fonts 验证通过。原始备份已保留。')
            return
        if mode == 'resolved' and not saved and DROPIN.exists():
            raise ValueError(f'{DROPIN} 已存在且不属于本次操作')
        state = saved or snapshot(desired(mode), mode)
        if not state['files']:
            verify(mode)
            print('DNS 已是建议顺序，Google Fonts 验证通过。')
            return
        if not saved:
            write_file(STATE, json.dumps(state, ensure_ascii=False), 0o600, 0, 0)
        try:
            put(state, 'after')
            verify(mode)
            state['verified'] = True
            write_file(STATE, json.dumps(state, ensure_ascii=False), 0o600, 0, 0)
        except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
            print('DNS 设置未通过验证，正在恢复备份。', file=sys.stderr)
            put(state, 'before')
            STATE.unlink()
            raise
        print('VPS DNS 已设置，Google Fonts 样式表验证通过。原配置可用 dns restore 恢复。')


def main(argv=None):
    parser = argparse.ArgumentParser(description='查看、设置或恢复 VPS DNS 优先级')
    parser.add_argument('action', choices=('status', 'apply', 'restore'), nargs='?', default='status')
    action = parser.parse_args(argv).action
    if action != 'status' and os.geteuid():
        parser.exit(2, '修改 DNS 需要 VPS root 权限。\n')
    try:
        change(action)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'DNS 操作失败：{getattr(error, "stderr", None) or error}\n')


if __name__ == '__main__':
    main()
