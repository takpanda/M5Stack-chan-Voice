#!/bin/bash
# Haru native / 中継の LaunchAgent を管理する。使い方: haru-service.sh {install|start|stop|restart|status|logs|uninstall}
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
CONF="${HARU_ENV_FILE:-$HOME/.config/haru/haru.env}"
[ -f "$CONF" ] && . "$CONF"
LOG_DIR="${HARU_LOG_DIR:-$HOME/Library/Logs/haru}"
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
START_ORDER="com.haru.native com.haru.relay"
STOP_ORDER="com.haru.relay com.haru.native"

# パスを plist の文字列値（XML）かつ sed の置換文字列として安全にする（& < > \ | を処理）
sub_esc() {
  printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/[\\|&]/\\&/g'
}

# plist を現在の設定（ログ先など）で生成する。install / start / restart のたびに作り直し、設定と実体を揃える
gen_plist() {
  local label="$1" script="$2"
  mkdir -p "$AGENTS" "$LOG_DIR"
  sed -e "s|__SCRIPT__|$(sub_esc "$DIR/$script")|g" -e "s|__LOG_DIR__|$(sub_esc "$LOG_DIR")|g" -e "s|__HOME__|$(sub_esc "$HOME")|g" \
    "$DIR/$label.plist.template" > "$AGENTS/$label.plist"
  plutil -lint "$AGENTS/$label.plist" >/dev/null
}
gen_all() { gen_plist com.haru.native run-native.sh; gen_plist com.haru.relay run-relay.sh; }
registered() { launchctl print "$DOMAIN/$1" >/dev/null 2>&1; }

# 登録解除（停止）。登録が残ったら理由を表示して失敗を返す
unload() {
  local l="$1" err
  registered "$l" || return 0
  err="$(launchctl bootout "$DOMAIN/$l" 2>&1)" || true
  # bootout は非同期のことがあるため最大10秒待つ
  for _ in 1 2 3 4 5 6 7 8 9 10; do registered "$l" || return 0; sleep 1; done
  echo "停止に失敗: $l が登録されたままです: ${err:-原因不明}" >&2
  return 1
}
unload_all() { local rc=0 l; for l in $STOP_ORDER; do unload "$l" || rc=1; done; return $rc; }

# 未登録なら bootstrap（RunAtLoad で起動）、登録済みなら kickstart
load_all() {
  local l
  for l in $START_ORDER; do
    if registered "$l"; then launchctl kickstart "$DOMAIN/$l"; else launchctl bootstrap "$DOMAIN" "$AGENTS/$l.plist"; fi
  done
}

case "${1:-}" in
  install)
    mkdir -p "$LOG_DIR" "$(dirname "$CONF")"
    [ -f "$CONF" ] || { cp "$DIR/haru.env.example" "$CONF"; echo "設定ファイルを作成: ${CONF}（必要なら編集）"; }
    gen_all
    unload_all
    load_all
    echo "インストールして起動しました。ログ: $LOG_DIR" ;;
  start)
    gen_all; load_all ;;
  stop)
    # KeepAlive のため bootout で登録解除する（kill だと再起動される）。plist は残り、次回ログインでまた起動する
    unload_all
    echo "停止しました（再開は start。次回ログイン/再起動では再び起動します。恒久的に外すには uninstall）" ;;
  restart)
    gen_all; unload_all; load_all ;;
  status)
    for l in $START_ORDER; do
      echo "== $l"; launchctl print "$DOMAIN/$l" 2>/dev/null | grep -E "state =|pid =|last exit code|runs =" || echo "未登録"
    done
    echo "== ポート ${HARU_RELAY_PORT:-7900}"; lsof -nP -iTCP:"${HARU_RELAY_PORT:-7900}" -sTCP:LISTEN || echo "listenなし"
    echo "== native ソケット"; ls -l "${HARU_NATIVE_SOCKET:-/tmp/haru.sock}" 2>/dev/null || echo "なし" ;;
  logs)
    mkdir -p "$LOG_DIR"; touch "$LOG_DIR/native.log" "$LOG_DIR/relay.log"
    tail -n "${2:-50}" -f "$LOG_DIR/native.log" "$LOG_DIR/relay.log" ;;
  uninstall)
    unload_all
    rm -f "$AGENTS/com.haru.native.plist" "$AGENTS/com.haru.relay.plist"
    echo "常駐を解除しました。手動起動は haru/README.md の手順を使う" ;;
  *) echo "usage: $0 {install|start|stop|restart|status|logs [N]|uninstall}" >&2; exit 2 ;;
esac
