#!/bin/bash
# Haru native / 中継の LaunchAgent を管理する。使い方: haru-service.sh {install|start|stop|restart|status|logs|uninstall}
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
CONF="${HARU_ENV_FILE:-$HOME/.config/haru/haru.env}"
[ -f "$CONF" ] && . "$CONF"
LOG_DIR="${HARU_LOG_DIR:-$HOME/Library/Logs/haru}"
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
LABELS="com.haru.native com.haru.relay"   # 起動順

install_one() {
  local label="$1" script="$2"="$3"
  sed -e "s|__SCRIPT__|$DIR/$script|g" -e "s|__LOG_DIR__|$LOG_DIR|g" -e "s|__HOME__|$HOME|g" \
    "$DIR/$label.plist.template" > "$AGENTS/$label.plist"
  plutil -lint "$AGENTS/$label.plist" >/dev/null
}

case "${1:-}" in
  install)
    mkdir -p "$AGENTS" "$LOG_DIR" "$(dirname "$CONF")"
    [ -f "$CONF" ] || { cp "$DIR/haru.env.example" "$CONF"; echo "設定ファイルを作成: $CONF（必要なら編集）"; }
    install_one com.haru.native run-native.sh
    install_one com.haru.relay run-relay.sh
    for l in $LABELS; do
      launchctl bootout "$DOMAIN/$l" 2>/dev/null || true
      launchctl bootstrap "$DOMAIN" "$AGENTS/$l.plist"
    done
    echo "インストールして起動しました。ログ: $LOG_DIR" ;;
  start)
    for l in $LABELS; do launchctl kickstart "$DOMAIN/$l"; done ;;
  stop)
    # KeepAlive のため bootout で止める（kill だと再起動される）。plist は残るので次回ログインでまた起動する
    for l in relay native; do launchctl bootout "$DOMAIN/com.haru.$l" 2>/dev/null || true; done
    echo "停止しました（次回ログイン/再起動で再び起動します。恒久的に外すには uninstall）" ;;
  restart)
    for l in $LABELS; do
      launchctl bootout "$DOMAIN/$l" 2>/dev/null || true
    done
    for l in $LABELS; do launchctl bootstrap "$DOMAIN" "$AGENTS/$l.plist"; done ;;
  status)
    for l in $LABELS; do
      echo "== $l"; launchctl print "$DOMAIN/$l" 2>/dev/null | grep -E "state =|pid =|last exit code|runs =" || echo "未登録"
    done
    echo "== ポート ${HARU_RELAY_PORT:-7900}"; lsof -nP -iTCP:"${HARU_RELAY_PORT:-7900}" -sTCP:LISTEN || echo "listenなし"
    echo "== native ソケット"; ls -l "${HARU_NATIVE_SOCKET:-/tmp/haru.sock}" 2>/dev/null || echo "なし" ;;
  logs)
    tail -n "${2:-50}" -f "$LOG_DIR"/native.log "$LOG_DIR"/relay.log ;;
  uninstall)
    for l in relay native; do
      launchctl bootout "$DOMAIN/com.haru.$l" 2>/dev/null || true
      rm -f "$AGENTS/com.haru.$l.plist"
    done
    echo "常駐を解除しました。手動起動は haru/README.md の手順を使う" ;;
  *) echo "usage: $0 {install|start|stop|restart|status|logs [N]|uninstall}" >&2; exit 2 ;;
esac
