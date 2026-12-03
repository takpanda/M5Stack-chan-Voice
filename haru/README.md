# Haru-4B × CoreS3-Lite 全二重音声（BEE-656 / Stage 3 最小実装）

CoreS3-Lite のマイク音声を Mac mini 上の Haru-4B (MLX) に届け、Haru の応答音声を CoreS3-Lite のスピーカーで再生する検証用の最小構成。
プロトコルは [`docs/haru-lan-audio-protocol.md`](../docs/haru-lan-audio-protocol.md)（v0.5）。既存の STT→LLM→TTS 構成（Arduino 版 `cores3lite` 環境）は変更していない。

```
CoreS3-Lite ──ws://192.168.1.102:7900/audio (24kHz s16le, 800サンプル/チャンク)──▶ relay.py ──Unixソケット(48kHz f32)──▶ haru_mlx.native (Haru-4B)
```

| 場所 | 内容 |
|---|---|
| `relay/relay.py` | Mac側の中継。WebSocketサーバー（標準ライブラリ実装）。`haru_mlx.native` のUnixソケットに接続し、24kHz s16 ⇔ 48kHz f32 を変換して中継する（`DuplexSession` を直接使わず、BEE-654 で起動済みの native サーバーを流用） |
| `relay/test_relay.py` | 中継のテスト（偽のnative/端末で一連の流れ・欠落補填・resync・busy・不一致を確認） |
| `firmware/` | 端末ファーム（PlatformIO env `cores3lite_haru`）。旧I2S API(`driver/i2s.h`)で TX/RX を同一ポートで同時に動かす。M5.Mic/M5.Speaker は使わない |

## 実装範囲と未実装

- 実装: 24kHz、モード `full`（全二重）/ `mute`（Haru発話中は端末が上りをゼロにする。エコー対策C）、ジッタバッファ（再生開始 = 最初の上りサンプル + `jitter_ms`、アンダーラン後は `jitter_ms/2` で再開）、MIC欠落補填（200ms以下）、1秒無入力・古さ500ms超・欠落200ms超で `resync`、端末起点の `stalled`、1端末のみ（`busy`）、ハートビートによる切断検知と自動再接続（2秒間隔）
- 未実装（Stage 4 以降）: 16kHz フォールバック、`ptt` 半二重、端末側AEC、追いつきモード、`ping/pong` JSON（WebSocket の ping/pong で代替）

## 起動手順（Mac mini .102）

1. Haru の native サーバーを起動（既に起動していればそのまま。**接続クライアントは1つだけ**なので、Haru.app やブラウザ版が接続中だと中継は `prefill_failed`/切断になる）:
   ```bash
   nohup ~/Haru/haru_mlx/.venv/bin/python -m haru_mlx.native --language ja \
     --model higurashi-ai/Haru-4B --quantize none --socket /tmp/haru.sock > /tmp/haru-native.log 2>&1 &
   ```
   ※ 102では BEE-654 起動分が `$TMPDIR/haru.sock`（`/var/folders/.../T/haru.sock`）にある。`--native-socket` をそれに合わせる。
2. 中継を起動（Haruのvenvにはnumpyがある。追加インストール不要）:
   ```bash
   cd ~/apps/m5stack-chan-voice/tools/haru-relay
   nohup ~/Haru/haru_mlx/.venv/bin/python relay.py --host 192.168.1.102 --port 7900 \
     --native-socket /tmp/haru.sock [--mode mute] [--record-dir ~/apps/m5stack-chan-voice/haru-rec] > /tmp/haru-relay.log 2>&1 &
   ```
   `--host` は実験用LANアドレスにバインドする（`0.0.0.0` は使わない。プロトコル§9）。認証・TLSなし。
3. 端末の電源を入れる（またはタッチで再接続）。画面に `preparing...`（プリフィル数十秒）→ `listening` と出れば会話開始。起動順は不問（端末は2秒間隔で再接続する）。

再起動後の再現手順: 102 の再起動後は 1→2 を実行（自動起動は未設定）。端末は電源投入のみ（Wi-Fi情報は既存ファームのWiFiManagerと同じNVSに保存済み）。

## ビルドと焼き込み

- 端末ファームは Arduino 版と同じ PlatformIO 設定（platform `espressif32@7.0.1`、ライブラリは102の `cores3lite` で解決済みのバージョンに固定）。
- 設定は `firmware/platformio.ini` の `-DHARU_RELAY_HOST/PORT`（中継のアドレス）、`-DHARU_SPK_VOL`（スピーカー音量。AW88298 reg0x0C。エコー対策で調整）。
- ビルド: `cd haru/firmware && pio run -e cores3lite_haru`
- 焼き込み（102にUSB接続、`/dev/cu.usbmodem31201`）: `pio run -e cores3lite_haru -t upload --upload-port /dev/cu.usbmodem31201`。
  - 注意: 102はディスク空きが乏しく（検証時 約200MB）、M5GFXのビルドが `No space left on device` で失敗した。その場合は別のMacでビルドし、`bootloader.bin partitions.bin firmware.bin` を102へコピーして `esptool.py write_flash -z --flash_mode dio --flash_freq 80m --flash_size 16MB 0x0 bootloader.bin 0x8000 partitions.bin 0xe000 boot_app0.bin 0x10000 firmware.bin`（**`--flash_mode dio`**。qioで書くとブートループになる）。
- 既存の `cores3lite` 環境（`~/apps/m5stack-chan-voice/firmware/`）には変更を入れていない。元に戻す・戻す必要がある場合は `firmware/` を `pio run -e cores3lite -t upload` で焼き直す。変更前のバックアップは 102 の `~/apps/m5stack-chan-voice/firmware.bak-20261203/`（`src/` と `platformio.ini`）。

## 確認項目（実機）

1. 話しかけると Haru の日本語応答がスピーカーから鳴る（人間が確認）。
2. 応答中に話しかけたとき、中継ログに `mic voice during Haru speech` が出る（Haruに音声が届いている）。各Haruフレームの行 `frame N ... [HARU SPEAKING] mic_peak=...` に入力ピークも出る。
3. `--record-dir` で `*-mic.wav`（端末が拾った音）と `*-spk.wav`（Haruの出力）が保存される。エコーの有無はこの mic WAV で確認できる。
4. 端末のシリアル（115200）に `mic_peak / spk_peak / buf / ur(underrun) / or(overrun) / rssi` が2秒ごとに出る。
