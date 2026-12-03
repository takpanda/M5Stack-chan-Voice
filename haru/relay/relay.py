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

import numpy as np

log = logging.getLogger("haru_relay")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PROTO = 1
RATE = 24000
CHUNK = 800  # 33.3ms
FRAME_SAMPLES = 3200
KIND_MIC, KIND_SPK = 0x01, 0x02
F_PLC, F_OVERRUN, F_MUTED, F_FRAME_END = 1, 2, 4, 8
MAX_GAP_MS = 200
MAX_STALE_MS = 500
MIC_TIMEOUT_S = 1.0
MAX_MSG = 1 << 20
SPK_ACTIVE_PEAK = 200  # s16。ログの「発話中」判定用（プロトコル§7 C と同じ初期値）
# native.py のメッセージ種別
N_AUDIO, N_START, N_PREPARE = 0x01, 0x02, 0x03
N_HELLO, N_FRAME, N_TEXT, N_ASSETS, N_ERROR, N_READY = 0x10, 0x11, 0x12, 0x13, 0x14, 0x15


# ------------------------------------------------------------------ 変換

def s16_to_native(pcm: bytes) -> bytes:
    """24kHz s16le -> 48kHz f32le（サンプル複製。native側のpairwise meanで元に戻る）。"""
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    return np.repeat(x, 2).astype("<f4").tobytes()


def native_to_s16(pcm: bytes) -> bytes:
    """48kHz f32le -> 24kHz s16le（偶数番サンプルを採用。native側upsample_2xは偶数番が原音）。"""
    x = np.frombuffer(pcm, dtype="<f4")[0::2]
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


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
        async with self._lock:
            self.writer.write(head + data)
            await self.writer.drain()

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

    async def close(self) -> None:
        try:
            await self._send_frame(8, b"")
        except Exception:
            pass
        self.writer.close()


# ------------------------------------------------------------- native 接続

class Native:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def connect(cls, path: str) -> "Native":
        r, w = await asyncio.open_unix_connection(path)
        return cls(r, w)

    async def read(self) -> tuple[int, bytes]:
        kind, n = struct.unpack("<BI", await self.reader.readexactly(5))
        return kind, await self.reader.readexactly(n)

    async def send(self, kind: int, payload: bytes) -> None:
        self.writer.write(struct.pack("<BI", kind, len(payload)) + payload)
        await self.writer.drain()

    def close(self) -> None:
        self.writer.close()


# ---------------------------------------------------------------- セッション

class Relay:
    def __init__(self, native_socket: str, language: str = "ja", mode: str = "full", record_dir: str | None = None):
        self.record_dir = Path(record_dir) if record_dir else None
        self.native_socket = native_socket
        self.language = language
        self.mode = mode  # full=全二重 / mute=Haru発話中は端末が上りをミュート（エコー対策C）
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
            except Exception:
                log.exception("session error")
            finally:
                await ws.close()
                log.info("session closed")

    async def session(self, ws: WebSocket) -> None:
        hello = json.loads(await ws.recv())
        if hello.get("t") != "hello" or hello.get("proto") != PROTO or RATE not in hello.get("rates", []):
            await ws.send(json.dumps({"t": "error", "code": "proto_mismatch", "message": "need proto 1 and 24000 Hz", "fatal": True}))
            return
        modes = hello.get("modes", ["full"])
        mode = self.mode if self.mode in modes else "full"
        log.info("hello: device=%s fw=%s modes=%s", hello.get("device_id"), hello.get("fw"), modes)
        await ws.send(json.dumps({
            "t": "config", "proto": PROTO, "session_id": int(time.time()), "sample_rate": RATE,
            "chunk_samples": CHUNK, "frame_samples": FRAME_SAMPLES, "jitter_ms": 150,
            "max_buf_ms": 400, "max_gap_ms": MAX_GAP_MS, "mode": mode,
        }))
        start = json.loads(await ws.recv())
        if start.get("t") != "start":
            await ws.send(json.dumps({"t": "error", "code": "proto_mismatch", "message": "start expected", "fatal": True}))
            return
        try:
            native = await Native.connect(self.native_socket)
        except OSError as e:
            await ws.send(json.dumps({"t": "error", "code": "model_error", "message": f"native server: {e}", "fatal": True}))
            return
        try:
            await self.run(ws, native, start)
        finally:
            native.close()

    async def run(self, ws: WebSocket, native: Native, start: dict[str, Any]) -> None:
        t_start = time.perf_counter()
        request: dict[str, Any] = {"language": start.get("language", self.language)}
        if start.get("card"):
            request["card"] = start["card"]
        if start.get("speak_first"):
            request["speak_first"] = True
        await native.send(N_START, json.dumps(request).encode())
        # プリフィル完了(HELLO)まで待つ。READY/ASSETSは読み捨て
        while True:
            kind, payload = await native.read()
            if kind == N_HELLO:
                break
            if kind == N_ERROR:
                msg = json.loads(payload).get("message", "")
                await ws.send(json.dumps({"t": "error", "code": "prefill_failed", "message": msg, "fatal": True}))
                return
        prefill_ms = int(1000 * (time.perf_counter() - t_start))
        await ws.send(json.dumps({"t": "ready", "ok": True, "message": "", "prefill_ms": prefill_ms}))
        log.info("ready (prefill %d ms)", prefill_ms)

        wavs: dict[str, wave.Wave_write] = {}
        if self.record_dir:
            self.record_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for name in ("mic", "spk"):
                w = wave.open(str(self.record_dir / f"{stamp}-{name}.wav"), "wb")
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
                wavs[name] = w
        voice_on = False  # uplink() が nonlocal で更新
        state = {"spk_seq": 0, "spk_idx": 0, "spk_active": False, "mic_peak": 0, "frames": 0, "mic_chunks": 0}
        t_ready = time.perf_counter()

        async def downlink() -> None:
            while True:
                kind, payload = await native.read()
                if kind == N_TEXT:
                    await ws.send(json.dumps({"t": "text", "text": payload.decode("utf-8", "replace")}, ensure_ascii=False))
                elif kind == N_ERROR:
                    await ws.send(json.dumps({"t": "error", "code": "model_error", "message": json.loads(payload).get("message", ""), "fatal": True}))
                    raise WSClosed("native error")
                elif kind == N_FRAME:
                    idx, step_ms = struct.unpack("<If", payload[:8])
                    pcm = native_to_s16(payload[8:])
                    active = peak_s16(pcm) >= SPK_ACTIVE_PEAK
                    chunks = split_frame(pcm)
                    if "spk" in wavs:
                        wavs["spk"].writeframes(pcm)
                    for i, c in enumerate(chunks):
                        flags = F_FRAME_END if i == len(chunks) - 1 else 0
                        await ws.send(pack_audio(KIND_SPK, flags, state["spk_seq"], state["spk_idx"], c))
                        state["spk_seq"] += 1
                        state["spk_idx"] += len(c) // 2
                    state["frames"] += 1
                    state["spk_active"] = active
                    # 割り込み確認用: Haruの出力フレームと、直近の入力ピークを並べて残す
                    log.info("frame %d step=%.1fms spk_peak=%d%s mic_peak=%d", idx, step_ms, peak_s16(pcm),
                             " [HARU SPEAKING]" if active else "", state["mic_peak"])
                    state["mic_peak"] = 0

        async def uplink() -> None:
            nonlocal voice_on
            expect_idx = None
            first_t = None
            last_arrival = time.perf_counter()
            min_off = None
            while True:
                try:
                    msg = await asyncio.wait_for(ws.recv(), MIC_TIMEOUT_S)
                except asyncio.TimeoutError:
                    await self.resync(ws, "no mic audio for 1s")
                    raise WSClosed("mic timeout")
                if isinstance(msg, str):
                    j = json.loads(msg)
                    t = j.get("t")
                    if t == "ping":
                        await ws.send(json.dumps({"t": "pong", "ts": j.get("ts")}))
                    elif t == "stats":
                        log.info("stats %s", {k: v for k, v in j.items() if k != "t"})
                    elif t in ("stop", "error"):
                        raise WSClosed(f"device {t}: {j.get('reason') or j.get('code')}")
                    continue
                if len(msg) < 8 or msg[0] != KIND_MIC or (len(msg) - 8) % 2:
                    continue
                _, flags, seq, idx = struct.unpack("<BBHI", msg[:8])
                pcm = msg[8:]
                n = len(pcm) // 2
                now = time.perf_counter()
                last_arrival = now
                # 欠落の補填 / resync
                if expect_idx is not None and idx != expect_idx:
                    gap = (idx - expect_idx) & 0xFFFFFFFF
                    if gap >= 1 << 31:  # 逆行は無視
                        continue
                    if gap * 1000 // RATE > MAX_GAP_MS:
                        await self.resync(ws, f"mic gap {gap * 1000 // RATE}ms")
                        raise WSClosed("mic gap")
                    await native.send(N_AUDIO, s16_to_native(bytes(gap * 2)))
                    log.warning("mic gap %d samples filled with silence (flags=%d)", gap, flags)
                expect_idx = (idx + n) & 0xFFFFFFFF
                # 古さ: 最初の到着からの期待時刻との差。直近の最小オフセットで再基準化
                if first_t is None:
                    first_t = now - idx / RATE
                off = now - (first_t + idx / RATE)
                min_off = off if min_off is None else min(min_off * 0.999 + off * 0.001, off)
                stale_ms = 1000 * (off - min(min_off, 0))
                if stale_ms > MAX_STALE_MS:
                    await self.resync(ws, f"stale {stale_ms:.0f}ms")
                    raise WSClosed("stale")
                state["mic_chunks"] += 1
                state["mic_peak"] = max(state["mic_peak"], peak_s16(pcm))
                if "mic" in wavs:
                    wavs["mic"].writeframes(pcm)
                # Haru発話中に端末の上りに音声があることのログ（開始時だけ出す）
                voice = state["spk_active"] and peak_s16(pcm) >= SPK_ACTIVE_PEAK * 5 and not flags & F_MUTED
                if voice and not voice_on:
                    log.info("mic voice during Haru speech (peak=%d idx=%d)", peak_s16(pcm), idx)
                voice_on = voice
                await native.send(N_AUDIO, s16_to_native(pcm))

        tasks = [asyncio.ensure_future(downlink()), asyncio.ensure_future(uplink())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, (WSClosed, asyncio.IncompleteReadError, ConnectionError)):
                    raise exc
        finally:
            for t in tasks:
                t.cancel()
            for w in wavs.values():
                w.close()
            log.info("session end: %d frames out, %d mic chunks in, %.1fs", state["frames"], state["mic_chunks"], time.perf_counter() - t_ready)

    async def resync(self, ws: WebSocket, reason: str) -> None:
        log.warning("resync: %s", reason)
        try:
            await ws.send(json.dumps({"t": "error", "code": "resync", "message": reason, "fatal": True}))
        except Exception:
            pass


async def amain(args) -> None:
    relay = Relay(args.native_socket, args.language, args.mode, args.record_dir)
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
    p.add_argument("--record-dir", help="指定すると上り(mic)/下り(spk)を 24kHz mono WAV で保存する（検証用。音声が残るので扱いに注意）")
    p.add_argument("--mode", choices=("full", "mute"), default="full", help="mute: エコー対策。Haru発話中は端末が上りをゼロにする")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
