#!/usr/bin/env bash
# 把服务器端工具上传到 VPS 并执行一个阶段。<名称> 是 connect.sh 建好的 ssh 名称。
#
#   remote.sh <名称> deploy --ip 1.2.3.4 [--timezone Asia/Taipei]   # 首次：上传 → init → 全部阶段 → 验收（节点名用 <名称> 作前缀）
#   remote.sh <名称> sync            # 改了 rules/ 或 server/templates/ 之后：上传 → 重新渲染订阅（节点不断线）
#   remote.sh <名称> verify [--full] # 服务器端验收（含端到端实测）
#   remote.sh <名称> rotate-sub      # 订阅地址泄露时：换新地址，旧地址立刻失效（节点不断线）
#   remote.sh <名称> upload | init | base | cert | xray | sub | maint | rules | backup   # 单独某个阶段
#   remote.sh <名称> dns [status|apply|restore]  # 单独查看、设置、恢复 VPS 系统 DNS
#   remote.sh <名称> save            # 把订阅地址保存到桌面「my-server-<名称>.md」（仅本机账户可读；deploy 结束时自动执行一次）
#   remote.sh <名称> pull-backup     # 把最新一份服务器配置备份拉到本机 ./backups/（含密钥，已在 .gitignore）
set -euo pipefail
ALIAS="${1:?用法：remote.sh <ssh名称> <阶段> [参数]}"; shift
CMD="${1:?缺少阶段名}"; shift
HERE="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE=/root/my-vps-deploy
SSHO=(-T -o BatchMode=yes -o ServerAliveInterval=30)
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

save_info() {
  umask 077
  local dir="$HOME/Desktop" out tmp
  [ -d "$dir" ] || dir="$HOME"
  out="$dir/my-server-${ALIAS}.md"
  tmp=$(mktemp "$dir/.my-vps-$ALIAS.XXXXXX")
  if ! ssh "${SSHO[@]}" "$ALIAS" "$SUDO python3 $REMOTE/server/vps.py export" > "$tmp" || [ ! -s "$tmp" ]; then
    rm -f "$tmp"; echo "[remote] 导出失败" >&2; return 2
  fi
  chmod 600 "$tmp"; mv "$tmp" "$out"
  echo "[remote] 订阅地址已保存：${out}（仅本机账户可读，不要提交到 Git）"
}

dns() {
  local action="${1:-status}"
  case "$action" in status|apply|restore) ;; *) echo '用法：dns [status|apply|restore]' >&2; return 2 ;; esac
  [ "$#" -le 1 ] || { echo 'dns 只接受一个操作' >&2; return 2; }
  # 也适用于已部署的旧服务器，不用为 DNS 操作重新部署节点。
  ssh "${SSHO[@]}" "$ALIAS" "$SUDO python3 -I - $action" < "$HERE/server/dns_priority.py"
}

confirm() {
  local answer
  printf '%s [y/N] ' "$1"
  IFS= read -r answer && [[ "$answer" =~ ^([yY]|[yY][eE][sS])$ ]]
}

optional_settings() {
  if [ ! -t 0 ] || [ ! -t 1 ]; then
    echo "[remote] 已跳过可选设置。VPS DNS：local/remote.sh $ALIAS dns；Mac 断网开关：local/install-clash-guard.sh"
    return 0
  fi
  echo '[remote] 可选设置 1/2 · VPS 系统 DNS'
  if dns status && confirm '要在这台 VPS 上应用上述 DNS 顺序吗？'; then
    dns apply || echo '[remote] DNS 未完成，请查看上方提示。VPS 部署已经完成。' >&2
  fi
  echo '[remote] 可选设置 2/2 · Mac 本机断网开关'
  if confirm '要为使用代理的 Mac 安装终端命令 clash-guard 吗？'; then
    if [ "$(uname -s)" = Darwin ] && [ -z "${SSH_CONNECTION:-}" ]; then
      "$HERE/local/install-clash-guard.sh" || echo '[remote] Mac 安装未完成，可以稍后单独运行 local/install-clash-guard.sh。' >&2
    else
      echo '请回到使用代理的 Mac 终端，在 my-vps 项目目录执行：./local/install-clash-guard.sh'
    fi
  fi
}

case "$CMD" in
  dns) dns "$@" ;;
  upload) upload ;;
  deploy)
    upload
    run_remote init --alias "$ALIAS" "$@"
    rc=0; run_remote all || rc=$?
    save_info || true          # 即使验收有失败项，也先把订阅地址存下来
    [ "$rc" = 0 ] || { echo "[remote] 部署完成但验收有失败项，处理后运行：remote.sh $ALIAS verify" >&2; exit "$rc"; }
    optional_settings
    ;;
  sync)
    upload
    run_remote sub
    ;;
  save) save_info ;;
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
