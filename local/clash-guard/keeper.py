"""Keep the macOS guard's own PF anchor and enable reference in sync."""
import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import time

BASE = Path("/Library/Application Support/clash-guard")
RUN = Path("/var/run/local.clash-guard")  # PF enable references last one boot.
ANCHOR = "com.apple/clash-guard"
DEVICE = "utun1024"
PF = "/sbin/pfctl"


def call(*args, check=True):
    return subprocess.run(args, capture_output=True, text=True, check=check, timeout=12,
                          env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"})


def pf(*args):
    return call(PF, *args).stdout


def tunnel_ready():
    if call("/usr/bin/pgrep", "-u", "0", "-x", "verge-mihomo", check=False).returncode:
        return False
    iface = call("/sbin/ifconfig", DEVICE, check=False).stdout
    route = call("/sbin/route", "-n", "get", "1.1.1.1", check=False).stdout
    return ("UP" in iface.split("\n", 1)[0] and "inet 198.18.0.1 " in iface and
            re.search(r"interface:\s*" + DEVICE + r"\s*$", route, re.M) is not None)


def root_hook():
    return re.search(r'^anchor "com\.apple/\*"(?:\s|$)', pf("-s", "rules"), re.M) is not None


def signature():
    rules = call(PF, "-a", ANCHOR, "-s", "rules", check=False)
    if rules.returncode or not all(label in rules.stdout for label in ('"cg4"', '"cg6"')):
        return None
    parts = [rules.stdout]
    for table in ("cg_local4", "cg_local6"):
        result = call(PF, "-a", ANCHOR, "-t", table, "-T", "show", check=False)
        if result.returncode or not result.stdout.strip():
            return None
        parts.append(result.stdout)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def record(path, value):
    tmp = path.with_suffix(".new")
    tmp.write_text(value)
    tmp.replace(path)


def sync():
    if (BASE / "disabled").exists():
        return
    if not root_hook():
        raise RuntimeError('系统 PF 规则缺少 com.apple/* 锚点')
    mode = "up" if tunnel_ready() else "closed"
    expected = RUN / "signature"
    saved = expected.read_text().strip() if expected.exists() else ""
    actual = signature()
    if not actual or saved != f"{mode} {actual}":
        pf("-a", ANCHOR, "-f", BASE / (mode + ".pf"))
        actual = signature()
        if not actual:
            raise RuntimeError("PF 规则或地址表校验失败")
        record(expected, f"{mode} {actual}")
        print(f"Loaded and verified {mode} filtering rules", flush=True)
    token = RUN / "pf-token"
    if not token.exists() or "Status: Enabled" not in pf("-s", "info"):
        result = call(PF, "-E")
        match = re.search(r"Token\s*:\s*(\d+)", result.stdout + result.stderr, re.I)
        if not match:
            raise RuntimeError("无法读取 PF 启用引用")
        record(token, match[1])


def release():
    pf("-a", ANCHOR, "-F", "rules")
    pf("-a", ANCHOR, "-F", "Tables")
    if pf("-a", ANCHOR, "-s", "rules").strip():
        raise RuntimeError("断网开关的 PF 规则仍然存在")
    token = RUN / "pf-token"
    if token.exists():
        value = token.read_text().strip()
        if not value.isdecimal():
            raise RuntimeError("PF 引用格式异常")
        result = call(PF, "-X", value, check=False)
        if result.returncode and re.search(r"\b" + value + r"\b", pf("-s", "References")):
            raise RuntimeError("PF 启用引用未能释放")
        token.unlink()
    (RUN / "signature").unlink(missing_ok=True)


def main(command):
    if os.geteuid() or command not in ("service", "sync", "release"):
        raise SystemExit("请使用 clash-guard on、off 或 status")
    os.umask(0o077)
    RUN.mkdir(mode=0o700, exist_ok=True)
    if RUN.is_symlink() or RUN.stat().st_uid or RUN.stat().st_mode & 0o077:
        raise RuntimeError("开关运行目录权限异常")
    last_error = None
    while True:
        with (RUN / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if command == "release":
                    release()
                    return
                sync()
                last_error = None
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                if command != "service":
                    raise
                if str(error) != last_error:
                    print(error, file=sys.stderr, flush=True)
                    last_error = str(error)
        if command != "service":
            return
        time.sleep(3)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) == 2 else "")
