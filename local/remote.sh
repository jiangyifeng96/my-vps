#!/usr/bin/env bash
# 把服务器端工具上传到 VPS 并执行一个阶段。<名称> 是 connect.sh 建好的 ssh 名称。
#
#   remote.sh <名称> deploy --ip 1.2.3.4 [--timezone Asia/Taipei]   # 首次：上传 → init → 全部阶段 → 验收（节点名用 <名称> 作前缀）
#   remote.sh <名称> sync            # 改了 rules/ 或 server/templates/ 之后：上传 → 重新渲染订阅（节点不断线）
#   remote.sh <名称> verify [--full] # 服务器端验收（含端到端实测）
#   remote.sh <名称> upload | init | base | cert | xray | sub | maint | rules | backup   # 单独某个阶段
#   remote.sh <名称> save            # 把订阅地址保存到桌面「my-server-<名称>.md」（仅本机账户可读）
#   remote.sh <名称> pull-backup     # 把最新一份服务器配置备份拉到本机 ./backups/（含密钥，已在 .gitignore）
set -euo pipefail
ALIAS="${1:?用法：remote.sh <ssh名称> <阶段> [参数]}"; shift
CMD="${1:?缺少阶段名}"; shift
HERE="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE=/root/my-vps-deploy
SSHO=(-o BatchMode=yes -o ServerAliveInterval=30)
SUDO=""
[ "$(ssh "${SSHO[@]}" "$ALIAS" 'id -u')" = 0 ] || SUDO="sudo"

upload() {
  # 只上传 server/ 和 rules/，不含本机脚本和任何密钥
  tar -C "$HERE" -czf - server rules | ssh "${SSHO[@]}" "$ALIAS" "$SUDO rm -rf $REMOTE && $SUDO mkdir -p $REMOTE && $SUDO tar -xzf - -C $REMOTE"
  echo "[remote] 已上传到 $ALIAS:$REMOTE"
}
run_remote() {
  local args=""; for x in "$@"; do args="$args $(printf '%q' "$x")"; done
  ssh "${SSHO[@]}" "$ALIAS" "$SUDO python3 $REMOTE/server/vps.py$args"
}

case "$CMD" in
  upload) upload ;;
  deploy)
    upload
    run_remote init --alias "$ALIAS" "$@"
    run_remote all
    ;;
  sync)
    upload
    run_remote sub
    ;;
  save)
    umask 077
    dir="$HOME/Desktop"; [ -d "$dir" ] || dir="$HOME"
    out="$dir/my-server-${ALIAS}.md"
    tmp=$(mktemp "$dir/.my-vps-$ALIAS.XXXXXX")
    if ! ssh "${SSHO[@]}" "$ALIAS" "$SUDO python3 $REMOTE/server/vps.py export" > "$tmp" || [ ! -s "$tmp" ]; then
      rm -f "$tmp"; echo "[remote] 导出失败" >&2; exit 2
    fi
    chmod 600 "$tmp"; mv "$tmp" "$out"
    echo "[remote] 订阅地址已保存：${out}（仅本机账户可读，不要提交到 Git）"
    ;;
  pull-backup)
    mkdir -p "$HERE/backups"; chmod 700 "$HERE/backups"
    latest=$(ssh "${SSHO[@]}" "$ALIAS" "$SUDO sh -c 'ls -1 /var/backups/my-vps/config-*.tar.gz | tail -n 1'")
    [ -n "$latest" ] || { echo "[remote] 服务器上还没有备份" >&2; exit 2; }
    umask 077
    ssh "${SSHO[@]}" "$ALIAS" "$SUDO cat $latest" > "$HERE/backups/$ALIAS-$(basename "$latest")"
    echo "[remote] 已拉取：$HERE/backups/$ALIAS-$(basename "$latest")（含密钥，保管好）"
    ;;
  *)
    run_remote "$CMD" "$@"
    ;;
esac
