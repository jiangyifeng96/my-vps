#!/usr/bin/env bash
# 建立 `ssh <名称>` 免密登录（macOS / Linux）。
#
#   connect.sh --alias tw --host 1.2.3.4 [--port 22] [--user root] --password-prompt   # 在终端里自己输入密码
#   connect.sh --alias tw --host 1.2.3.4 --password-dialog                             # 弹出 macOS 系统密码框
#   connect.sh --alias tw --host 1.2.3.4 --password-file /私密目录/pw                  # 用完即删除该文件
#   connect.sh --alias tw --host 1.2.3.4 --key ~/Desktop/provider_key                  # 服务商给的是私钥文件
#
# 密钥统一放在 ~/.ssh/my-vps/<名称>/，在 ~/.ssh/config 最前面写入 Host 段（ssh 以第一次出现的值为准，
# 放在最前面才不会被已有的 `Host *` 覆盖）。脚本不会打印密码或私钥内容。
# 部署完成后服务器会关闭密码登录；之后只能用这把密钥。请把 ~/.ssh/my-vps/ 备份好。
set -euo pipefail

ALIAS="" HOST="" PORT=22 USER_NAME=root KEY="" PWFILE="" PWPROMPT=0 PWDIALOG=0
while [ $# -gt 0 ]; do
  case "$1" in
    --alias) ALIAS="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --key) KEY="$2"; shift 2 ;;
    --password-file) PWFILE="$2"; shift 2 ;;
    --password-prompt) PWPROMPT=1; shift ;;
    --password-dialog) PWDIALOG=1; shift ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

fail() { echo "[connect] 停止：$*" >&2; exit 2; }
say() { echo "[connect] $*"; }

[[ "$ALIAS" =~ ^[A-Za-z][A-Za-z0-9.-]{0,30}$ ]] || fail "--alias 只能用字母、数字、点和连字符，并以字母开头"
[[ "$HOST" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fail "--host 必须是服务器的 IPv4 地址"
[[ "$PORT" =~ ^[0-9]+$ ]] || fail "--port 必须是数字"
modes=0
[ -n "$KEY" ] && modes=$((modes+1))
[ -n "$PWFILE" ] && modes=$((modes+1))
[ "$PWPROMPT" = 1 ] && modes=$((modes+1))
[ "$PWDIALOG" = 1 ] && modes=$((modes+1))
[ "$modes" = 1 ] || fail "--key、--password-file、--password-prompt、--password-dialog 必须且只能选一个"

CONFIG="$HOME/.ssh/config"
DIR="$HOME/.ssh/my-vps/$ALIAS"
umask 077
mkdir -p "$HOME/.ssh" "$DIR"
chmod 700 "$HOME/.ssh" "$HOME/.ssh/my-vps" "$DIR"
touch "$CONFIG"; chmod 600 "$CONFIG"

# 名称已被占用时不覆盖别的服务器
existing=$(ssh -G "$ALIAS" 2>/dev/null | awk '$1=="hostname"{print $2}')
if grep -Eq "^[[:space:]]*Host[[:space:]]+(.*[[:space:]])?${ALIAS//./\\.}([[:space:]]|$)" "$CONFIG"; then
  [ "$existing" = "$HOST" ] || fail "ssh 名称 \"$ALIAS\" 已经指向另一台服务器（${existing}），请换一个名称"
  ALREADY=1
else
  ALREADY=0
fi

SSH_BASE=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -p "$PORT")
TMP=$(mktemp -d)
cleanup() { rm -rf "$TMP"; [ -n "$PWFILE" ] && rm -f "$PWFILE"; return 0; }
trap cleanup EXIT

# 弹出 macOS 自带的密码框，密码只写到标准输出（重定向进权限 600 的临时文件），不进命令行参数
ask_password_dialog() {
  [ "$(uname -s)" = Darwin ] || return 1
  local msg="请输入服务器 $1 的 root 密码（商家开通邮件或后台里那个）。" out
  out=$(osascript -e 'on run argv' \
    -e 'text returned of (display dialog (item 1 of argv) default answer "" with hidden answer with title "my-vps" buttons {"取消", "确定"} default button "确定" cancel button "取消" giving up after (item 2 of argv as integer))' \
    -e 'end run' "$msg" "${MYVPS_PW_TIMEOUT:-600}" 2>/dev/null) || return 1
  [ -n "$out" ] || return 1
  printf '%s' "$out"
}

is_private_key() { head -c 64 "$1" 2>/dev/null | grep -q -- '-----BEGIN .*PRIVATE KEY-----'; }

if [ -n "$KEY" ]; then
  KEY="${KEY/#\~/$HOME}"
  [ -f "$KEY" ] || fail "找不到密钥文件：${KEY}（macOS 若拦截“下载”文件夹，请先把文件复制到桌面）"
  [[ "$KEY" == *.ppk ]] && fail "这是 PuTTY 格式（.ppk），请在服务商后台下载 OpenSSH 格式的私钥"
  [[ "$KEY" == *.zip ]] && fail "请先把压缩包解压，再给私钥文件的路径"
  is_private_key "$KEY" || fail "不是 OpenSSH 私钥文件：$KEY"
  IDFILE="$DIR/id_provider"
  install -m 600 "$KEY" "$IDFILE"
  ssh-keygen -y -P '' -f "$IDFILE" > "$IDFILE.pub" 2>/dev/null || fail "这把私钥带口令，请改用服务商的密码登录方式"
  chmod 644 "$IDFILE.pub"
else
  IDFILE="$DIR/id_ed25519"
  [ -f "$IDFILE" ] || ssh-keygen -q -t ed25519 -N '' -C "my-vps-$ALIAS" -f "$IDFILE"
  if [ "$PWPROMPT" = 1 ]; then
    [ -t 0 ] || fail "--password-prompt 需要在终端里由你本人输入密码"
    PWFILE="$TMP/pw"
    printf '服务器 root 密码（输入时不显示）：' >&2; IFS= read -rs pw; echo >&2
    printf '%s' "$pw" > "$PWFILE"; unset pw
  fi
  if [ "$PWDIALOG" = 1 ]; then
    PWFILE="$TMP/pw"
    ask_password_dialog "$HOST" > "$PWFILE" || fail "密码框被取消，或者这台电脑弹不出密码框（可以改用 --password-prompt 在终端里输入）"
  fi
  [ -s "$PWFILE" ] || fail "密码文件为空"
  chmod 600 "$PWFILE"
  ver=$(ssh -V 2>&1 | sed -nE 's/^OpenSSH_([0-9]+)\.([0-9]+).*/\1\2/p')
  [ -n "$ver" ] && [ "$ver" -ge 84 ] || fail "本机 OpenSSH 版本太旧（需要 8.4+）"
  printf '#!/bin/sh\ncat "$MYVPS_PW_FILE"\n' > "$TMP/askpass"; chmod 700 "$TMP/askpass"
  say "用密码登录一次，写入本机公钥"
  MYVPS_PW_FILE="$PWFILE" SSH_ASKPASS="$TMP/askpass" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-none}" \
    ssh "${SSH_BASE[@]}" -o PubkeyAuthentication=no -o PreferredAuthentications=password,keyboard-interactive \
        -o NumberOfPasswordPrompts=1 "$USER_NAME@$HOST" \
        'umask 077; mkdir -p ~/.ssh; IFS= read -r K; touch ~/.ssh/authorized_keys; grep -qxF "$K" ~/.ssh/authorized_keys || printf "%s\n" "$K" >> ~/.ssh/authorized_keys
         if [ "$(id -u)" = 0 ] && /usr/sbin/sshd -T 2>/dev/null | grep -qi "^pubkeyauthentication no"; then
           cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-my-vps-pubkey
           sed -i -E "s/^[[:space:]]*PubkeyAuthentication[[:space:]]+no[[:space:]]*$/PubkeyAuthentication yes/I" /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null
           /usr/sbin/sshd -t && { systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || systemctl restart ssh; }
           echo "MYVPS_PUBKEY_ENABLED" >&2
         fi' \
        < "$IDFILE.pub" 2>"$TMP/err" \
    || fail "密码登录失败：$(tail -n 2 "$TMP/err" | tr '\n' ' ')（密码错误、服务商要求首次改密码，或服务器禁止了密码登录）"
  if grep -q MYVPS_PUBKEY_ENABLED "$TMP/err"; then
    say "服务器原本关闭了 SSH 密钥登录（服务商镜像默认），已打开（原配置备份为 sshd_config.bak-my-vps-pubkey）"
  fi
fi

say "验证密钥登录"
ssh "${SSH_BASE[@]}" -i "$IDFILE" -o IdentitiesOnly=yes -o BatchMode=yes "$USER_NAME@$HOST" 'id -u' > "$TMP/uid" 2>"$TMP/err" \
  || fail "密钥登录失败：$(tail -n 2 "$TMP/err" | tr '\n' ' ')（服务商密钥可能需要先在后台绑定到这台服务器）"

if [ "$ALREADY" = 0 ]; then
  cp "$CONFIG" "$CONFIG.bak-my-vps-$(date +%Y%m%d%H%M%S)"
  rel="~${IDFILE#"$HOME"}"
  {
    printf '# my-vps：%s\nHost %s\n  HostName %s\n  User %s\n  Port %s\n  IdentityFile %s\n  IdentitiesOnly yes\n  ServerAliveInterval 30\n  ServerAliveCountMax 3\n\n' \
      "$ALIAS" "$ALIAS" "$HOST" "$USER_NAME" "$PORT" "$rel"
    cat "$CONFIG"
  } > "$TMP/config"
  install -m 600 "$TMP/config" "$CONFIG"
fi

uid=$(ssh -o BatchMode=yes "$ALIAS" 'id -u' 2>/dev/null) || fail "ssh $ALIAS 无法免密登录，请检查 ~/.ssh/config"
[ "$uid" = 0 ] || say "注意：登录用户不是 root，后续命令需要加 sudo"
say "完成：以后用 ssh $ALIAS 登录（密钥：~${IDFILE#"$HOME"}，请备份 ~/.ssh/my-vps/）"
exit 0
