#!/bin/sh
# 在使用 Clash Verge Rev 的 Mac 上运行。首次安装只放置工具。
set -eu
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
[ "$(uname -s)" = Darwin ] || { echo '请在使用 Clash Verge Rev 的 Mac 上运行。' >&2; exit 1; }
src=$(cd "$(dirname "$0")/clash-guard" && pwd)
if [ "$(id -u)" != 0 ]; then
    exec sudo /bin/sh "$(dirname "$src")/install-clash-guard.sh"
fi
base='/Library/Application Support/clash-guard'
cli=/usr/local/bin/clash-guard
fail() { echo "安装停止：$*" >&2; exit 1; }

# A launch daemon must only read code and rules controlled by root.
/usr/bin/python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 8))' || fail '需要 /usr/bin/python3 3.8+（Apple 命令行工具）。'
plutil -lint "$src/local.clash-guard.plist" >/dev/null
for mode in closed up; do /sbin/pfctl -a com.apple/clash-guard -n -f "$src/$mode.pf"; done
if [ -e "$cli" ] || [ -L "$cli" ]; then
    [ "$(readlink "$cli")" = "$base/clash-guard" ] || fail "$cli 已被其他工具占用"
fi
# Serialize installations before creating or updating the root-owned bundle.
lock=/var/run/my-vps-clash-guard-install.lock
shlock -p "$$" -f "$lock" || fail '已有安装操作正在进行'
stage=''
cleanup() {
    if [ -n "$stage" ]; then rm -rf "$stage"; fi
    rm -f "$lock"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
if [ -e "$base" ] || [ -L "$base" ]; then
    [ -d "$base" ] && [ ! -L "$base" ] || fail '安装目录类型异常'
    for f in "$base" "$base/keeper.py" "$base/off.sh" "$base/up.pf" "$base/closed.pf" "$base/local.clash-guard.plist"; do
        [ ! -L "$f" ] && [ "$(stat -f %u "$f")" = 0 ] && [ -z "$(find "$f" -prune \( -perm -020 -o -perm -002 \) -print)" ] || fail "文件所有者或权限异常：$f"
    done
    # Support the pre-project installation without interrupting its running daemon.
    legacy=112ac8b148f16515e4e25731ac9617a3488548b3b0fcf15466446061bb171a08
    if ! cmp -s "$src/keeper.py" "$base/keeper.py"; then
        [ "$(shasum -a 256 "$base/keeper.py" | cut -d ' ' -f 1)" = "$legacy" ] || fail '检测到其他版本的守护程序，原安装已保留'
    fi
else
    /usr/bin/python3 -I -B "$src/control.py" check-install
    stage=$(mktemp -d '/Library/Application Support/.clash-guard.XXXXXX')
    for f in keeper.py up.pf closed.pf local.clash-guard.plist; do install -m 644 -o root -g wheel "$src/$f" "$stage/$f"; done
    install -m 755 -o root -g wheel "$src/off.sh" "$stage/off.sh"
    touch "$stage/disabled"
    chmod 755 "$stage"
    mv "$stage" "$base"
fi
install -S -m 644 -o root -g wheel "$src/control.py" "$base/control.py"
install -S -m 755 -o root -g wheel "$src/clash-guard" "$base/clash-guard"
mkdir -p /usr/local/bin
[ -L "$cli" ] || ln -s "$base/clash-guard" "$cli"
echo '已安装命令。查看：clash-guard status　开启：clash-guard on　关闭：clash-guard off'
"$base/clash-guard" status
