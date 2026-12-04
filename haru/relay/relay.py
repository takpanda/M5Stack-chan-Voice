#!/usr/bin/env python3
"""CoreS3-Lite <-> Haru-4B 中継プログラム（docs/haru-lan-audio-protocol.md v0.5 の最小実装）。

端末(WebSocket, ws://, 24kHz s16le mono) と Haru MLX native サーバー(Unixソケット,
48kHz float32) の間で音声を中継する。標準ライブラリ + numpy のみ（Haruのvenvで動く）。

  ~/Haru/haru_mlx/.venv/bin/python relay.py --host 192.168.1.102 --port 7900 \
      --native-socket /tmp/haru.sock

実装範囲（Stage 3 最小）:
  - 24kHz のみ（16kHzフォールバックは未実装。hello の rates に 24000 が無ければ proto_mismatch）
  - 1端末1セッション（2台目は busy）
  - MICの欠落補填（max_gap_ms 以下）/ 欠落が大きい・1秒無入力・古さ過大は resync
  - ログ: 各Haruフレームについて、直前の入力ピーク・Haruが発話中かを出力（割り込み確認用）
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import struct
import time
import wave
from pathlib import Path
from typing import Any
import collections
import csv

import numpy as np

from aec import EchoCanceller

log = logging.getLogger("haru_relay")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PROTO = 1
RATE = 24000
CHUNK = 800  # 33.3ms
FRAME_SAMPLES = 3200
KIND_MIC, KIND_SPK = 0x01, 0x02
F_PLC, F_OVERRUN, F_MUTED, F_FRAME_END = 1, 2, 4, 8
MAX_GAP_MS = 200
JITTER_MS = 150
MAX_STALE_MS = 500
SEND_TIMEOUT_S = 3.0          # 端末/nativeへの書き込み（drain）の期限。詰まったらセッションを切って枠を解放
CLOSE_TIMEOUT_S = 1.0
INBOX_MAX = 256               # 受信キューの上限（MICチャンク約8.5秒分）。超えたら接続を切る
MIC_TIMEOUT_S = 1.0           # 有効なMICチャンクが届かない時間の上限（制御メッセージでは延長しない）
STALE_SUSTAIN_S = 2.0         # 古さ>STALE_SOFT_MS がこの時間続いたら再開始（§6.3）
STALE_SOFT_MS = 200
STALE_WINDOW_S = 10.0         # 古さの基準（直近の最小オフセット）の窓
HELLO_TIMEOUT_S = 10.0        # 接続直後〜hello / start までの各段階の期限
START_TIMEOUT_S = 30.0
PREFILL_TIMEOUT_S = 120.0     # nativeのプリフィル（実測 数十秒）
RECORD_MAX_MB = 64            # --record-dir の上限（WAV+trace の合計）
CLIP_LEVEL = 32000            # このレベル以上を飽和サンプルとみなす
SATURATED_PCT = 5.0           # 1チャンクの飽和サンプル率がこれ以上なら「飽和」（発話とは数えない）
VOICE_PEAK = 1000             # 飽和していないチャンクのピークがこれ以上なら「声あり」
MAX_MSG = 1 << 20
SPK_ACTIVE_PEAK = 200  # s16。ログの「発話中」判定用（プロトコル§7 C と同じ初期値）
# Haruの自発発話の安全装置（BEE-665）。ユーザーの声が無いままHaruが話した累積秒数がこの値に達したら、再生を無音に置き換える
MAX_UNPROMPTED_SPEECH_S = 15.0   # 0 で無効
INTERRUPT_GRACE_S = 0.5          # interrupt（タップ停止、BEE-666）を有効にする猶予: 直近この時間内に Haru が発話中だった（発話の合間・送信遅延を含む）
RESTART_RETRY_S = 20.0           # interrupt後のnative再接続: nativeが前のセッションを解放する（busy等の拒否が続く）間の再試行の上限。受理後のプリフィル待ちは prefill_timeout
PACE_AHEAD_S = 0.2               # 作り直し直後の追い付き時、端末へ先送りする音声の上限（端末のバッファ上限 max_buf_ms=400ms を超えて古い音を捨てさせない）
DOWN_QUEUE_S = 1.5               # nativeの出力を端末へ送る前に溜めておく上限（音声時間）。通常時に送出が出力より遅れ続けても、遅延とメモリを増やさない
BURST_QUEUE_S = 12.0             # 作り直し直後（保持入力の一括転送中）の上限。10秒分の入力から生じる出力の先頭を落とさないため大きく取る
BURST_END_S = 2.0                # 保持入力の転送完了後、この時間キューが空なら通常の上限に戻す
MIC_HOLD_S = 10.0                # interrupt後の作り直し中に保持する上り音声の上限（古い方から捨てる）
RESUME_VOICE_MS = 300            # 非発話中に声が連続してこの時間続いたら「ユーザーが話した」とみなし、カウントを戻して再生を再開
# native.py のメッセージ種別
N_AUDIO, N_START, N_PREPARE = 0x01, 0x02, 0x03
N_HELLO, N_FRAME, N_TEXT, N_ASSETS, N_ERROR, N_READY = 0x10, 0x11, 0x12, 0x13, 0x14, 0x15


# ------------------------------------------------------------------ 変換

def s16_to_native(pcm: bytes) -> bytes:
    """24kHz s16le -> 48kHz f32le（サンプル複製。native側のpairwise meanで元に戻る）。"""
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    return np.repeat(x, 2).astype("<f4").tobytes()


def native_to_s16(pcm: bytes, gain: float = 1.0) -> bytes:
    """48kHz f32le -> 24kHz s16le（偶数番サンプルを採用。native側upsample_2xは偶数番が原音）。
    gain：出力ゲイン係数（0超）。分割（AEC参照とCoreS3送信）前に掛けるので、両経路で同じPCMになる。"""
    x = np.frombuffer(pcm, dtype="<f4")[0::2]
    return (np.clip(x * gain, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def pack_audio(kind: int, flags: int, seq: int, sample_idx: int, pcm: bytes) -> bytes:
    return struct.pack("<BBHI", kind, flags, seq & 0xFFFF, sample_idx & 0xFFFFFFFF) + pcm


def peak_s16(pcm: bytes) -> int:
    if not pcm:
        return 0
    return int(np.abs(np.frombuffer(pcm, dtype="<i2").astype(np.int32)).max())


def split_frame(pcm: bytes, chunk_bytes: int = CHUNK * 2) -> list[bytes]:
    return [pcm[i : i + chunk_bytes] for i in range(0, len(pcm), chunk_bytes)]


# ------------------------------------------------------------ WebSocket

class WSClosed(Exception):
    pass


class WebSocket:
    """最小のWebSocketサーバー側（RFC6455。断片化フレームは連結、拡張なし）。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader, self.writer = reader, writer
        self._lock = asyncio.Lock()
        self.send_timeout = SEND_TIMEOUT_S

    @staticmethod
    def accept_key(key: str) -> str:
        return base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")

    @classmethod
    async def handshake(cls, reader, writer) -> "WebSocket | None":
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            return None
        lines = head.decode("iso-8859-1").split("\r\n")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        parts = lines[0].split()
        if len(parts) < 2 or parts[1].split("?")[0] != "/audio" or headers.get("upgrade", "").lower() != "websocket" or "sec-websocket-key" not in headers:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return None
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {cls.accept_key(headers['sec-websocket-key'])}\r\n\r\n"
        )
        writer.write(resp.encode("ascii"))
        await writer.drain()
        return cls(reader, writer)

    async def send(self, payload: bytes | str) -> None:
        op = 1 if isinstance(payload, str) else 2
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        await self._send_frame(op, data)

    async def _send_frame(self, op: int, data: bytes) -> None:
        n = len(data)
        if n < 126:
            head = bytes((0x80 | op, n))
        elif n < 65536:
            head = bytes((0x80 | op, 126)) + struct.pack(">H", n)
        else:
            head = bytes((0x80 | op, 127)) + struct.pack(">Q", n)
        try:
            async with self._lock:
                self.writer.write(head + data)
                await asyncio.wait_for(self.writer.drain(), self.send_timeout)
        except asyncio.TimeoutError:
            self.writer.transport.abort()   # 端末が読まない（送信が詰まった）。待ち続けず切る
            raise WSClosed("send timeout")

    async def recv(self) -> bytes | str:
        """次のテキスト/バイナリメッセージ。ping/pong/closeは内部で処理（close時は WSClosed）。"""
        buf, first_op = b"", 0
        try:
            while True:
                b0, b1 = await self.reader.readexactly(2)
                fin, op, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", await self.reader.readexactly(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", await self.reader.readexactly(8))[0]
                if n > MAX_MSG:
                    raise WSClosed("message too large")
                mask = await self.reader.readexactly(4) if b1 & 0x80 else b""
                data = await self.reader.readexactly(n)
                if mask:
                    data = (np.frombuffer(data, dtype=np.uint8) ^ np.resize(np.frombuffer(mask, dtype=np.uint8), n)).tobytes()
                if op == 8:
                    raise WSClosed("close frame")
                if op == 9:
                    await self._send_frame(10, data)
                    continue
                if op == 10:
                    continue
                if op in (1, 2):
                    first_op, buf = op, data
                else:  # continuation (0)
                    buf += data
                if len(buf) > MAX_MSG:
                    raise WSClosed("message too large")
                if fin:
                    return buf.decode("utf-8") if first_op == 1 else buf
        except (asyncio.IncompleteReadError, ConnectionError) as e:
            raise WSClosed(str(e)) from e

    async def _close_handshake(self) -> None:
        await self._send_frame(8, b"")
        # 未読の受信データを残したまま閉じるとRSTで直前のerror等が相手に届かないので、少し読み捨ててから閉じる
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            if not await asyncio.wait_for(self.reader.read(65536), max(0.01, end - time.monotonic())):
                break

    async def close(self) -> None:
        try:
            await asyncio.wait_for(self._close_handshake(), CLOSE_TIMEOUT_S)   # 送信が詰まっていても待ち続けない
        except Exception:
            pass
        self.writer.transport.abort() if self.writer.transport.get_write_buffer_size() else self.writer.close()


# ------------------------------------------------------------- native 接続

class Native:
    def __init__(self, reader, writer, send_timeout: float = SEND_TIMEOUT_S):
        self.reader, self.writer = reader, writer
        self.send_timeout = send_timeout

    @classmethod
    async def connect(cls, path: str, send_timeout: float = SEND_TIMEOUT_S) -> "Native":
        r, w = await asyncio.open_unix_connection(path)
        return cls(r, w, send_timeout)

    async def read(self) -> tuple[int, bytes]:
        kind, n = struct.unpack("<BI", await self.reader.readexactly(5))
        return kind, await self.reader.readexactly(n)

    async def send(self, kind: int, payload: bytes) -> None:
        self.writer.write(struct.pack("<BI", kind, len(payload)) + payload)
        try:
            await asyncio.wait_for(self.writer.drain(), self.send_timeout)
        except asyncio.TimeoutError:
            self.writer.transport.abort()   # nativeが読まない。待ち続けず切る
            raise ConnectionError("native send timeout")

    def close(self) -> None:
        self.writer.close()


# ---------------------------------------------------------------- 録音・トレース

class Recorder:
    """検証用の録音。mic/spk WAV と trace CSV を、容量上限まで書く。上限超過・書込失敗で停止（セッションは継続）。"""

    def __init__(self, directory: Path | None, max_mb: float, names: tuple[str, ...] = ("mic", "spk")):
        self.max_bytes = int(max_mb * 1024 * 1024)
        self.written = 0
        self.wavs: dict[str, wave.Wave_write] = {}
        self.trace = None
        self.csv = None
        self.t0 = time.perf_counter()
        if directory is None:
            return
        try:
            directory.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for name in names:
                w = wave.open(str(directory / f"{stamp}-{name}.wav"), "wb")
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
                self.wavs[name] = w
            self.trace = open(directory / f"{stamp}-trace.csv", "w", newline="")
            self.csv = csv.writer(self.trace)
            self.csv.writerow(["t_ms", "event", "idx", "peak", "clip_pct", "extra"])
        except OSError as e:
            log.error("recording disabled: %s", e)
            self.close()

    @property
    def active(self) -> bool:
        return bool(self.wavs)

    def _account(self, n: int) -> bool:
        self.written += n
        if self.written > self.max_bytes:
            log.warning("recording stopped: reached %d MB", self.max_bytes >> 20)
            self.close()
            return False
        return True

    def audio(self, name: str, pcm: bytes) -> None:
        if name in self.wavs:
            try:
                self.wavs[name].writeframes(pcm)
                self._account(len(pcm))
            except (OSError, wave.Error) as e:
                log.error("recording write failed: %s", e)
                self.close()

    def chunk(self, pcms: dict[str, bytes]) -> None:
        """同じチャンクの複数WAV（抑圧前後）と、続くtrace 1行を、容量上限内で全部書けるときだけ書く（対を崩さない）。"""
        if not self.wavs:
            return
        need = sum(len(p) for p in pcms.values()) + 40
        if self.written + need > self.max_bytes:
            log.warning("recording stopped: reached %d MB", self.max_bytes >> 20)
            self.close()
            return
        for name, pcm in pcms.items():
            self.audio(name, pcm)

    def event(self, event: str, idx: int, peak: int, clip_pct: float = 0.0, extra: str = "") -> None:
        if self.csv:
            try:
                self.csv.writerow([int(1000 * (time.perf_counter() - self.t0)), event, idx, peak, f"{clip_pct:.1f}", extra])
                self._account(40)
            except OSError as e:
                log.error("trace write failed: %s", e)
                self.close()

    def close(self) -> None:
        for w in self.wavs.values():
            try:
                w.close()
            except Exception:
                pass
        self.wavs = {}
        if self.trace:
            try:
                self.trace.close()
            except Exception:
                pass
        self.trace = self.csv = None


def clip_pct(pcm: bytes) -> float:
    if not pcm:
        return 0.0
    return float((np.abs(np.frombuffer(pcm, dtype="<i2").astype(np.int32)) >= CLIP_LEVEL).mean() * 100)


# ---------------------------------------------------------------- セッション

class Relay:
    def __init__(self, native_socket: str, language: str = "ja", mode: str = "mute", record_dir: str | None = None,
                 record_max_mb: float = RECORD_MAX_MB, hello_timeout: float = HELLO_TIMEOUT_S,
                 start_timeout: float = START_TIMEOUT_S, prefill_timeout: float = PREFILL_TIMEOUT_S,
                 mic_timeout: float = MIC_TIMEOUT_S, stale_sustain: float = STALE_SUSTAIN_S,
                 send_timeout: float = SEND_TIMEOUT_S, inbox_max: int = INBOX_MAX, aec: bool = True,
                 aec_kwargs: dict[str, Any] | None = None, reference_path: str | None = None,
                 output_gain: float = 1.0, max_unprompted_speech: float = MAX_UNPROMPTED_SPEECH_S,
                 resume_voice_ms: float = RESUME_VOICE_MS):
        self.aec, self.aec_kwargs = aec, aec_kwargs or {}
        self.send_timeout, self.inbox_max = send_timeout, inbox_max
        self.record_dir = Path(record_dir) if record_dir else None
        self.record_max_mb = record_max_mb
        self.native_socket = native_socket
        self.language = language
        self.reference_path = reference_path
        self.output_gain = output_gain
        self.max_unprompted_speech, self.resume_voice_ms = max_unprompted_speech, resume_voice_ms
        self.mode = mode  # full=全二重 / mute=Haru発話中は端末が上りをミュート（エコー対策C）
        self.hello_timeout, self.start_timeout, self.prefill_timeout = hello_timeout, start_timeout, prefill_timeout
        self.mic_timeout, self.stale_sustain = mic_timeout, stale_sustain
        self._busy = asyncio.Lock()

    async def handle(self, reader, writer) -> None:
        peer = writer.get_extra_info("peername")
        ws = await WebSocket.handshake(reader, writer)
        if ws is None:
            writer.close()
            return
        if self._busy.locked():
            await ws.send(json.dumps({"t": "error", "code": "busy", "message": "another device is connected", "fatal": True}))
            await ws.close()
            return
        async with self._busy:
            log.info("device connected: %s", peer)
            try:
                await self.session(ws)
            except WSClosed as e:
                log.info("device disconnected: %s", e)
            except asyncio.TimeoutError:
                log.warning("session timeout")
            except Exception:
                log.exception("session error")
            finally:
                await ws.close()
                log.info("session closed")

    @staticmethod
    async def _get(inbox: "asyncio.Queue", timeout: float | None = None):
        """inboxから1件。受信側が終了していたら（キューが満杯でも）WSClosedを送出する。"""
        if inbox.dead.is_set() and inbox.empty():
            raise WSClosed("device connection ended")
        g = asyncio.ensure_future(inbox.get())
        d = asyncio.ensure_future(inbox.dead.wait())
        try:
            done, _ = await asyncio.wait({g, d}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if g in done:
                return g.result()
            if d in done:
                raise WSClosed("device connection ended")
            raise asyncio.TimeoutError
        finally:
            g.cancel(); d.cancel()

    async def _next_json(self, inbox: "asyncio.Queue", timeout: float, what: str) -> dict[str, Any]:
        """inboxから次のJSON制御メッセージ（期限つき）。pingには応答し、音声は読み捨てる。"""
        deadline = time.perf_counter() + timeout
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise asyncio.TimeoutError(what)
            item = await self._get(inbox, remaining)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, str):
                try:
                    return json.loads(item)
                except ValueError:
                    raise WSClosed(f"invalid json while waiting {what}")

    async def session(self, ws: WebSocket) -> None:
        inbox: asyncio.Queue = asyncio.Queue(self.inbox_max)
        inbox.dead = asyncio.Event()   # 受信側が終了したことを、キューの空きに依存せず伝える
        ws.send_timeout = self.send_timeout

        async def pump() -> None:
            try:
                while True:
                    msg = await ws.recv()
                    try:
                        inbox.put_nowait(msg)
                    except asyncio.QueueFull:   # 上り処理が詰まっている（nativeが遅い等）。溜め続けず切る
                        log.warning("inbox overflow (%d): dropping session", self.inbox_max)
                        ws.writer.transport.abort()
                        return
            except WSClosed as e:
                try:
                    inbox.put_nowait(e)
                except asyncio.QueueFull:
                    pass
            finally:
                inbox.dead.set()

        pump_task = asyncio.ensure_future(pump())
        try:
            await self._session(ws, inbox)
        except asyncio.TimeoutError as e:
            log.warning("timeout waiting for %s; releasing session", e)
            try:
                await ws.send(json.dumps({"t": "error", "code": "timeout", "message": str(e), "fatal": True}))
            except Exception:
                pass
        finally:
            pump_task.cancel()

    async def _session(self, ws: WebSocket, inbox: "asyncio.Queue") -> None:
        hello = await self._next_json(inbox, self.hello_timeout, "hello")
        if hello.get("t") != "hello" or hello.get("proto") != PROTO or RATE not in hello.get("rates", []):
            await ws.send(json.dumps({"t": "error", "code": "proto_mismatch", "message": "need proto 1 and 24000 Hz", "fatal": True}))
            return
        modes = hello.get("modes", ["full"])
        if self.mode not in modes:   # 端末が要求モードに対応しない場合は交渉エラー（黙ってfullに落とさない）
            await ws.send(json.dumps({"t": "error", "code": "proto_mismatch", "message": f"device does not support mode {self.mode!r}", "fatal": True}))
            return
        mode = self.mode
        log.info("hello: device=%s fw=%s modes=%s -> mode=%s", hello.get("device_id"), hello.get("fw"), modes, mode)
        await ws.send(json.dumps({
            "t": "config", "proto": PROTO, "session_id": int(time.time()), "sample_rate": RATE,
            "chunk_samples": CHUNK, "frame_samples": FRAME_SAMPLES, "jitter_ms": JITTER_MS,
            "max_buf_ms": 400, "max_gap_ms": MAX_GAP_MS, "mode": mode,
        }))
        start = await self._next_json(inbox, self.start_timeout, "start")
        if start.get("t") != "start":
            await ws.send(json.dumps({"t": "error", "code": "proto_mismatch", "message": "start expected", "fatal": True}))
            return
        try:
            native = await asyncio.wait_for(Native.connect(self.native_socket, self.send_timeout), 5)
        except (OSError, asyncio.TimeoutError) as e:
            await ws.send(json.dumps({"t": "error", "code": "model_error", "message": f"native server: {e}", "fatal": True}))
            return
        try:
            await self.run(ws, native, start, inbox, mode)
        finally:
            native.close()

    async def _prefill(self, ws: WebSocket, native: Native, inbox: "asyncio.Queue", request: dict[str, Any]) -> bool:
        """nativeのSTART→HELLO（プリフィル完了）まで。端末の切断/stopを同時に監視し、期限を設ける。"""
        await native.send(N_START, json.dumps(request).encode())

        async def wait_native() -> bool:
            while True:
                kind, payload = await native.read()   # ASSETS/READYは読み捨て
                if kind == N_HELLO:
                    return True
                if kind == N_ERROR:
                    msg = json.loads(payload).get("message", "")
                    await ws.send(json.dumps({"t": "error", "code": "prefill_failed", "message": msg, "fatal": True}))
                    return False

        async def watch_device() -> None:
            while True:
                item = await self._get(inbox)
                if isinstance(item, Exception):
                    raise item
                if isinstance(item, str):
                    j = json.loads(item)
                    if j.get("t") == "stop":
                        raise WSClosed("device stop during prefill")

        tn, td = asyncio.ensure_future(wait_native()), asyncio.ensure_future(watch_device())
        try:
            done, _ = await asyncio.wait({tn, td}, timeout=self.prefill_timeout, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise asyncio.TimeoutError("native prefill")
            if td in done:
                td.result()   # WSClosed を送出
            return tn.result()
        finally:
            tn.cancel(); td.cancel()

    async def run(self, ws: WebSocket, native: Native, start: dict[str, Any], inbox: "asyncio.Queue", mode: str = "full") -> None:
        t_start = time.perf_counter()
        request: dict[str, Any] = {"language": start.get("language", self.language)}
        if start.get("card"):
            request["card"] = start["card"]
        if start.get("speak_first"):
            request["speak_first"] = True
        if self.reference_path is not None:
            request["reference_path"] = self.reference_path
        if not await self._prefill(ws, native, inbox, request):
            return
        prefill_ms = int(1000 * (time.perf_counter() - t_start))
        await ws.send(json.dumps({"t": "ready", "ok": True, "message": "", "prefill_ms": prefill_ms}))
        log.info("ready (prefill %d ms; voice reference %s)", prefill_ms,
                 "explicit" if self.reference_path else "native default")

        # 中継側エコー抑圧（full のみ。mute は端末が上りをゼロにするので不要）。jitter_ms は config と同じ値
        canceller = EchoCanceller(JITTER_MS, **self.aec_kwargs) if self.aec and mode == "full" else None
        rec = Recorder(self.record_dir, self.record_max_mb, ("mic", "spk") + (("mic_aec",) if canceller else ()))
        rec.event("ready", 0, 0, 0.0, f"prefill_ms={prefill_ms}")
        voice_on = False
        sat_on = False
        state = {"spk_seq": 0, "spk_idx": 0, "spk_active": False, "mic_peak": 0, "frames": 0, "mic_chunks": 0,
                 "unprompted_s": 0.0, "muted_by_guard": False, "voice_run": 0, "cuts": 0,
                 "last_active_t": None, "interrupts": 0, "restarting": False, "mute_old": False, "flush": None, "native": native, "gen": 0, "play_t": 0.0, "catchup": False, "burst": False, "flush_done_t": None, "q_drops": 0,
                 "mic_buf": collections.deque(maxlen=int(MIC_HOLD_S * RATE / CHUNK))}
        restart_ev = asyncio.Event()   # interrupt（タップ停止）: 現在のHaruセッションを捨てて作り直す要求
        t_ready = time.perf_counter()

        frame_q: "asyncio.Queue" = asyncio.Queue()   # nativeの出力フレーム（世代, payload）。読み取りと端末への送出（実時間ペース）を分離する
        send_lock = asyncio.Lock()                  # 端末へのフレーム送信（Haruのフレーム／無音の保留フレーム）をフレーム単位で排他する

        async def send_silence_frame() -> None:
            """作り直し中の下りの保留音: 無音の1フレーム（4チャンク）。端末の再生を途切れさせない（アンダーラン→stalled の防止）。"""
            chunks = split_frame(bytes(FRAME_SAMPLES * 2))
            async with send_lock:
                for i, c in enumerate(chunks):
                    if canceller:
                        canceller.push_ref(c, state["spk_idx"])
                    flags = F_FRAME_END if i == len(chunks) - 1 else 0
                    await ws.send(pack_audio(KIND_SPK, flags, state["spk_seq"], state["spk_idx"], c))
                    state["spk_seq"] += 1
                    state["spk_idx"] += len(c) // 2
                state["play_t"] = max(state["play_t"], time.perf_counter()) + FRAME_SAMPLES / RATE

        async def silence_keepalive(stop: asyncio.Event) -> None:
            """実時間で無音フレームを送る。stop が立ったら、送信中のフレームを最後（FRAME_END）まで送ってから止まる（seq/sample_idx の連続性を保つ）。"""
            nxt = time.perf_counter()
            while not stop.is_set():
                await send_silence_frame()
                nxt += FRAME_SAMPLES / RATE
                try:
                    await asyncio.wait_for(stop.wait(), max(0.0, nxt - time.perf_counter()))
                except asyncio.TimeoutError:
                    pass

        async def flush_held_mic(new: Native) -> None:
            """保持した上りを順序どおり新セッションへ渡す。downlink が並行して新nativeの出力を読み続ける（読まないとnative側が詰まる）。
            空になった直後（awaitなし）に restarting を戻し、以降の上りは直接送る。"""
            while state["mic_buf"]:
                await new.send(N_AUDIO, state["mic_buf"].popleft())
            state["restarting"] = False
            state["flush_done_t"] = time.perf_counter()
            log.info("interrupt: held mic audio delivered")
        async def restart_native() -> None:
            """interrupt（タップ停止、BEE-666）: nativeの応答を途中で止める手段が無いので、nativeセッションを作り直す。
            旧セッションを閉じる→再接続→START→プリフィル完了（HELLO）まで待つ。この間:
              - 下りは実時間の無音フレームを送り続ける（端末の再生が途切れて stalled にならないように）
              - 端末の上りは上限付き（MIC_HOLD_S）で保持し、プリフィル完了後に順序どおり新セッションへ渡す
            旧セッションの応答は二度と届かない。会話の文脈は失われる。
            nativeが旧セッションの解放前でbusy等を返す間は RESTART_RETRY_S まで再試行する。受理後のプリフィルは prefill_timeout で待つ。"""
            restart_ev.clear()
            while not frame_q.empty():   # 旧セッションの未送出フレームは捨てる
                frame_q.get_nowait()
            state["native"].close()
            t0 = time.perf_counter()
            retry_deadline = t0 + RESTART_RETRY_S
            keep_stop = asyncio.Event()
            keep = asyncio.ensure_future(silence_keepalive(keep_stop))
            new = None
            try:
                while True:
                    adopted = False
                    cand = None
                    try:
                        cand = await asyncio.wait_for(Native.connect(self.native_socket, self.send_timeout), 5)
                        await cand.send(N_START, json.dumps(request).encode())

                        async def wait_hello() -> bool:
                            while True:
                                kind, payload = await cand.read()
                                if kind == N_HELLO:
                                    return True
                                if kind == N_ERROR:   # 旧セッションの解放前（busy）など
                                    log.warning("native restart: %s", json.loads(payload).get("message", ""))
                                    return False
                        try:
                            ok = await asyncio.wait_for(wait_hello(), self.prefill_timeout)
                        except asyncio.TimeoutError:   # 受理後のプリフィルがタイムアウト: 再試行せず失敗
                            await ws.send(json.dumps({"t": "error", "code": "prefill_failed", "message": "native restart prefill timeout", "fatal": True}))
                            raise WSClosed("native restart prefill timeout")
                        if ok:
                            new, adopted = cand, True
                            state["native"] = new   # 以降はセッション終了時（run の finally）に必ず閉じられる
                            break
                    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError) as e:
                        log.warning("native restart attempt failed: %r", e)
                    finally:
                        if cand is not None and not adopted:
                            cand.close()   # 未採用の接続は必ず閉じる（タイムアウト・端末切断によるキャンセルを含む）
                    if time.perf_counter() > retry_deadline:
                        await ws.send(json.dumps({"t": "error", "code": "prefill_failed", "message": "native restart failed", "fatal": True}))
                        raise WSClosed("native restart failed")
                    await asyncio.sleep(1.0)
                keep_stop.set()
                await keep   # 無音フレームはフレーム境界まで送り切ってから止める（通常音声との seq/idx 重複・FRAME_END 欠落を防ぐ）
            finally:
                if not keep.done():
                    keep.cancel()   # 失敗・キャンセル時（セッションは終わる）
                await asyncio.gather(keep, return_exceptions=True)
            state["flush"] = asyncio.ensure_future(flush_held_mic(new))
            # 保持入力の一括転送で、nativeが実時間より速く出力する。端末へは音声の時間軸に合わせて送る（以降セッション終了まで維持。
            # 実時間の出力に対しては待ちが発生しないので害がなく、最初のフレームが遅れる場合でも制限が外れない）
            state["catchup"], state["burst"], state["flush_done_t"] = True, True, None
            state["unprompted_s"], state["muted_by_guard"], state["mute_old"] = 0.0, False, False
            state["last_active_t"] = None
            log.info("interrupt: Haru session restarted (prefill %d ms)", int(1000 * (time.perf_counter() - t0)))
            rec.event("native_restarted", state["spk_idx"], 0, 0.0, "")

        def enqueue_frame(payload: bytes) -> None:
            """nativeの出力を送出キューへ。上限（音声時間）を超えたら古いフレームから捨てて最新に追従する（遅延とメモリの上限）。"""
            now = time.perf_counter()
            if state["burst"] and state["flush_done_t"] is not None and now - state["flush_done_t"] > BURST_END_S and frame_q.empty():
                state["burst"] = False
            limit = int((BURST_QUEUE_S if state["burst"] else DOWN_QUEUE_S) * RATE / FRAME_SAMPLES)
            dropped = 0
            while frame_q.qsize() >= limit:
                frame_q.get_nowait()
                dropped += 1
            if dropped:
                state["q_drops"] += dropped
                log.warning("downlink queue overflow: dropped %d oldest frame(s) (device/send slower than Haru output)", dropped)
            frame_q.put_nowait((state["gen"], payload))

        async def downlink() -> None:
            read_t = None
            try:
                while True:
                    if read_t is None:
                        read_t = asyncio.ensure_future(state["native"].read())
                    ev_t = asyncio.ensure_future(restart_ev.wait())
                    ft = state["flush"]
                    try:
                        await asyncio.wait({read_t, ev_t} | ({ft} if ft else set()), return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        ev_t.cancel()
                    if ft is not None and ft.done():
                        state["flush"] = None
                        ft.result()   # 保持入力の転送失敗（native書き込みタイムアウト等）はセッション終了
                    if restart_ev.is_set():
                        read_t.cancel()   # 旧セッションの出力は破棄
                        read_t = None
                        await restart_native()
                        continue
                    if not read_t.done():
                        continue
                    kind, payload = read_t.result()
                    read_t = None
                    if kind == N_TEXT:
                        await ws.send(json.dumps({"t": "text", "text": payload.decode("utf-8", "replace")}, ensure_ascii=False))
                    elif kind == N_ERROR:
                        await ws.send(json.dumps({"t": "error", "code": "model_error", "message": json.loads(payload).get("message", ""), "fatal": True}))
                        raise WSClosed("native error")
                    elif kind == N_FRAME:
                        enqueue_frame(payload)
            finally:
                if read_t is not None:
                    read_t.cancel()

        async def sender() -> None:
            """nativeの出力フレームを端末へ送る。通常は届いた順に送る。作り直し直後の追い付き中は、音声の時間軸（端末の再生位置）に合わせて、
            先送りが PACE_AHEAD_S を超えないよう待つ（端末は max_buf_ms を超えると古い音声を捨てるため）。"""
            while True:
                gen, payload = await frame_q.get()
                if state["catchup"]:
                    wait = state["play_t"] - time.perf_counter() - PACE_AHEAD_S
                    if wait > 0:
                        await asyncio.sleep(wait)
                async with send_lock:
                    if gen != state["gen"]:
                        continue   # interrupt前の世代のフレームは送らない
                    idx, step_ms = struct.unpack("<If", payload[:8])
                    pcm = native_to_s16(payload[8:], self.output_gain)
                    pk = peak_s16(pcm)
                    active = pk >= SPK_ACTIVE_PEAK
                    if active and not state["muted_by_guard"]:
                        state["last_active_t"] = time.perf_counter()
                    if state["muted_by_guard"] or state["mute_old"]:
                        pcm, pk, active = bytes(len(pcm)), 0, False   # 安全装置作動中: 拍（時間軸）は保ったまま無音を送る
                    elif active and self.max_unprompted_speech > 0:
                        state["unprompted_s"] += len(pcm) / 2 / RATE
                        if state["unprompted_s"] >= self.max_unprompted_speech:
                            state["muted_by_guard"] = True
                            state["cuts"] += 1
                            pcm, pk, active = bytes(len(pcm)), 0, False
                            log.warning("SPEECH GUARD: Haru spoke %.1fs without user voice; muting playback until the user speaks",
                                        self.max_unprompted_speech)
                            rec.event("speech_guard_cut", state["spk_idx"], 0, 0.0, f"limit_s={self.max_unprompted_speech:g}")
                    rec.audio("spk", pcm)
                    rec.event("spk_frame", state["spk_idx"], pk, 0.0, f"frame={idx} step_ms={step_ms:.1f}")
                    chunks = split_frame(pcm)
                    for i, c in enumerate(chunks):
                        if (state["muted_by_guard"] or state["mute_old"]) and any(c):
                            c, active = bytes(len(c)), False   # interrupt/安全装置が送信途中に作動: 残りのチャンクも無音にする（拍は保つ）
                        if canceller:
                            canceller.push_ref(c, state["spk_idx"])   # 端末へ送るのと同じサンプルidxで参照に積む
                        flags = F_FRAME_END if i == len(chunks) - 1 else 0
                        await ws.send(pack_audio(KIND_SPK, flags, state["spk_seq"], state["spk_idx"], c))
                        state["spk_seq"] += 1
                        state["spk_idx"] += len(c) // 2
                    state["frames"] += 1
                    state["spk_active"] = active
                    log.info("frame %d step=%.1fms spk_peak=%d%s mic_peak=%d", idx, step_ms, pk,
                             " [HARU SPEAKING]" if active else "", state["mic_peak"])
                    state["mic_peak"] = 0
                    state["play_t"] = max(state["play_t"], time.perf_counter()) + FRAME_SAMPLES / RATE

        def interrupt() -> None:
            """端末のタップ停止（BEE-666）。Haru が話している時（直近 INTERRUPT_GRACE_S 秒に発話あり）だけ、以降の下りを無音にし、
            nativeセッションを作り直す要求を出す（restart_native）。話していない時・作り直し中は何もしない。"""
            lat = state["last_active_t"]
            if state["restarting"] or lat is None or time.perf_counter() - lat > INTERRUPT_GRACE_S:
                log.info("interrupt ignored (Haru is not speaking%s)", "; restarting" if state["restarting"] else "")
                return
            state["restarting"], state["mute_old"], state["spk_active"] = True, True, False
            state["interrupts"] += 1
            state["gen"] += 1   # 未送出の旧フレームを sender に捨てさせる
            restart_ev.set()
            log.info("INTERRUPT: device tap; muting Haru playback and restarting the Haru session")
            rec.event("interrupt", state["spk_idx"], 0, 0.0, "tap")

        async def to_native(data: bytes) -> None:
            if state["restarting"]:   # 作り直し中: 上限付きで保持し、準備完了後に渡す（restart_native）
                state["mic_buf"].append(data)
            else:
                await state["native"].send(N_AUDIO, data)

        async def uplink() -> None:
            nonlocal voice_on, sat_on
            expect_idx = None
            first_t = None
            offs: collections.deque = collections.deque()
            last_valid = time.perf_counter()
            stale_since = None
            while True:
                # 有効なMICチャンクの最終受信時刻を基準にする（ping/stats等では延長しない）
                remaining = self.mic_timeout - (time.perf_counter() - last_valid)
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    msg = await self._get(inbox, remaining)
                except asyncio.TimeoutError:
                    await self.resync(ws, f"no valid mic audio for {self.mic_timeout:g}s")
                    raise WSClosed("mic timeout")
                if isinstance(msg, Exception):
                    raise msg
                if isinstance(msg, str):
                    try:
                        j = json.loads(msg)
                    except ValueError:
                        continue
                    t = j.get("t")
                    if t == "ping":
                        await ws.send(json.dumps({"t": "pong", "ts": j.get("ts")}))
                    elif t == "stats":
                        log.info("stats %s", {k: v for k, v in j.items() if k != "t"})
                    elif t == "interrupt":
                        interrupt()
                    elif t in ("stop", "error"):
                        raise WSClosed(f"device {t}: {j.get('reason') or j.get('code')}")
                    continue
                if len(msg) != 8 + CHUNK * 2 or msg[0] != KIND_MIC:
                    continue   # 上りは固定長 chunk_samples（§2.1）。不正な長さは無効
                _, flags, seq, idx = struct.unpack("<BBHI", msg[:8])
                pcm = msg[8:]
                n = len(pcm) // 2
                now = time.perf_counter()
                last_valid = now
                # 欠落の補填 / resync
                if expect_idx is not None and idx != expect_idx:
                    gap = (idx - expect_idx) & 0xFFFFFFFF
                    if gap >= 1 << 31:  # 逆行は無視
                        continue
                    if gap * 1000 // RATE > MAX_GAP_MS:
                        await self.resync(ws, f"mic gap {gap * 1000 // RATE}ms")
                        raise WSClosed("mic gap")
                    await to_native(s16_to_native(bytes(gap * 2)))
                    state["voice_run"] = 0   # 欠落をまたいだ声は「連続した発話」とみなさない
                    log.warning("mic gap %d samples filled with silence (flags=%d)", gap, flags)
                expect_idx = (idx + n) & 0xFFFFFFFF
                # 古さ: 最初の到着からの期待時刻との差。直近の最小オフセットで再基準化
                if first_t is None:
                    first_t = now - idx / RATE
                off = now - (first_t + idx / RATE)
                # 端末のクロックずれ（I2Sの実レート差）を吸収するため、直近10秒の最小オフセットを基準にする（§6.3）
                offs.append((now, off))
                while offs and now - offs[0][0] > STALE_WINDOW_S:
                    offs.popleft()
                stale_ms = 1000 * (off - min(o for _, o in offs))
                if stale_ms > MAX_STALE_MS:
                    await self.resync(ws, f"stale {stale_ms:.0f}ms")
                    raise WSClosed("stale")
                if stale_ms > STALE_SOFT_MS:   # 追いつきモード: 処理は続けるが、2秒続いたら再開始
                    stale_since = stale_since or now
                    if now - stale_since >= self.stale_sustain:
                        await self.resync(ws, f"stale>{STALE_SOFT_MS}ms for {self.stale_sustain:g}s")
                        raise WSClosed("stale sustained")
                else:
                    stale_since = None
                raw_pk = peak_s16(pcm)
                extra = ""
                if canceller:
                    raw = pcm
                    pcm, info = canceller.process(raw, idx)
                    extra = f" raw_peak={raw_pk} suppressed={int(info['suppressed'])}"
                    pcm_rec = {"mic": raw, "mic_aec": pcm}
                else:
                    pcm_rec = {"mic": pcm}
                await to_native(s16_to_native(pcm))   # ログ・記録は送信完了後
                pk, clip = peak_s16(pcm), clip_pct(pcm)
                state["mic_chunks"] += 1
                state["mic_peak"] = max(state["mic_peak"], pk)
                rec.chunk(pcm_rec)   # nativeへ送った後に、前後PCMとtraceを対で記録
                rec.event("mic_sent", idx, pk, clip, f"flags={flags} spk_active={int(state['spk_active'])}{extra}")
                saturated = clip >= SATURATED_PCT
                if saturated and not sat_on:
                    log.warning("mic SATURATED (peak=%d clip=%.0f%% idx=%d): feedback/echo or gain too high; not counted as voice", pk, clip, idx)
                sat_on = saturated
                # Haru発話中に、飽和していない上り音声がnativeへ渡ったこと（開始時だけ出す）
                loud = not saturated and pk >= VOICE_PEAK and not flags & F_MUTED
                voice = state["spk_active"] and loud
                if voice and not voice_on:
                    log.info("mic voice sent to native during Haru speech (peak=%d idx=%d)", pk, idx)
                voice_on = voice
                # 安全装置のリセット: Haruが黙っている間の声だけを「ユーザーの発話」とみなす（再生中の回り込みでは戻さない）
                state["voice_run"] = state["voice_run"] + 1 if (loud and not state["spk_active"]) else 0
                if state["voice_run"] >= 1 and state["voice_run"] * CHUNK * 1000 / RATE >= self.resume_voice_ms and (state["unprompted_s"] or state["muted_by_guard"]):
                    if state["muted_by_guard"]:
                        log.info("speech guard released: user voice detected (peak=%d idx=%d)", pk, idx)
                        rec.event("speech_guard_release", idx, pk)
                    state["unprompted_s"], state["muted_by_guard"] = 0.0, False

        tasks = [asyncio.ensure_future(downlink()), asyncio.ensure_future(sender()), asyncio.ensure_future(uplink())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, (WSClosed, asyncio.IncompleteReadError, ConnectionError)):
                    raise exc
        finally:
            for t in tasks:
                t.cancel()
            if state["flush"] is not None:
                state["flush"].cancel()
            state["native"].close()
            rec.close()
            log.info("session end: %d frames out, %d mic chunks in, %.1fs, speech guard cuts %d, interrupts %d", state["frames"], state["mic_chunks"],
                     time.perf_counter() - t_ready, state["cuts"], state["interrupts"])

    async def resync(self, ws: WebSocket, reason: str) -> None:
        log.warning("resync: %s", reason)
        try:
            await ws.send(json.dumps({"t": "error", "code": "resync", "message": reason, "fatal": True}))
        except Exception:
            pass


def resolve_reference(config: Path, cli_path: str | None = None) -> str | None:
    """Resolve a trusted host setting; client START values are never consulted."""
    value = cli_path
    if value is None and config.exists():
        with config.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("relay.local.json must contain a JSON object")
        value = data.get("reference_path")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("reference_path must be a non-empty file path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("reference_path must be absolute")
    if not path.is_file():
        raise ValueError("reference_path must name an existing regular file")
    with path.open("rb") as probe:
        if not probe.read(1):
            raise ValueError("reference_path file is empty")
    return str(path.resolve(strict=True))


def resolve_output_gain(config: Path, cli_value: float | None = None) -> float:
    """Resolve a trusted host output gain; client START values are never consulted.

    Priority: CLI > relay.local.json's output_gain > 1.0 (unchanged).
    """
    value = cli_value
    if value is None and config.exists():
        with config.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("relay.local.json must contain a JSON object")
        value = data.get("output_gain")
    if value is None:
        return 1.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("output_gain must be a number")
    gain = float(value)
    if not (0.0 < gain <= 1.0):
        raise ValueError(f"output_gain must be in (0, 1], got {gain}")
    return gain


def resolve_guard_setting(config: Path, key: str, cli_value: float | None, default: float, allow_zero: bool = True) -> float:
    """安全装置のしきい値（0以上の数値。allow_zero=False なら0超）。優先順位: CLI > relay.local.json > 既定。端末(START)からは変えられない。"""
    value = cli_value
    if value is None and config.exists():
        with config.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("relay.local.json must contain a JSON object")
        value = data.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0.0 <= float(value) < float("inf")):
        raise ValueError(f"{key} must be a finite number >= 0")
    if not allow_zero and float(value) <= 0:
        raise ValueError(f"{key} must be > 0")
    return float(value)


async def amain(args) -> None:
    relay = Relay(args.native_socket, args.language, args.mode, args.record_dir, args.record_max_mb,
                  aec=not args.no_aec, reference_path=args.reference_path, output_gain=args.output_gain,
                  max_unprompted_speech=args.max_unprompted_speech, resume_voice_ms=args.resume_voice_ms)
    server = await asyncio.start_server(relay.handle, args.host, args.port)
    log.info("listening ws://%s:%d/audio (native %s)", args.host, args.port, args.native_socket)
    async with server:
        await server.serve_forever()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default="192.168.1.102", help="バインド先（0.0.0.0は避ける。プロトコル§9）")
    p.add_argument("--port", type=int, default=7900)
    p.add_argument("--native-socket", default="/tmp/haru.sock")
    p.add_argument("--language", default="ja")
    p.add_argument("--record-dir", help="指定すると上り(mic)/下り(spk)WAVとtrace CSVを保存する（検証用。音声が残るので扱いに注意）")
    p.add_argument("--record-max-mb", type=float, default=RECORD_MAX_MB, help="録音の上限（セッションごと。超えたら録音だけ止める）")
    p.add_argument("--mode", choices=("full", "mute"), default="mute",
                   help="既定 mute（Haru発話中は端末が上りをゼロにする。エコーループ回避）。full は検証用に明示指定（エコー対策なしでは自己発話ループになる）")
    p.add_argument("--no-aec", action="store_true", help="full で中継側エコー抑圧（aec.py）を使わない（抑圧前の比較用）")
    p.add_argument("--reference-path", help="Mac上の参照音声ファイル（絶対パス。未指定時はrelay.local.json）")
    p.add_argument("--output-gain", type=float, default=None,
                   help="出力ゲイン係数（0超〜1.0以下。1.0=そのまま、0.75で約-2.5dB。未指定時はrelay.local.json）")
    p.add_argument("--max-unprompted-speech", type=float, default=None,
                   help=f"ユーザーの声が無いままHaruが話した累積秒数の上限。超えたら再生を無音に置き換え、ユーザーが話すまで再開しない（0=無効。既定{MAX_UNPROMPTED_SPEECH_S:g}。未指定時はrelay.local.jsonの max_unprompted_speech_s）")
    p.add_argument("--resume-voice-ms", type=float, default=None,
                   help=f"Haruが黙っている間に声がこの時間(ms)連続したら安全装置を戻す（0超。声の判定が必須。既定{RESUME_VOICE_MS}。未指定時はrelay.local.jsonの resume_voice_ms）")
    args = p.parse_args()
    try:
        args.reference_path = resolve_reference(Path(__file__).with_name("relay.local.json"), args.reference_path)
    except (OSError, ValueError) as error:
        p.error(f"invalid voice reference: {error}")
    try:
        args.output_gain = resolve_output_gain(Path(__file__).with_name("relay.local.json"), args.output_gain)
    except (OSError, ValueError) as error:
        p.error(f"invalid output gain: {error}")
    try:
        cfg = Path(__file__).with_name("relay.local.json")
        args.max_unprompted_speech = resolve_guard_setting(cfg, "max_unprompted_speech_s", args.max_unprompted_speech, MAX_UNPROMPTED_SPEECH_S)
        args.resume_voice_ms = resolve_guard_setting(cfg, "resume_voice_ms", args.resume_voice_ms, RESUME_VOICE_MS, allow_zero=False)
    except (OSError, ValueError) as error:
        p.error(f"invalid speech guard setting: {error}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
