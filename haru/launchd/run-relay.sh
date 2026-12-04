#!/bin/bash
# launchd から呼ばれる: 中継を前面で起動する。native のソケットができるまで最大300秒待つ。
set -eu
CONF="${HARU_ENV_FILE:-$HOME/.config/haru/haru.env}"
[ -f "$CONF" ] && . "$CONF"
: "${HARU_PYTHON:=$HOME/Haru/haru_mlx/.venv/bin/python}"
: "${HARU_NATIVE_SOCKET:=/tmp/haru.sock}"
: "${HARU_RELAY_HOST:=192.168.1.102}"
: "${HARU_RELAY_PORT:=7900}"
: "${HARU_RELAY_MODE:=mute}"
: "${HARU_RELAY_EXTRA_ARGS:=}"
: "${HARU_REFERENCE_PATH:=}"
RELAY_DIR="$(cd "$(dirname "$0")/../relay" && pwd)"

# ソケット待ち（起動順の保証）。300秒待ってもできなければ理由を出して終了し、launchd の再試行に任せる
for _ in $(seq 1 300); do
  [ -S "$HARU_NATIVE_SOCKET" ] && break
  sleep 1
done
if [ ! -S "$HARU_NATIVE_SOCKET" ]; then
  echo "native のソケット ${HARU_NATIVE_SOCKET} が300秒待ってもできません。再試行します" >&2
  exit 1
fi
# LANアドレスが付く前だとbindに失敗するため、付くまで最大120秒待つ
for _ in $(seq 1 120); do
  ifconfig | grep -q "inet $HARU_RELAY_HOST " && break
  sleep 1
done

# 参照音声は空白を含むパスでも1引数で渡すため、専用変数から配列に入れる
REF_ARGS=()
[ -n "$HARU_REFERENCE_PATH" ] && REF_ARGS=(--reference-path "$HARU_REFERENCE_PATH")

cd "$RELAY_DIR"
# EXTRA_ARGS は意図的に単語分割する（空白を含む値は入れない）
# shellcheck disable=SC2086
exec "$HARU_PYTHON" relay.py --host "$HARU_RELAY_HOST" --port "$HARU_RELAY_PORT" \
  --native-socket "$HARU_NATIVE_SOCKET" --mode "$HARU_RELAY_MODE" "${REF_ARGS[@]+"${REF_ARGS[@]}"}" $HARU_RELAY_EXTRA_ARGS
