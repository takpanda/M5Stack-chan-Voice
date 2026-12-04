#!/bin/bash
# launchd から呼ばれる: Haru native サーバーを前面で起動する（launchd が常駐・再起動を担当）。
set -eu
CONF="${HARU_ENV_FILE:-$HOME/.config/haru/haru.env}"
[ -f "$CONF" ] && . "$CONF"
: "${HARU_PYTHON:=$HOME/Haru/haru_mlx/.venv/bin/python}"
: "${HARU_NATIVE_SOCKET:=/tmp/haru.sock}"
: "${HARU_LANGUAGE:=ja}"
: "${HARU_MODEL:=higurashi-ai/Haru-4B}"
# 別の native（手動起動など）がソケットを使用中なら消さずに終了する（launchd が10秒後に再試行。
# 手動起動分を止めてから切り替える手順は README）。使用者がいない古いソケットだけ消す
if [ -S "$HARU_NATIVE_SOCKET" ]; then
  if lsof -U 2>/dev/null | grep -qF "$HARU_NATIVE_SOCKET"; then
    echo "native ソケット ${HARU_NATIVE_SOCKET} は別プロセスが使用中のため起動しません" >&2
    exit 1
  fi
  rm -f "$HARU_NATIVE_SOCKET"
fi
exec "$HARU_PYTHON" -m haru_mlx.native --language "$HARU_LANGUAGE" \
  --model "$HARU_MODEL" --quantize none --socket "$HARU_NATIVE_SOCKET"
