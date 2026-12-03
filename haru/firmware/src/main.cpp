// M5Stack-chan Voice - Haru-4B 全二重検証用の最小ファーム（BEE-656）
// CoreS3-Lite のマイク/スピーカーを 24kHz・s16 の全二重で動かし、Mac中継(ws://HOST:7900/audio)と音声をやり取りする。
// プロトコル: docs/haru-lan-audio-protocol.md v0.5。対応範囲は 24kHz / mode "full" "mute" のみ。
// 画面は状態の文字表示のみ（アバターは対象外）。タッチで会話の停止/再開。
#include <M5Unified.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <driver/i2s.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/semphr.h>

#ifndef HARU_RELAY_HOST
#define HARU_RELAY_HOST "192.168.1.102"
#endif
#ifndef HARU_RELAY_PORT
#define HARU_RELAY_PORT 7900
#endif
#ifndef HARU_MIC_GAIN
#define HARU_MIC_GAIN 0x1B
#endif
#ifndef HARU_SPK_GAIN_PCT
#define HARU_SPK_GAIN_PCT 100      // 再生音量(%)。ソフトウェアで減衰する（AW88298 reg0x0Cは触らない）
#endif
#ifndef HARU_SPK_VOL
#define HARU_SPK_VOL 0x0064
#endif

static constexpr int RATE = 24000;
static constexpr int CHUNK = 800;                 // 33.3ms
static constexpr int CHUNK_BYTES = CHUNK * 2;
static constexpr int HDR = 8;
static constexpr i2s_port_t PORT = I2S_NUM_1;
static constexpr uint8_t KIND_MIC = 1, KIND_SPK = 2;
static constexpr uint8_t F_OVERRUN = 2, F_MUTED = 4, F_FRAME_END = 8;
static constexpr int RING_SAMPLES = RATE;          // 1秒
static constexpr int MAX_BUF_MS = 400;
static constexpr int SPK_ACTIVE_PEAK = 200;
static constexpr int MUTE_HANGOVER_CHUNKS = 6;     // 約200ms
static constexpr uint8_t ES7210 = 0x40, AW88298 = 0x36, AW9523 = 0x58;

enum Conn { C_DOWN, C_HELLO, C_PREFILL, C_RUN };
static volatile Conn conn = C_DOWN;
static volatile bool wantRun = true;               // タッチで切替
static WebSocketsClient ws;

// ---- 設定（config で上書き）
static volatile int jitterMs = 150;
static volatile bool muteMode = false;

// ---- 再生リング（WSコールバック(loop) → 音声タスク）
static int16_t* ring;
static volatile int rHead = 0, rTail = 0, rCount = 0;  // rCount: サンプル数
static SemaphoreHandle_t ringMx;
static volatile bool frameEndSeen = false;
static volatile bool resyncReq = false;            // 音声タスク→WSコールバック: 再同期の要求（リング操作は後者だけが行う）
static bool discarding = false;                    // 途中フレームの末尾を読み捨て中（loop側のみ）
static bool lastWasFrameEnd = true;                // 直前に受信したSPKメッセージが FRAME_END か（loop側のみ）
static volatile uint32_t underrunStart = 0;        // 下りの途絶（アンダーラン）の開始時刻(ms)。0=途絶なし。stopStreaming()で必ず消す
static volatile uint32_t resumeAt = 0;             // 再同期後の再生再開時刻(ms)。0=未確定
static volatile bool playing = false;
static volatile bool everPlayed = false;
static volatile uint32_t tUp0 = 0;                 // 最初の上りサンプル生成時刻(ms)

// ---- マイク→送信キュー
struct MicChunk { uint8_t d[HDR + CHUNK_BYTES]; };
static QueueHandle_t micQ;
static volatile bool streaming = false;
static volatile uint32_t micIdx = 0;
static volatile uint16_t micSeq = 0;
static volatile bool micOverrunPending = false;

// ---- 統計
static volatile uint32_t stUnderrun = 0, stOverrun = 0, stUnderrunRunMs = 0, stMicPeak = 0, stSpkPeak = 0;
static volatile int stBufMs = 0;
static volatile uint32_t stQDrop = 0;             // 送信キュー満杯で破棄した上りチャンク数
static volatile bool stalledFlag = false;
static String statusLine = "boot";
static String initError;
static String caption;

static void dbg(const char* fmt, ...) {
  char b[160]; va_list a; va_start(a, fmt); vsnprintf(b, sizeof b, fmt, a); va_end(a);
  Serial.print("[HARU] "); Serial.println(b);
}

// ---- コーデック（M5Unified の _microphone/_speaker_enabled_cb_cores3 と同じレジスタ値）
static void es7210_w(uint8_t r, uint8_t v) { M5.In_I2C.writeRegister(ES7210, r, &v, 1, 400000); }
static void aw88298_w(uint8_t r, uint16_t v) { v = __builtin_bswap16(v); M5.In_I2C.writeRegister(AW88298, r, (const uint8_t*)&v, 2, 400000); }

static void codecInit() {
  es7210_w(0x00, 0xFF);
  static const uint8_t d[][2] = {
    {0x00,0x41},{0x01,0x1f},{0x06,0x00},{0x07,0x20},{0x08,0x10},{0x09,0x30},{0x0A,0x30},
    {0x20,0x0a},{0x21,0x2a},{0x22,0x0a},{0x23,0x2a},{0x02,0xC1},{0x04,0x01},{0x05,0x00},{0x11,0x60},
    {0x40,0x42},{0x41,0x70},{0x42,0x70},{0x43,HARU_MIC_GAIN},{0x44,HARU_MIC_GAIN},{0x45,0x00},{0x46,0x00},
    {0x47,0x00},{0x48,0x00},{0x49,0x00},{0x4A,0x00},{0x4B,0x00},{0x4C,0xFF},{0x01,0x14}};
  for (auto& x : d) es7210_w(x[0], x[1]);
  M5.In_I2C.bitOn(AW9523, 0x02, 0b00000100, 400000);   // スピーカーアンプ電源
  static const uint8_t tbl[] = {4,5,6,8,10,11,15,20,22,44};
  size_t i = 0, rate = (RATE + 1102) / 2205;
  while (rate > tbl[i] && ++i < sizeof tbl) {}
  aw88298_w(0x61, 0x0673);
  aw88298_w(0x04, 0x4040);
  aw88298_w(0x05, 0x0008);
  aw88298_w(0x06, (uint16_t)(i | 0x14C0));
  aw88298_w(0x0C, HARU_SPK_VOL);
}

static bool i2sInit() {
  i2s_config_t c = {};
  c.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX | I2S_MODE_RX);
  c.sample_rate = RATE;
  c.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  c.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  c.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  c.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  c.dma_buf_count = 8;
  c.dma_buf_len = 400;            // フレーム単位。8×400=3200フレーム=133ms（RXオーバーフロー対策に余裕を持たせる）
  c.use_apll = false;
  c.tx_desc_auto_clear = true;
  c.fixed_mclk = RATE * 256;
  c.mclk_multiple = I2S_MCLK_MULTIPLE_256;
  esp_err_t e = i2s_driver_install(PORT, &c, 0, nullptr);
  if (e != ESP_OK) { dbg("i2s install fail %d", e); return false; }
  i2s_pin_config_t p = {};
  p.mck_io_num = 0; p.bck_io_num = 34; p.ws_io_num = 33; p.data_out_num = 13; p.data_in_num = 14;
  e = i2s_set_pin(PORT, &p);
  if (e != ESP_OK) { dbg("i2s pin fail %d", e); return false; }
  i2s_zero_dma_buffer(PORT);
  return true;
}

static inline int bufMs() { return rCount * 1000 / RATE; }

static void ringClear() { xSemaphoreTake(ringMx, portMAX_DELAY); rHead = rTail = rCount = 0; xSemaphoreGive(ringMx); }

static void ringPush(const int16_t* s, int n) {
  xSemaphoreTake(ringMx, portMAX_DELAY);
  // 400ms超は古い方から破棄
  int limit = MAX_BUF_MS * RATE / 1000;
  while (rCount + n > limit && rCount > 0) { int drop = min((int)rCount, (int)(rCount + n - limit)); rTail = (rTail + drop) % RING_SAMPLES; rCount -= drop; stOverrun++; }
  for (int i = 0; i < n; i++) { ring[rHead] = s[i]; rHead = (rHead + 1) % RING_SAMPLES; }
  rCount += n;
  xSemaphoreGive(ringMx);
}

// ---- 音声タスク: RX 800フレーム読み → 同量TX（同一クロックでロックステップ）
static void audioTask(void*) {
  static int16_t rx[CHUNK * 2], tx[CHUNK * 2], mono[CHUNK];
  static MicChunk mc;
  int muteLeft = 0;
  for (;;) {
    size_t got = 0;
    i2s_read(PORT, rx, sizeof rx, &got, portMAX_DELAY);
    // 再生用に CHUNK サンプル取り出す
    memset(mono, 0, sizeof mono);
    bool have = false;
    uint32_t now = millis();
    if (streaming) {
      if (!playing) {
        if (!everPlayed) {
          // 会話開始: フレーム0受信済み かつ t_up0 + jitter 経過
          if (frameEndSeen && now >= tUp0 + (uint32_t)jitterMs && rCount >= CHUNK) { playing = true; everPlayed = true; dbg("play start +%dms", (int)(now - tUp0)); }
        } else if (resumeAt && now >= resumeAt && rCount >= CHUNK) {
          // 再同期: 起点フレーム（先頭から全体受信）の FRAME_END から jitter/2 後に、そのフレームの先頭から再開
          playing = true; resumeAt = 0; underrunStart = 0; stUnderrunRunMs = 0; dbg("play resume");
        }
        if (!playing && underrunStart) {   // 待機中も下りの途絶を計測する
          stUnderrunRunMs = now - underrunStart;
          if (stUnderrunRunMs >= 1000) stalledFlag = true;
        }
      }
      if (playing) {
        xSemaphoreTake(ringMx, portMAX_DELAY);
        if (rCount >= CHUNK) {
          for (int i = 0; i < CHUNK; i++) { mono[i] = ring[rTail]; rTail = (rTail + 1) % RING_SAMPLES; }
          rCount -= CHUNK; have = true;
        }
        xSemaphoreGive(ringMx);
        if (!have) {
          stUnderrun++; playing = false; resyncReq = true;   // アンダーラン: 再生停止して再同期を要求
          underrunStart = now; stUnderrunRunMs = 0;
        }
      }
    }
    int sp = 0;
    for (int i = 0; i < CHUNK; i++) { int a = abs((int)mono[i]); if (a > sp) sp = a; tx[2*i] = tx[2*i+1] = (int16_t)((int)mono[i] * HARU_SPK_GAIN_PCT / 100); }
    stSpkPeak = sp;
    stBufMs = bufMs();
    size_t wr = 0;
    i2s_write(PORT, tx, sizeof tx, &wr, portMAX_DELAY);
    // 上り生成
    if (!streaming) continue;
    int mp = 0;
    for (int i = 0; i < CHUNK; i++) { mono[i] = rx[2*i]; int a = abs((int)mono[i]); if (a > mp) mp = a; }
    uint8_t flags = 0;
    if (muteMode) {
      if (sp >= SPK_ACTIVE_PEAK) muteLeft = MUTE_HANGOVER_CHUNKS; else if (muteLeft > 0) muteLeft--;
      if (muteLeft > 0) { memset(mono, 0, sizeof mono); flags |= F_MUTED; }
    }
    stMicPeak = mp;
    if (micOverrunPending) { flags |= F_OVERRUN; micOverrunPending = false; }
    mc.d[0] = KIND_MIC; mc.d[1] = flags;
    uint16_t sq = micSeq++; memcpy(mc.d + 2, &sq, 2);
    uint32_t idx = micIdx; memcpy(mc.d + 4, &idx, 4);
    memcpy(mc.d + HDR, mono, CHUNK_BYTES);
    micIdx += CHUNK;
    if (xQueueSend(micQ, &mc, 0) != pdTRUE) { micOverrunPending = true; stQDrop++; }   // 滞留させず破棄（sample_idxが飛ぶ）
  }
}

// ---- WebSocket
static void sendJson(JsonDocument& d) { String s; serializeJson(d, s); ws.sendTXT(s); }

static void sendHello() {
  JsonDocument d;
  d["t"] = "hello"; d["proto"] = 1; d["device_id"] = "cores3lite"; d["fw"] = "haru-0.1";
  d["rates"][0] = 24000; d["modes"][0] = "full"; d["modes"][1] = "mute"; d["chunk_samples"] = CHUNK;
  sendJson(d);
}

static void stopStreaming() {
  streaming = false; playing = false; everPlayed = false; frameEndSeen = false; resyncReq = false; discarding = false; lastWasFrameEnd = true; resumeAt = 0; underrunStart = 0; stUnderrunRunMs = 0; stalledFlag = false; ringClear();
  MicChunk tmp; while (xQueueReceive(micQ, &tmp, 0) == pdTRUE) {}
}

// タップ停止（BEE-666）: 中継へ interrupt を送り、端末に溜まっている再生音声を破棄する。
// 再生は止めて resyncReq を立て、次のSPKメッセージで途中フレームの読み捨て→次の完全なフレームから再開する（§6.1 の再同期と同じ手順）。
// 中継は打ち切り後、ユーザーが話すまで無音のフレームを送る。
// 会話終了ボタン（画面右下）。会話中、この領域のタップは interrupt ではなく stop（会話終了）にする。
static constexpr int END_BTN_X = 240, END_BTN_Y = 190;
static inline bool inEndButton(int x, int y) { return x >= END_BTN_X && y >= END_BTN_Y; }

static void interruptPlayback() {
  JsonDocument s; s["t"] = "interrupt"; sendJson(s);
  playing = false; resumeAt = 0; underrunStart = 0; stUnderrunRunMs = 0; resyncReq = true;
  ringClear();
  dbg("tap: interrupt");
}

static void onText(const char* p, size_t n) {
  JsonDocument d;
  if (deserializeJson(d, p, n)) return;
  const char* t = d["t"] | "";
  if (!strcmp(t, "config")) {
    jitterMs = d["jitter_ms"] | 150;
    muteMode = !strcmp(d["mode"] | "full", "mute");
    dbg("config: jitter=%d mode=%s", (int)jitterMs, muteMode ? "mute" : "full");
    JsonDocument s; s["t"] = "start"; s["language"] = "ja"; sendJson(s);
    conn = C_PREFILL; statusLine = "preparing...";
  } else if (!strcmp(t, "ready")) {
    dbg("ready (prefill %d ms)", (int)(d["prefill_ms"] | 0));
    stopStreaming();
    micIdx = 0; micSeq = 0; micOverrunPending = false; stalledFlag = false;
    tUp0 = millis();            // 最初の上りサンプル生成時刻（≒RX開始）
    streaming = true; conn = C_RUN; statusLine = "listening";
  } else if (!strcmp(t, "text")) {
    caption = (const char*)(d["text"] | "");
    dbg("haru: %s", caption.c_str());
  } else if (!strcmp(t, "error")) {
    dbg("relay error: %s %s", (const char*)(d["code"] | ""), (const char*)(d["message"] | ""));
    statusLine = String("error: ") + (const char*)(d["code"] | "");
    if (d["fatal"] | false) { stopStreaming(); conn = C_DOWN; ws.disconnect(); }
  }
}

static void onWs(WStype_t type, uint8_t* p, size_t n) {
  switch (type) {
    case WStype_CONNECTED: dbg("ws connected"); conn = C_HELLO; statusLine = "hello"; sendHello(); break;
    case WStype_DISCONNECTED: if (conn != C_DOWN) dbg("ws disconnected"); stopStreaming(); conn = C_DOWN; if (statusLine.indexOf("error") < 0) statusLine = "disconnected"; break;
    case WStype_TEXT: onText((const char*)p, n); break;
    case WStype_BIN:
      if (n > HDR && p[0] == KIND_SPK && streaming) {
        bool fe = p[1] & F_FRAME_END;
        if (resyncReq) {   // アンダーランからの再同期（§6.1）: バッファを空にし、途中フレームなら次のFRAME_ENDまで読み捨てる
          resyncReq = false; ringClear(); frameEndSeen = false; resumeAt = 0;
          discarding = !lastWasFrameEnd;
          dbg("resync: discard_partial=%d", (int)discarding);
        }
        lastWasFrameEnd = fe;
        if (discarding) { if (fe) discarding = false; break; }   // 途中フレームの末尾（FRAME_ENDを含む）は捨てる
        ringPush((const int16_t*)(p + HDR), (n - HDR) / 2);
        if (fe) {
          frameEndSeen = true;
          // 再同期中で、起点フレームの先頭から全体を受信した最初のFRAME_END → jitter/2 後に再生再開
          if (everPlayed && !playing && !resumeAt) resumeAt = millis() + (uint32_t)jitterMs / 2;
        }
      }
      break;
    default: break;
  }
}

static void drawStatus() {
  static uint32_t last = 0; if (millis() - last < 500) return; last = millis();
  M5.Display.startWrite();
  M5.Display.fillScreen(TFT_BLACK);
  M5.Display.setTextColor(TFT_WHITE); M5.Display.setTextSize(2);
  M5.Display.setCursor(4, 4); M5.Display.print("Haru-4B duplex");
  M5.Display.setCursor(4, 30); M5.Display.print(statusLine);
  M5.Display.setCursor(4, 56); M5.Display.printf("mic %5u spk %5u", (unsigned)stMicPeak, (unsigned)stSpkPeak);
  M5.Display.setCursor(4, 82); M5.Display.printf("buf %dms ur %u", (int)stBufMs, (unsigned)stUnderrun);
  M5.Display.setCursor(4, 108); M5.Display.printf("rssi %d %s", WiFi.RSSI(), muteMode ? "mute" : "full");
  M5.Display.setCursor(4, 134); M5.Display.print(!wantRun ? "touch: start" : (conn == C_RUN ? "tap: stop Haru" : "touch: stop"));
  if (conn == C_RUN) {   // 会話終了ボタン
    M5.Display.drawRect(END_BTN_X, END_BTN_Y, 320 - END_BTN_X, 240 - END_BTN_Y, TFT_WHITE);
    M5.Display.setCursor(END_BTN_X + 14, END_BTN_Y + 16); M5.Display.print("END");
  }
  M5.Display.endWrite();
}

void setup() {
  auto cfg = M5.config();
  cfg.internal_mic = false; cfg.internal_spk = false;   // M5.Mic/M5.Speaker は使わない（I2Sを占有するため）
  M5.begin(cfg);
  M5.Display.setRotation(1);
  Serial.begin(115200);
  initError = "";
  ring = (int16_t*)ps_malloc(RING_SAMPLES * sizeof(int16_t));
  ringMx = xSemaphoreCreateMutex();
  micQ = xQueueCreate(8, sizeof(MicChunk));
  if (!ring || !ringMx || !micQ) initError = "alloc fail";
  statusLine = "wifi..."; drawStatus();
  WiFi.mode(WIFI_STA);
  WiFiManager wm;
  wm.autoConnect("M5Stack-chan-Voice");
  WiFi.setSleep(false);
  dbg("wifi %s", WiFi.status() == WL_CONNECTED ? "ok" : "ng");
  if (initError.isEmpty()) {
    codecInit();
    if (!i2sInit()) initError = "i2s init fail";
    else if (xTaskCreatePinnedToCore(audioTask, "audio", 8192, nullptr, 10, nullptr, 1) != pdPASS) initError = "audio task fail";
  }
  if (!initError.isEmpty()) {   // 初期化に失敗したら接続せず、理由を画面とシリアルに残す
    statusLine = "INIT: " + initError; wantRun = false;
    dbg("init failed: %s (not connecting)", initError.c_str());
    return;
  }
  ws.onEvent(onWs);
  ws.setReconnectInterval(2000);
  ws.enableHeartbeat(2000, 3000, 2);   // 2秒ごとにping、3秒×2回応答がなければ切断（≒6秒）
  ws.begin(HARU_RELAY_HOST, HARU_RELAY_PORT, "/audio");
  statusLine = "connecting";
}

void loop() {
  M5.update();
  if (!initError.isEmpty()) { drawStatus(); delay(100); return; }   // 初期化失敗: 状態表示のみ
  ws.loop();
  // 上りキューを送信
  static MicChunk mc;
  int sent = 0;
  while (conn == C_RUN && sent < 4 && xQueueReceive(micQ, &mc, 0) == pdTRUE) { ws.sendBIN(mc.d, sizeof mc.d); sent++; }
  // 端末起点の復帰（下りの停滞）
  if (stalledFlag) {
    stalledFlag = false;
    JsonDocument e; e["t"] = "error"; e["code"] = "stalled"; e["fatal"] = true; sendJson(e);
    dbg("stalled -> reconnect"); stopStreaming(); ws.disconnect(); delay(500); ws.begin(HARU_RELAY_HOST, HARU_RELAY_PORT, "/audio");
  }
  static uint32_t lastStats = 0;
  if (conn == C_RUN && millis() - lastStats > 2000) {
    lastStats = millis();
    JsonDocument s; s["t"] = "stats"; s["underrun"] = (uint32_t)stUnderrun; s["underrun_run_ms"] = (uint32_t)stUnderrunRunMs;
    s["overrun"] = (uint32_t)stOverrun; s["buf_ms"] = (int)stBufMs; s["rssi"] = WiFi.RSSI(); s["uptime_ms"] = millis();
    sendJson(s);
    uint32_t el = millis() - tUp0;
    dbg("mic_peak=%u spk_peak=%u buf=%dms ur=%u or=%u rssi=%d mic_rate=%u Hz qdrop=%u", (unsigned)stMicPeak, (unsigned)stSpkPeak, (int)stBufMs, (unsigned)stUnderrun, (unsigned)stOverrun, WiFi.RSSI(),
        el ? (unsigned)((uint64_t)micIdx * 1000 / el) : 0u, (unsigned)stQDrop);
  }
  // タッチ: 会話中（C_RUN）は Haru の発話を止める（interrupt）。会話中以外は従来どおり停止/再開
  if (M5.Touch.getCount() > 0 && M5.Touch.getDetail().wasPressed()) {
    auto td = M5.Touch.getDetail();
    if (conn == C_RUN && !inEndButton(td.x, td.y)) { interruptPlayback(); drawStatus(); delay(1); return; }   // 右下以外: Haruを止める
    wantRun = !wantRun;   // 会話中の右下（END）または会話中以外: 従来の停止/再開
    if (!wantRun) { JsonDocument s; s["t"] = "stop"; s["reason"] = "touch"; if (conn != C_DOWN) sendJson(s); stopStreaming(); ws.disconnect(); conn = C_DOWN; statusLine = "stopped"; }
    else { ws.begin(HARU_RELAY_HOST, HARU_RELAY_PORT, "/audio"); statusLine = "connecting"; }
  }
  drawStatus();
  delay(1);
}
