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

比較結果と実測が必要な項目は [`docs/haru-comparison.md`](../docs/haru-comparison.md) に集約する。

## 実装範囲と未実装

- 実装: 24kHz、モード `full`（全二重）/ `mute`（Haru発話中は端末が上りをゼロにする。エコー対策C）、ジッタバッファ（再生開始 = 最初の上りサンプル + `jitter_ms`、アンダーラン後は途中フレームを読み捨て、次の完全なフレームの FRAME_END から `jitter_ms/2` 後に再開）、MIC欠落補填（200ms以下）、有効MIC無入力1秒・古さ500ms超・古さ200ms超が2秒継続（古さは直近10秒の最小を基準）・欠落200ms超で `resync`、端末起点の `stalled`、1端末のみ（`busy`）、ハートビートによる切断検知と自動再接続（2秒間隔）
- 未実装（Stage 4 以降）: 16kHz フォールバック、`ptt` 半二重、端末側AEC、追いつきモード、`ping/pong` JSON（WebSocket の ping/pong で代替）

## 起動手順（Mac mini .102）

1. Haru の native サーバーを起動（既に起動していればそのまま。**接続クライアントは1つだけ**なので、Haru.app やブラウザ版が接続中だと中継は `prefill_failed`/切断になる）:
   ```bash
   nohup ~/Haru/haru_mlx/.venv/bin/python -m haru_mlx.native --language ja \
     --model higurashi-ai/Haru-4B --quantize none --socket /tmp/haru.sock > /tmp/haru-native.log 2>&1 &
   ```
   ※ 102では BEE-654 起動分が `$TMPDIR/haru.sock`（`/var/folders/.../T/haru.sock`）にある。`--native-socket` をそれに合わせる。
2. 中継を起動（Haruのvenvにはnumpyがある。追加インストール不要）。**基本コマンド**:
   ```bash
   cd ~/apps/m5stack-chan-voice/tools/haru-relay
   nohup ~/Haru/haru_mlx/.venv/bin/python relay.py --host 192.168.1.102 --port 7900 \
     --native-socket /tmp/haru.sock > ~/apps/m5stack-chan-voice/logs/haru-relay.log 2>&1 &
   echo $! > ~/apps/m5stack-chan-voice/logs/relay.pid
   ```
   **既定は `mute`**（Haru発話中は端末が上りをゼロにする。エコーループ回避。応答中の割り込みは不可）。端末が `mute` に対応しなければ `proto_mismatch` で拒否する。**任意オプション**（基本コマンドに足す）: `--mode full`（全二重。**中継側エコー抑圧（`relay/aec.py`、BEE-658）が既定で有効**。`mic_aec.wav` に抑圧後の上りも保存）、`--no-aec`（full で抑圧を切る。抑圧前の比較用）、`--record-dir DIR`（mic/spk WAV と `*-trace.csv` を保存）、`--record-max-mb N`（録音の上限。既定64MB/セッション。超えたら録音だけ止まる）。
   - 停止: `kill $(cat ~/apps/m5stack-chan-voice/logs/relay.pid)`。録音を止めるだけなら `--record-dir` なしで再起動。録音は音声が残るので、検証後に `DIR` を削除する。
   - `--host` は実験用LANアドレスにバインドする（`0.0.0.0` は使わない）。認証・TLSなしの平文 `ws://` で、**信頼できる実験用LAN内に限る**（プロトコル§9。ルーターでポート7900を外部公開しない。共有LAN・ゲストWi-Fiでは使わない）。
   - 中継の期限: 端末/nativeへの書き込みが3秒詰まる、または受信キューが256チャンク（約8.5秒）を超えると、そのセッションを切って枠を解放する。`hello` 10秒、`start` 30秒、プリフィル120秒、有効なMICチャンクが1秒届かなければ `resync`（ping/stats では延長しない）。端末が切れる・タイムアウトすると唯一のセッション枠は解放され、次の端末が接続できる。
3. 端末の電源を入れる（またはタッチで再接続）。画面に `preparing...`（プリフィル）→ `listening` と出れば会話開始。起動順は不問（端末は2秒間隔で再接続する）。

再起動後の再現手順: 常駐化（下記「常駐化（launchd）」）をインストール済みなら 102 の再起動後は何も不要。未インストールなら 1→2 を手動で実行。端末は電源投入のみ（Wi-Fi情報は既存ファームのWiFiManagerと同じNVSに保存済み）。2026-12-03 に 102 が再起動した後、この手順で再接続できることを確認した。

## 常駐化（launchd・自動起動、BEE-661）

native サーバーと中継を LaunchAgent（`com.haru.native` / `com.haru.relay`）として常駐させる。定義は `haru/launchd/`。`KeepAlive` で異常終了時に自動再起動（`ThrottleInterval` 10秒）。中継は native のソケットができるまで最大300秒待ってから起動し（起動順。できなければログに理由を出して終了し、launchd が再試行する）、端末は2秒間隔で再接続する。

### 前提（102で1回だけ）
- LaunchAgent は**ユーザーのログイン後**に起動する。再起動後に人が操作しなくてよいよう、102 で **自動ログイン**（システム設定 > ユーザとグループ）を有効にする（FileVault有効だと自動ログインできない）。
- Haru の venv は `~/Haru/haru_mlx/.venv`、リポジトリは任意の場所でよい（スクリプトは自身の位置から中継を探す）。

### インストールと設定
```bash
cd <リポジトリ>/haru/launchd
./haru-service.sh install      # ~/.config/haru/haru.env を作成（既存なら触らない）→ plist生成 → 登録・起動
```
設定は `~/.config/haru/haru.env`（雛形 `haru.env.example`、Git管理外）。`HARU_RELAY_MODE`（**既定 `mute`**。`full` への変更は実機での全二重確認の結論に従う）、`HARU_REFERENCE_PATH`（参照音声。空白を含むパスも可）、`HARU_RELAY_EXTRA_ARGS`（`--no-aec` など空白を含まないオプション）、バインドアドレス、ポート、ログ先を変える。変更後は `./haru-service.sh restart`（plist も設定から作り直すので、ログ先の変更も反映される）。参照音声は従来どおり `relay/relay.local.json` でも指定できる。常駐では `--record-dir` を付けない（音声が残る）。

### 手動起動からの切り替え（稼働中の nohup 起動分がある場合）
手動の native / 中継が動いたまま `install` すると、中継は 7900 をバインドできず、native はソケット使用中として起動しない（launchd が10秒ごとに再試行し続ける）。先に手動分だけを止める:
```bash
lsof -nP -iTCP:7900 -sTCP:LISTEN        # 手動の中継のPIDを確認（relay.py であること）
lsof -U | grep haru.sock                 # native / 中継が使うソケットとPIDを確認（native は haru_mlx.native であること）
kill <中継のPID> <nativeのPID>           # 確認したPIDだけを個別に止める。pkill や名前一括では止めない
lsof -nP -iTCP:7900 -sTCP:LISTEN; lsof -U | grep haru.sock   # 何も出ないことを確認
./haru-service.sh install
```
作業の前後で `lsof -nP -iTCP -sTCP:LISTEN` を保存して比較し、7900 以外（7997/7998/8000/11434 等）が変わっていないことを確認する。native ラッパーは、別プロセスが使用中のソケットは削除せず終了する。

### 操作
| 目的 | コマンド |
|---|---|
| 状態確認（プロセス・終了コード・7900 listen・ソケット） | `./haru-service.sh status` |
| ログ確認 | `./haru-service.sh logs`（`~/Library/Logs/haru/native.log`, `relay.log`） |
| 再起動（設定反映） | `./haru-service.sh restart` |
| 一時停止（手動起動やHaru.app利用の前に） | `./haru-service.sh stop`（登録を解除する。再開は `start`。次回ログインでは再び起動する） |
| 常駐を無効化して手動起動に戻す | `./haru-service.sh uninstall` → 上の「起動手順」1→2 を使う |

プロセスを `kill` しただけでは数秒で自動再起動する。止めるときは `stop` を使う。

### Haru.app・ブラウザ版との競合ルール
native サーバーは**同時に1クライアント**しか受け付けない。常駐中に Haru.app やブラウザ版を使うと、中継の接続が `prefill_failed`/切断になるか、逆にアプリ側が接続できない。
- Haru.app / ブラウザ版を使う前に必ず `./haru-service.sh stop`、使い終わったら `./haru-service.sh start`（またはログアウト/再起動）。
- 端末（CoreS3-Lite）を使うときは Haru.app / ブラウザ版を閉じる。
- 既存の STT→LLM→TTS 系サービス（7997/7998/8000/11434 等）には触れない。ロールバック先として残す。

### 確認結果の記録（BEE-661）
- 作成環境のMacは `.101` で、`.102` の再起動試験はできていない（下記は未実施）。`.101` ではダミーの Python で install → 中継 kill 後のPID更新 → stop/start → ログ先変更の restart → uninstall を確認済み。受入確認は 102 で: (1) `install` → (2) 102 を再起動し、操作なしで端末が `listening` になること (3) 中継のPIDを `status` で確認して `kill <PID>` し、PIDが変わって自動再起動し端末が再接続すること (5) `stop` → `start`、`uninstall` → 手動起動で戻れること (4) 作業前後で `lsof -nP -iTCP -sTCP:LISTEN` を比較し既存ポートが変わらないこと。

## 参照音声を固定する（Mac側）

中継の `relay.py` と同じディレクトリに `relay.local.json` を作成します。このファイルはGit管理外です。

```json
{
  "reference_path": "/absolute/path/to/voice.flac"
}
```

参照ファイルには利用権限のある音声を指定します。同じ起動コマンドで再起動すれば、以後のセッションに明示的な参照音声が渡ります。一時的に上書きしたい場合は `--reference-path /absolute/path/to/voice.flac` を指定します。設定も引数もない場合は、従来どおりnativeの既定値を使います。指定先が存在しない・読み取れない・空の場合は、中継の起動時にエラーになります。CoreS3側から参照パスは指定できません。ファームウェアの更新は不要です。

## ビルドと焼き込み（標準手順）

- 端末ファームは Arduino 版と同じ PlatformIO 設定（platform `espressif32@7.0.1`、ライブラリは102の `cores3lite` で解決済みのバージョンに固定、`flash_mode = dio`）。
- 設定は `firmware/platformio.ini` の `-DHARU_RELAY_HOST/PORT`（中継のアドレス）、`-DHARU_SPK_GAIN_PCT`（再生音量(%)。ソフトウェア減衰。現行35）、`-DHARU_SPK_VOL`（AW88298 reg0x0C。M5Unified既定 0x0064 のまま。下位バイトを変えても音量は下がらなかった）、`-DHARU_MIC_GAIN`（ES7210 reg0x43/0x44）。
- 102上で（USB接続、`/dev/cu.usbmodem31201`）:
  ```bash
  cd ~/apps/m5stack-chan-voice/firmware_haru
  ~/Library/Python/3.9/bin/pio run -e cores3lite_haru -t upload --upload-port /dev/cu.usbmodem31201
  ```
  この手順でビルド・書き込み・起動を確認済み（2026-12-03、`dio`）。`qio` で書くとブートループになる。
- 102のディスク空きが足りない場合（検証中に一時 約200MBまで逼迫し、M5GFXのビルドが `No space left on device` で失敗した）は、別のMacでビルドして転送する:
  ```bash
  pio run -e cores3lite_haru            # 別Mac。生成物: .pio/build/cores3lite_haru/{bootloader,partitions,firmware}.bin
  B=~/.platformio/packages/framework-arduinoespressif32/tools/partitions/boot_app0.bin   # 別Macの PlatformIO パッケージ内
  scp .pio/build/cores3lite_haru/{bootloader,partitions,firmware}.bin $B 192.168.1.102:/tmp/
  ssh 192.168.1.102 'python3 ~/.platformio/packages/tool-esptoolpy/esptool.py --chip esp32s3 --port /dev/cu.usbmodem31201 --baud 921600 write_flash -z --flash_mode dio --flash_freq 80m --flash_size 16MB 0x0 /tmp/bootloader.bin 0x8000 /tmp/partitions.bin 0xe000 /tmp/boot_app0.bin 0x10000 /tmp/firmware.bin'
  ```
- 既存の `cores3lite` 環境（`~/apps/m5stack-chan-voice/firmware/`）には変更を入れていない（`src/` と `platformio.ini` はバックアップ `firmware.bak-20261203/` と同一。変更後に `pio run -e cores3lite` が成功することを102で確認済み）。戻す場合は `firmware/` で `pio run -e cores3lite -t upload`。

## 実機での確認手順（人間が行う）

1. **応答が聞こえるか（mute）**: 中継を `--record-dir ~/apps/m5stack-chan-voice/haru-rec` で起動 → 端末に話しかける → 日本語の応答がスピーカーから聞こえるか。
2. **応答中の発話の到達（full。BEE-658 のエコー対策後に再検証）**: 中継を `--mode full --record-dir ...` で起動し、(a) 応答中に何も話さない、(b) 応答中に既知の短い言葉（例「ストップ」）を話す、を各30秒以上行い、それぞれ別の trace を取る（セッションごとに `*-trace.csv`）。
   ```bash
   python3 ~/apps/m5stack-chan-voice/tools/haru-relay/analyze.py ~/apps/m5stack-chan-voice/haru-rec/<日時>-trace.csv
   ```
   `analyze.py` は（固定の `jitter_ms` を前提とした**推定**で）端末がHaruの出力サンプル s を再生している間（上りの idx ≒ s + jitter×24）に nativeへ渡した上り音声を集計する。ピーク・非飽和チャンク率は**スピーカーからの回り込みも含む診断用の指標**で、これだけでは人の発話の証拠にならない（エコーと発話者の声の分離は BEE-658）。飽和率が高い場合はハウリング。`mic_sent` 行の時刻・idx と `*-mic.wav` を突き合わせて確認できる。
3. 端末のシリアル（115200）に `mic_peak / spk_peak / buf / ur(underrun) / or(overrun) / rssi / mic_rate / qdrop` が2秒ごとに出る（`mic_rate` が約24000でなければI2Sがオーバーフローしている）。

### 中継側エコー抑圧（BEE-658、`relay/aec.py`）
- 方式: 中継が知っている下り（Haru出力）を参照に、分割ブロック周波数領域の適応フィルタ（PBFDAF/NLMS系、16×33ms=533msの経路、numpyのみ、約0.25ms/チャンク）で線形エコーを引き、残差が推定エコーに比べて十分小さい（エコーのみ。近端音声が混ざると残差が大きくなり通す）チャンクは残留エコー抑圧で絞る。端末の変更なし。参照の時間軸は上りidx ≒ 下りs + jitter×24（`analyze.py` と同じ）。
- シミュレーション（遅延・反射・非線形つきエコー）: 収束後のエコーは約35dB低減、近端音声（応答中の発話）は通過（`test_aec.py`）。**実機の効果は未確認**（Tak の確認待ち）。
- 限界: 収束に数秒の下りが必要（開始直後の数秒は回り込みが残りうる）。スピーカーの強い非線形や、端末のアンダーランによる時間軸のずれは抑えきれない。足りなければ端末側AEC（esp-sr AFE）を別Issueで検討。
- 実機確認手順: `--mode full --record-dir DIR` で起動し、(a) 応答中に何も話さない（Haruが黙るか）、(b) 応答中に既知の短い言葉（例「ストップ」）を話す。**割り込みの判定はログ（`mic voice sent to native during Haru speech`）だけにしない**（残留エコーでも、飽和せずピーク1000以上なら出る）。(b) では、話した時刻付近の `*-mic_aec.wav`（nativeへ送った音）を聞いて語が聞き取れることを確認し、(a) の同区間（語が聞こえないこと）と比べる。`--no-aec` でも同じ2試行を行い、`analyze.py` の「抑圧前→抑圧後」と比較する。`*-mic.wav`（抑圧前）と `mic_aec.wav` は同じチャンクが対で記録される。

### 検証で分かったこと（2026-12-03、`full`）
- 全二重でスピーカーをそのまま鳴らすと、Haruの発話中に端末のマイクへ音が回り込む（`analyze.py`: Haru発話中のマイクピーク中央値 約10700、無音中 約40。約1.8kHzのハウリング）。`mic_peak` が32768に張り付き、Haru が自分の声に反応して発話し続ける。
- マイクゲイン（`0x1B`→`0x14`）とスピーカー音量（`0x40`→`0x30`）を下げても回り込みは残った。エコー対策なしの `full` は割り込み検証に使えず、`mute`（Haru発話中は上りをゼロ）か端末側AECが必要。
- I2S DMA が小さい（6×160）と、RXオーバーフローで実効レートが約23.7kHzに落ちた。8×400 にして約24.0kHzになった。

### 実機結果（Takさん、2026-12-03）
- `mute`: Haru-4B の日本語応答が CoreS3-Lite のスピーカーから聞こえた（「想像以上に自然な音声」）。ループなしで安定。ただし Haru 発話中は上りがゼロのため割り込みは不可（仕様）。
- `full`: Haruが黙らないエコーループが発生（`mic voice sent to native during Haru speech` 2820件、`mic_peak` 飽和）。`full` で確認できたのは上りPCMが native に届くことまで。応答中の人の発話をエコーと区別して確認する作業・エコー対策は BEE-658 に引き継ぎ。
- 音量: 当初の `HARU_SPK_VOL` 変更では下がらなかったため、`HARU_SPK_GAIN_PCT` で調整する（現行35。まだ大きければ下げる）。

## 自発発話の安全装置（BEE-665、`relay/relay.py`）

**背景**: ユーザーが何も話さなくても、Haru-4B は自分から話し続ける。native サーバーへ直接（中継なしで）デジタル無音を実時間で送っても、約18秒しゃべった（自己紹介のような内容。同じ条件で2回とも同一）。微小ノイズ（f32で標準偏差0.002）を入れると45秒間とぎれとぎれに話し続けた（「もしもし聞こえてますか」等）。原因は中継ではなく Haru モデル側で、`mute` の無音送出でも起きる。

**動き**: 「ユーザーの声が無いまま Haru が話した累積秒数」（下りの発話中フレームの合計）が上限に達すると、その時点から Haru の音声を**無音に置き換えて**端末へ送る（フレームの拍は保つ。セッションは切らない）。**ユーザーが話すまで再開しない**。Haru が黙っている間に、飽和していない声（ピーク `VOICE_PEAK`=1000 以上）が `resume_voice_ms` 連続すると、カウントを0に戻して再生も再開する。再生中の回り込み（full）では戻さない。ログは `SPEECH GUARD: ...`（作動）と `speech guard released: ...`（解除）。`--record-dir` 指定時は trace に `speech_guard_cut` / `speech_guard_release` が残る。作動中も Haru のテキスト(`text`)は端末へ送り続ける。モデルは内部で話し続けているため、解除直後は Haru が発話の途中から応答することがある。

| 設定 | 既定 | relay.local.json | CLI |
|---|---|---|---|
| 累積発話の上限（秒。0で無効） | 15 | `max_unprompted_speech_s` | `--max-unprompted-speech` |
| 声が連続してこの時間続いたら解除（ms。0超。0は不可。マイク欠落を挟むと連続は途切れる） | 300 | `resume_voice_ms` | `--resume-voice-ms` |

優先順位は CLI > `relay.local.json` > 既定。端末（START）からは変更できない。例:

```json
{ "max_unprompted_speech_s": 10, "resume_voice_ms": 300 }
```

初期値15秒の根拠: 無音入力での自発発話は、約0.3〜7秒の発話が間をあけて続き、最初の約18秒で累積約14秒（連続した1回の発話は最長約7秒）。15秒なら、短い質問への1〜数秒の応答は通り、自発発話は最初の約20秒で止まる。最終値は人間が決める。

## 画面タップで Haru を止める（BEE-666）

**操作**: Haru が話している最中（画面に `listening`、下部に `touch: stop Haru`）に **CoreS3 の画面をタップ**すると、スピーカーからの音がすぐ止まる。その後、普通に話しかければ Haru が答える。Haru が話していないときのタップは無視される（エラー・切断なし）。`mute` が既定なので、Haru の発話中は端末のマイクがゼロになる。割り込みは音声ではなくタップで行う（BEE-662）。

**動き**: 端末が `{"t":"interrupt"}` を中継へ送り（通信仕様 §5.4、v0.6 で追加）、同時に端末内の再生バッファを破棄して再生を止める。中継は以降の Haru 音声を無音に置き換え、Haru のセッションを作り直す。ログは中継に `INTERRUPT: ...`（作動）、`interrupt: Haru session restarted (prefill N ms)`（作り直し完了）、`interrupt ignored (...)`（Haru が話していない）、端末シリアルに `tap: interrupt`。`--record-dir` 指定時は trace に `interrupt` が残る。

**変更点**: 会話中（`listening`）のタップは、従来の「会話停止」ではなく「Haru を止める」になった。**会話を終えるときは、画面右下の `END` ボタン（x≥240, y≥190）をタップ**（従来の停止と同じ。もう一度タップで再接続）。会話中以外（接続中・準備中・停止中）のタップは従来どおり停止／再開。

**interrupt 後の動き（Haru のセッション作り直し）**: native には応答だけを止める手段がないため、タップすると中継は Haru のセッションを作り直す（旧接続を閉じ、再接続して START し直す）。**プリフィル（数十秒）が終わるまで Haru は応答しない**。その間、端末には無音を送り続け（WebSocket は維持）、話しかけた音声は10秒分まで保持して、準備完了後に Haru へ渡す（10秒より前の発話は失われる）。旧応答は二度と再生されず、**会話の文脈は失われる**。native が受理しない間は最大20秒再試行し、失敗・プリフィル超過（120秒）では端末が切断され自動で再接続する。

**注意**: 端末ファームの更新（焼き込み）が必要。ファームのみ旧版の場合は変化なし。旧版の中継に新ファームをつないでも切断はしない（止まらないだけ）。
