#!/bin/bash
# launchd から呼ばれる: Haru native サーバーを前面で起動する（launchd が常駐・再起動を担当）。
set -eu
CONF="${HARU_ENV_FILE:-$HOME/.config/haru/haru.env}"
[ -f "$CONF" ] && . "$CONF"
: "${HARU_PYTHON:=$HOME/Haru/haru_mlx/.venv/bin/python}"
: "${HARU_NATIVE_SOCKET:=/tmp/haru.sock}"
: "${HARU_LANGUAGE:=ja}"
: "${HARU_MODEL:=higurashi-ai/Haru-4B}"
# 異常終了後に古いソケットファイルが残ると bind に失敗するため消す（native は1つだけ起動する前提）
rm -f "$HARU_NATIVE_SOCKET"
exec "$HARU_PYTHON" -m haru_mlx.native --language "$HARU_LANGUAGE" \
  --model "$HARU_MODEL" --quantize none --socket "$HARU_NATIVE_SOCKET"
