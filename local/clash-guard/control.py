"""User operations, run through the installed clash-guard command."""
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

# Python's isolated mode excludes the script directory; only load our installed keeper.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import keeper

BASE = keeper.BASE
JOB = Path("/Library/LaunchDaemons/local.clash-guard.plist")
SERVICE = "system/local.clash-guard"
DISABLED = BASE / "disabled"
PARKED = BASE / "disabled-job.plist"


def launch(*args, check=True):
    return keeper.call("/bin/launchctl", *args, check=check)


def job_info():
    result = launch("print", SERVICE, check=False)
    if result.returncode and "could not find service" not in result.stderr.lower():
        raise RuntimeError(result.stderr.strip() or "无法查询系统服务")
    return result.stdout if not result.returncode else ""


def anchor_contents(kind="rules"):
    result = keeper.call(keeper.PF, "-a", keeper.ANCHOR, "-s", kind, check=False)
    if result.returncode:
        # Darwin can return EINVAL for a missing anchor. Verify its absence before
        # treating an error as an empty ruleset.
        anchors = keeper.pf("-v", "-s", "Anchors").split()
        if keeper.ANCHOR in anchors or not any(message in result.stderr.lower() for message in
                                               ("invalid argument", "does not exist", "no such", "not found")):
            raise RuntimeError(result.stderr.strip() or "无法读取 PF 锚点")
        return ""
    return result.stdout.strip()


def status():
    info = job_info()
    running = bool(re.search(r"^\s*state = running$", info, re.M))
    autostart = (JOB.is_file() and not DISABLED.exists() and not re.search(
        r'"local\.clash-guard"\s*=>\s*disabled', launch("print-disabled", "system").stdout))
    ready = keeper.tunnel_ready()
    print("Clash TUN：" + ("已就绪" if ready else "未就绪"))
    print("开机自启：" + ("已开启" if autostart else "已关闭"))
    rules = anchor_contents()
    if not (rules or info or autostart) and not (keeper.RUN / "pf-token").exists():
        print("断网保护：已关闭")
        return True
    expected = keeper.RUN / "signature"
    signature = keeper.signature() if rules else None
    mode = "up" if ready else "closed"
    if (running and autostart and signature and expected.is_file()
            and expected.read_text().strip() == f"{mode} {signature}"
            and "Status: Enabled" in keeper.pf("-s", "info") and keeper.root_hook()):
        print("断网保护：已开启。" + ("隧道外的普通应用公网直连已拦截。" if ready
                              else "正在拦截普通应用的公网连接，打开 Clash TUN 后可恢复联网。"))
        return True
    print(f"断网保护：服务与防火墙状态不一致，请重查或查看 {BASE}/service.log。")
    return False


def stop():
    DISABLED.touch()
    if job_info():
        launch("bootout", SERVICE)
    if JOB.exists():
        JOB.replace(PARKED)
    if anchor_contents() or anchor_contents("Tables") or (keeper.RUN / "pf-token").exists():
        keeper.call("/usr/bin/python3", "-I", "-B", BASE / "keeper.py", "release")
    if anchor_contents() or job_info():
        raise RuntimeError("未能完整关闭保护，请重新运行 clash-guard off")


def start():
    if not keeper.tunnel_ready():
        print("Clash TUN 未就绪，现在开启会阻止普通应用访问公网。", flush=True)
        if not sys.stdin.isatty():
            raise RuntimeError("未开启。请先打开 Clash TUN，或在交互终端确认开启拦截模式。")
        if input("仍要开启吗？[y/N] ").strip().lower() not in ("y", "yes"):
            print("已取消。")
            return
    already_on = JOB.exists() and not DISABLED.exists()
    try:
        if not JOB.exists():
            if PARKED.exists():
                PARKED.replace(JOB)
            else:
                shutil.copyfile(BASE / JOB.name, JOB)
                JOB.chmod(0o644)
        launch("enable", SERVICE)
        if not job_info():
            launch("bootstrap", "system", JOB)
        launch("kickstart", SERVICE)
        DISABLED.unlink(missing_ok=True)
        keeper.call("/usr/bin/python3", "-I", "-B", BASE / "keeper.py", "sync")
        if not status():
            raise RuntimeError("开启后的状态校验失败")
    except (Exception, KeyboardInterrupt):
        if not already_on:
            print("开启未完成，正在恢复关闭状态。", file=sys.stderr)
            stop()
        raise


def main(action):
    if os.geteuid():
        raise RuntimeError("请使用已安装的 clash-guard 命令")
    if action == "check-install":
        if job_info() or JOB.exists() or anchor_contents() or anchor_contents("Tables"):
            raise ValueError("同名服务或 PF 锚点已被占用")
        return 0
    if action == "status":
        return 0 if status() else 1
    if action not in ("on", "off"):
        raise ValueError("未知操作")
    # Separate from keeper's PF lock: sync/release acquire that lock in a child.
    with (BASE / ".control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "on":
            start()
        else:
            stop()
            print("断网保护已关闭，开机自启已取消。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1]))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("操作失败：", getattr(error, "stderr", "") or error, file=sys.stderr)
        sys.exit(1)
