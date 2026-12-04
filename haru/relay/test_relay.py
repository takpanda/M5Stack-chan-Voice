"""relay.py のテスト。偽のnativeサーバーと偽の端末(WebSocketクライアント)で一連の流れを確認する。

    python3 -m unittest test_relay -v
"""
import asyncio
import json
import time
import os
import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np

import relay as R


def mask_frame(op: int, data: bytes) -> bytes:
    """クライアント→サーバーのマスク付きWSフレーム。"""
    n = len(data)
    head = bytes((0x80 | op,))
    if n < 126:
        head += bytes((0x80 | n,))
    else:
        head += bytes((0x80 | 126,)) + struct.pack(">H", n)
    key = b"\x01\x02\x03\x04"
    return head + key + bytes(b ^ key[i % 4] for i, b in enumerate(data))


class Client:
    def __init__(self, r, w):
        self.r, self.w = r, w
        self.ws = R.WebSocket(r, w)

    async def send_json(self, o):
        try:
            self.w.write(mask_frame(1, json.dumps(o).encode()))
            await self.w.drain()
        except ConnectionError:   # 中継が先に閉じた場合
            pass

    async def send_bin(self, b):
        try:
            self.w.write(mask_frame(2, b))
            await self.w.drain()
        except ConnectionError:   # 中継がresync等で先に閉じた場合
            pass

    def watch_resync(self):
        """バックグラウンドで resync エラーを待つ（送信失敗で受信バッファが失われるのを避ける）。"""
        async def run():
            try:
                while True:
                    m = await self.ws.recv()
                    if isinstance(m, str) and json.loads(m).get("code") == "resync":
                        return json.loads(m)
            except R.WSClosed:
                return None
        return asyncio.ensure_future(run())

    async def recv(self):
        return await asyncio.wait_for(self.ws.recv(), 5)


OPENED = []


async def open_client(port):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    OPENED.append(w)
    w.write(b"GET /audio HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
    await w.drain()
    head = await r.readuntil(b"\r\n\r\n")
    assert b"101" in head and b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in head
    return Client(r, w)


class FakeNative:
    """START後にHELLOとフレームを返し、AUDIOを記録する偽サーバー。"""

    def __init__(self, path):
        self.path, self.audio = path, []
        self.started = None

    async def handle(self, r, w):
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        kind, payload = await n.read()
        assert kind == R.N_START
        self.started = json.loads(payload)
        await n.send(R.N_HELLO, b"{}")
        ramp = (np.arange(3200) % 1000 / 1000.0 * 0.5).astype("<f4")
        up = np.repeat(ramp, 2)
        await n.send(R.N_FRAME, struct.pack("<If", 0, 50.0) + up.tobytes())
        await n.send(R.N_TEXT, "こんにちは".encode())
        try:
            while True:
                kind, payload = await n.read()
                if kind == R.N_AUDIO:
                    self.audio.append(payload)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()


class Conversion(unittest.TestCase):
    def test_roundtrip(self):
        x = (np.sin(np.arange(800) / 5) * 20000).astype("<i2").tobytes()
        back = R.native_to_s16(R.s16_to_native(x))
        a, b = np.frombuffer(x, "<i2").astype(int), np.frombuffer(back, "<i2").astype(int)
        self.assertLessEqual(np.abs(a - b).max(), 1)

    def test_native_downsample_recovers(self):
        up = R.s16_to_native(bytes(1600))
        self.assertEqual(len(up), 800 * 2 * 4)

    def test_pack_audio(self):
        m = R.pack_audio(R.KIND_SPK, R.F_FRAME_END, 0x10001, 5, b"\x01\x00")
        self.assertEqual(struct.unpack("<BBHI", m[:8]), (2, 8, 1, 5))

    def test_split_frame(self):
        self.assertEqual([len(c) for c in R.split_frame(bytes(6400))], [1600] * 4)


class Session(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sock = os.path.join(self.tmp, "n.sock")
        self.native = FakeNative(self.sock)
        self.nserver = await asyncio.start_unix_server(self.native.handle, path=self.sock)
        self.relay = R.Relay(self.sock, mode="full")
        self.server = await asyncio.start_server(self.relay.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        while OPENED:
            OPENED.pop().close()
        self.server.close()
        self.nserver.close()
        await self.server.wait_closed()
        await asyncio.sleep(0.05)

    async def handshake(self, c):
        await c.send_json({"t": "hello", "proto": 1, "device_id": "t", "fw": "t", "rates": [24000], "modes": ["full"], "chunk_samples": 800})
        cfg = json.loads(await c.recv())
        self.assertEqual((cfg["t"], cfg["sample_rate"], cfg["chunk_samples"]), ("config", 24000, 800))
        await c.send_json({"t": "start", "language": "ja"})

    async def test_host_reference_sent_and_device_value_ignored(self):
        self.relay.reference_path = "/host/approved/ja.flac"
        c = await open_client(self.port)
        await c.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await c.recv())["t"], "config")
        await c.send_json({"t": "start", "language": "ja", "reference_path": "/ignored.flac"})
        self.assertTrue(json.loads(await c.recv())["ok"])
        self.assertEqual(self.native.started["reference_path"], "/host/approved/ja.flac")

    async def test_full_flow(self):
        c = await open_client(self.port)
        await self.handshake(c)
        ready = json.loads(await c.recv())
        self.assertTrue(ready["ok"])
        spk = []
        while len(spk) < 4:
            m = await c.recv()
            if isinstance(m, bytes):
                spk.append(m)
        self.assertEqual([m[1] & R.F_FRAME_END for m in spk], [0, 0, 0, 8])
        self.assertEqual([struct.unpack("<I", m[4:8])[0] for m in spk], [0, 800, 1600, 2400])
        self.assertTrue(all(len(m) == 8 + 1600 for m in spk))
        mic = (np.ones(800) * 3000).astype("<i2").tobytes()
        for i in range(3):
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 800, mic))
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.native.audio), 3)
        self.assertEqual(len(self.native.audio[0]), 800 * 2 * 4)
        self.assertEqual(self.native.started["language"], "ja")
        self.assertNotIn("reference_path", self.native.started)

    async def _mic_to_native(self, relay_kwargs, rec_dir=None):
        self.relay.aec = relay_kwargs
        from pathlib import Path
        self.relay.record_dir = Path(rec_dir) if rec_dir else None
        c = await open_client(self.port)
        await self.handshake(c)
        await c.recv()
        mic = (np.ones(800) * 3000).astype("<i2").tobytes()
        for i in range(3):
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 800, mic))
        await asyncio.sleep(0.3)
        if rec_dir:   # 録音はセッション終了で閉じる（trace の書き出し）
            c.w.close()
            await asyncio.sleep(0.3)
        return mic

    async def test_aec_passes_mic_unchanged_when_disabled(self):
        mic = await self._mic_to_native(False)
        self.assertEqual(self.native.audio[0][:3200], R.s16_to_native(mic)[:3200])

    async def test_aec_enabled_records_raw_and_processed(self):
        from pathlib import Path
        await self._mic_to_native(True, self.tmp)
        self.assertEqual(len(self.native.audio), 3)
        self.assertEqual(len(self.native.audio[0]), 800 * 2 * 4)
        names = {p.name.split("-", 2)[-1] for p in Path(self.tmp).glob("*-*")}
        self.assertIn("mic_aec.wav", names)
        trace = next(Path(self.tmp).glob("*-trace.csv")).read_text()
        self.assertIn("raw_peak=3000", trace)

    async def test_gap_filled_and_big_gap_resync(self):
        c = await open_client(self.port)
        await self.handshake(c)
        await c.recv()
        mic = bytes(1600)
        await c.send_bin(R.pack_audio(R.KIND_MIC, 0, 0, 0, mic))
        await c.send_bin(R.pack_audio(R.KIND_MIC, R.F_OVERRUN, 1, 1600, mic))  # 800サンプル(33ms)欠落 → 補填
        await asyncio.sleep(0.2)
        self.assertEqual(sum(len(a) for a in self.native.audio), (800 + 800 + 800) * 8)
        await c.send_bin(R.pack_audio(R.KIND_MIC, 0, 2, 1600 + 800 + 24000, mic))  # 1秒欠落 → resync
        err = None
        for _ in range(20):
            m = await c.recv()
            if isinstance(m, str) and json.loads(m).get("code") == "resync":
                err = json.loads(m)
                break
        self.assertIsNotNone(err)

    async def test_busy_and_proto_mismatch(self):
        c1 = await open_client(self.port)
        await self.handshake(c1)
        await c1.recv()
        c2 = await open_client(self.port)
        self.assertEqual(json.loads(await c2.recv())["code"], "busy")
        await c1.send_json({"t": "stop", "reason": "x"})

    async def test_proto_mismatch(self):
        c = await open_client(self.port)
        await c.send_json({"t": "hello", "proto": 1, "rates": [16000], "modes": ["full"]})
        self.assertEqual(json.loads(await c.recv())["code"], "proto_mismatch")

    async def test_non_audio_path_rejected(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        OPENED.append(w)
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        await w.drain()
        self.assertIn(b"404", await r.readline())


class SlowNative(FakeNative):
    """STARTを受けてもHELLOを返さない（プリフィルが終わらない）native。"""

    async def handle(self, r, w):
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        await n.read()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass
        finally:
            w.close()


class Release(unittest.IsolatedAsyncioTestCase):
    """各段階の期限・切断で唯一のセッション枠が解放され、次の端末が接続できること。"""

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sock = os.path.join(self.tmp, "n.sock")
        self.servers = []

    async def asyncTearDown(self):
        while OPENED:
            OPENED.pop().close()
        for s in self.servers:
            s.close()
        await asyncio.sleep(0.05)

    async def boot(self, native_cls=FakeNative, **kw):
        self.native = native_cls(self.sock)
        ns = await asyncio.start_unix_server(self.native.handle, path=self.sock)
        relay = R.Relay(self.sock, **{"mode": "full", **kw})
        srv = await asyncio.start_server(relay.handle, "127.0.0.1", 0)
        self.servers += [ns, srv]
        return srv.sockets[0].getsockname()[1]

    async def full_session_ok(self, port):
        """新しい端末が busy にならず ready まで進めること。"""
        c = await open_client(port)
        await c.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await c.recv())["t"], "config")
        await c.send_json({"t": "start"})
        self.assertEqual(json.loads(await c.recv())["t"], "ready")
        return c

    async def test_output_gain_applied_to_ws_pcm(self):
        """送信時にゲインを渡し忘れると検出できるよう、WebSocket受信PCMのピークで検証する。"""
        async def peak(gain):
            port = await self.boot(output_gain=gain)
            c = await open_client(port)
            await c.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
            await c.recv()
            await c.send_json({"t": "start"})
            self.assertEqual(json.loads(await c.recv())["t"], "ready")
            chunks = []
            while len(chunks) < 4:
                m = await c.recv()
                if isinstance(m, bytes):
                    chunks.append(np.frombuffer(m[8:], dtype="<i2"))
            return int(np.abs(np.concatenate(chunks)).max())

        full = await peak(1.0)
        gained = await peak(0.75)
        self.assertGreater(full, 0)
        self.assertAlmostEqual(gained / full, 0.75, delta=0.01)

    async def test_hello_timeout_releases_slot(self):
        port = await self.boot(hello_timeout=0.3)
        c1 = await open_client(port)           # helloを送らない
        msg = json.loads(await c1.recv())
        self.assertEqual(msg["code"], "timeout")
        await asyncio.sleep(0.1)
        await self.full_session_ok(port)

    async def test_start_timeout_releases_slot(self):
        port = await self.boot(start_timeout=0.3)
        c1 = await open_client(port)
        await c1.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        await c1.recv()                         # config。startは送らない
        self.assertEqual(json.loads(await c1.recv())["code"], "timeout")
        await asyncio.sleep(0.1)
        await self.full_session_ok(port)

    async def test_prefill_timeout_releases_slot(self):
        port = await self.boot(SlowNative, prefill_timeout=0.3)
        c1 = await open_client(port)
        await c1.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        await c1.recv()
        await c1.send_json({"t": "start"})
        self.assertEqual(json.loads(await c1.recv())["code"], "timeout")
        await asyncio.sleep(0.1)
        c2 = await open_client(port)            # busyではなくhelloを受け付ける
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await c2.recv())["t"], "config")

    async def test_disconnect_during_prefill_releases_slot(self):
        port = await self.boot(SlowNative, prefill_timeout=30)
        c1 = await open_client(port)
        await c1.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        await c1.recv()
        await c1.send_json({"t": "start"})
        await asyncio.sleep(0.2)
        c1.w.close()                            # プリフィル中に切断
        await asyncio.sleep(0.3)
        c2 = await open_client(port)
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await c2.recv())["t"], "config")

    async def test_control_messages_do_not_extend_mic_timeout(self):
        port = await self.boot(mic_timeout=0.5)
        c = await self.full_session_ok(port)
        mic = bytes(1600)
        w = c.watch_resync()
        await c.send_bin(R.pack_audio(R.KIND_MIC, 0, 0, 0, mic))
        for _ in range(8):                      # pingだけを続ける（有効なMICは来ない）
            await c.send_json({"t": "ping", "ts": 1})
            await asyncio.sleep(0.1)
        got = await asyncio.wait_for(w, 5)
        self.assertIsNotNone(got)
        self.assertIn("no valid mic", got["message"])

    async def test_invalid_length_mic_is_not_valid(self):
        port = await self.boot(mic_timeout=0.5)
        c = await self.full_session_ok(port)
        w = c.watch_resync()
        for i in range(8):                      # 長さ不正のバイナリだけ続ける
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 100, bytes(200)))
            await asyncio.sleep(0.1)
        self.assertIsNotNone(await asyncio.wait_for(w, 5))

    async def test_sustained_moderate_stale_resyncs(self):
        port = await self.boot(stale_sustain=0.4, mic_timeout=5)
        c = await self.full_session_ok(port)
        mic = bytes(1600)
        # 実時間より遅れて届く（期待時刻に対し約300ms遅れ）上りを、基準を作った後に続ける
        for i in range(10):
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 800, mic))
            await asyncio.sleep(0.0333)
        idx = 10 * 800
        got = None
        for k in range(60):
            # 送信を意図的に間引き、idx の進み(33ms/チャンク)より壁時計を遅らせる → 古さ約300ms
            await asyncio.sleep(0.0333 + 0.012)
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, 10 + k, idx, mic))
            idx += 800
            try:
                while True:
                    m = await asyncio.wait_for(c.ws.recv(), 0.001)
                    if isinstance(m, str) and json.loads(m).get("code") == "resync":
                        got = json.loads(m)
                        break
            except asyncio.TimeoutError:
                pass
            if got:
                break
        self.assertIsNotNone(got)
        self.assertIn("stale>200ms", got["message"])


class StuckNative(FakeNative):
    """HELLO/最初のフレーム後、AUDIOを一切読まない（ソケットバッファが詰まる）native。"""

    async def handle(self, r, w):
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        await n.read()
        await n.send(R.N_HELLO, b"{}")
        await n.send(R.N_FRAME, struct.pack("<If", 0, 50.0) + bytes(3200 * 2 * 4))
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            pass
        finally:
            w.close()


class FloodNative(FakeNative):
    """HELLO後に大量の下りフレームを送り続ける native（端末が読まないと中継の端末向け書き込みが詰まる）。"""

    async def handle(self, r, w):
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        await n.read()
        await n.send(R.N_HELLO, b"{}")
        try:
            for i in range(3000):
                await n.send(R.N_FRAME, struct.pack("<If", i, 50.0) + bytes(3200 * 2 * 4))
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            w.close()


class Backpressure(Release):
    async def test_stuck_native_releases_slot(self):
        port = await self.boot(StuckNative, send_timeout=0.5, mic_timeout=30)
        c1 = await self.full_session_ok(port)
        mic = bytes(1600)
        for i in range(400):                    # nativeが読まないので、中継のnative送信が詰まる
            await c1.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 800, mic))
            if i % 20 == 0:
                await asyncio.sleep(0.01)
        await asyncio.sleep(1.5)
        c2 = await open_client(port)            # 枠が解放され、busy にならない
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await asyncio.wait_for(c2.recv(), 3))["t"], "config")

    async def test_prefill_inbox_overflow_releases_slot_promptly(self):
        """プリフィル中に受信キューが満杯になっても、期限(120秒相当)を待たずに枠が空く。"""
        port = await self.boot(SlowNative, prefill_timeout=30, inbox_max=2)
        c1 = await open_client(port)
        await c1.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        await c1.recv()
        await c1.send_json({"t": "start"})
        await asyncio.sleep(0.2)
        for i in range(50):                     # プリフィル中に大量のMICを送る
            await c1.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 800, bytes(1600)))
        await asyncio.sleep(0.5)                # 30秒の期限より十分短い時間で解放されること
        c2 = await open_client(port)
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await asyncio.wait_for(c2.recv(), 3))["t"], "config")

    async def test_get_raises_when_dead_even_if_queue_full(self):
        q = asyncio.Queue(1)
        q.dead = asyncio.Event()
        q.put_nowait("x")
        q.dead.set()
        self.assertEqual(await R.Relay._get(q), "x")      # 残りは読み出せる
        with self.assertRaises(R.WSClosed):
            await R.Relay._get(q)                          # 空になれば終了を伝える

    async def test_native_write_timeout_releases_slot(self):
        """受信キュー超過ではなく、native向け書き込みの期限だけで枠が空く（キューは十分大きい）。"""
        port = await self.boot(StuckNative, send_timeout=0.5, mic_timeout=30, inbox_max=100000)
        c1 = await self.full_session_ok(port)
        for i in range(300):
            await c1.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * 800, bytes(1600)))
            await asyncio.sleep(0.005)
        await asyncio.sleep(1.5)
        c2 = await open_client(port)
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await asyncio.wait_for(c2.recv(), 3))["t"], "config")

    async def test_device_write_timeout_releases_slot(self):
        """端末が受信しない（下りの書き込みが詰まる）場合に、書き込み期限で枠が空く。"""
        port = await self.boot(FloodNative, send_timeout=0.5, mic_timeout=30, inbox_max=100000)
        c1 = await open_client(port)
        await c1.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        await c1.recv()
        await c1.send_json({"t": "start"})
        # 以後 c1 は一切読まない（TCPの受信バッファが詰まる）
        await asyncio.sleep(2.5)
        c2 = await open_client(port)
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})
        self.assertEqual(json.loads(await asyncio.wait_for(c2.recv(), 3))["t"], "config")

    async def test_default_mode_is_mute_and_unsupported_is_error(self):
        port = await self.boot(mode="mute")
        c = await open_client(port)
        await c.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full", "mute"]})
        self.assertEqual(json.loads(await c.recv())["mode"], "mute")
        self.assertEqual(R.Relay("x").mode, "mute")
        c2_port = await self.boot(mode="mute")
        c2 = await open_client(c2_port)
        await c2.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["full"]})   # muteに非対応
        self.assertEqual(json.loads(await c2.recv())["code"], "proto_mismatch")


class ChattyNative(FakeNative):
    """ユーザーが話さなくても、フレームを連続で出し続ける偽native（Haruの自発発話の再現）。
    frames 個の発話を出した後、上りに大きな音声が来たら、もう1回 answer_frames 個の発話を出す。"""
    frames = 20
    answer_frames = 3

    @staticmethod
    def _frame(i):
        up = np.repeat((np.arange(3200) % 1000 / 1000.0 * 0.5).astype("<f4"), 2)
        return struct.pack("<If", i, 50.0) + up.tobytes()

    async def handle(self, r, w):
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        kind, payload = await n.read()
        self.started = json.loads(payload)
        await n.send(R.N_HELLO, b"{}")
        try:
            for i in range(self.frames):
                await n.send(R.N_FRAME, self._frame(i))
                await asyncio.sleep(0.005)
            loud = 0
            while True:
                kind, payload = await n.read()
                loud += kind == R.N_AUDIO
                if loud >= 14:   # 上りが一定量届いてから応答する（内容は問わない。解除の可否は中継側の判定で決まる）
                    for i in range(self.answer_frames):
                        await n.send(R.N_FRAME, self._frame(100 + i))
                    break
            while True:
                await n.read()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()


class SpeechGuard(unittest.IsolatedAsyncioTestCase):
    """BEE-665: ユーザーの声が無いままHaruが話し続けたら再生を打ち切り、ユーザーが話すまで再開しない。"""

    async def asyncSetUp(self):
        self.sock = os.path.join(tempfile.mkdtemp(), "n.sock")
        self.servers = []

    async def asyncTearDown(self):
        while OPENED:
            OPENED.pop().close()
        for s in self.servers:
            s.close()
        await asyncio.sleep(0.05)

    async def boot(self, native_cls=ChattyNative, **kw):
        self.native = native_cls(self.sock)
        ns = await asyncio.start_unix_server(self.native.handle, path=self.sock)
        srv = await asyncio.start_server(R.Relay(self.sock, **kw).handle, "127.0.0.1", 0)
        self.servers += [ns, srv]
        return srv.sockets[0].getsockname()[1]

    async def ready_client(self, port):
        c = await open_client(port)
        await c.send_json({"t": "hello", "proto": 1, "rates": [24000], "modes": ["mute"]})
        self.assertEqual(json.loads(await c.recv())["t"], "config")
        await c.send_json({"t": "start"})
        self.assertEqual(json.loads(await c.recv())["t"], "ready")
        return c

    async def spk_frame_peaks(self, c, n_frames):
        """下りのPCMを1フレーム(4チャンク)ずつ、ピークで返す。"""
        peaks, cur = [], []
        while len(peaks) < n_frames:
            m = await c.recv()
            if isinstance(m, bytes) and m[0] == R.KIND_SPK:
                cur.append(int(np.abs(np.frombuffer(m[8:], dtype="<i2")).max()))
                if len(cur) == 4:
                    peaks.append(max(cur)); cur = []
        return peaks

    async def test_unprompted_speech_is_cut_at_limit(self):
        port = await self.boot(mode="mute", max_unprompted_speech=1.0)   # 1.0s = 7.5フレーム
        c = await self.ready_client(port)
        peaks = await self.spk_frame_peaks(c, 20)
        audible = [p > 0 for p in peaks]
        self.assertTrue(all(audible[:7]), peaks)          # 上限までは通す
        self.assertFalse(any(audible[7:]), peaks)         # 上限に達したフレーム以降はすべて無音（再開しない）

    async def test_normal_length_answer_is_not_cut(self):
        ChattyNative.frames = 10   # 1.33s の発話に対して上限 3s
        try:
            port = await self.boot(native_cls=ChattyNative, mode="mute", max_unprompted_speech=3.0)
            c = await self.ready_client(port)
            self.assertTrue(all(p > 0 for p in await self.spk_frame_peaks(c, 10)))
        finally:
            ChattyNative.frames = 20

    async def test_disabled_with_zero(self):
        port = await self.boot(native_cls=ChattyNative, mode="mute", max_unprompted_speech=0)
        c = await self.ready_client(port)
        self.assertTrue(all(p > 0 for p in await self.spk_frame_peaks(c, 20)))

    async def test_user_voice_releases_guard(self):
        port = await self.boot(native_cls=ChattyNative, mode="mute", max_unprompted_speech=1.0, resume_voice_ms=300)
        c = await self.ready_client(port)
        self.assertFalse(any(p > 0 for p in (await self.spk_frame_peaks(c, 20))[8:]))   # 打ち切り済み
        loud = (np.sin(np.arange(R.CHUNK) / 5.0) * 8000).astype("<i2").tobytes()
        for i in range(15):   # 500ms の声（Haruは無音中なので、非発話中の声として数える）
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * R.CHUNK, loud))
        peaks = await self.spk_frame_peaks(c, 3)   # ユーザーが話した後の応答は打ち切られない
        self.assertTrue(all(p > 0 for p in peaks), peaks)

    async def cut_client(self, **kw):
        port = await self.boot(native_cls=ChattyNative, mode="mute", max_unprompted_speech=1.0, **kw)
        c = await self.ready_client(port)
        await self.spk_frame_peaks(c, 20)   # 打ち切り済み
        return c

    async def test_silence_does_not_release_guard(self):
        c = await self.cut_client(resume_voice_ms=0)
        for i in range(30):
            await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * R.CHUNK, bytes(R.CHUNK * 2)))
        peaks = await self.spk_frame_peaks(c, 3)   # nativeは応答を出すが、解除されていないので無音のまま
        self.assertEqual(peaks, [0, 0, 0])

    async def test_voice_across_mic_gap_does_not_release_guard(self):
        c = await self.cut_client(resume_voice_ms=300)
        loud = (np.sin(np.arange(R.CHUNK) / 5.0) * 8000).astype("<i2").tobytes()
        idx = 0
        for n in (7, 7):   # 有音233ms + 欠落33ms + 有音233ms（各 <300ms）
            for _ in range(n):
                await c.send_bin(R.pack_audio(R.KIND_MIC, 0, idx, idx * R.CHUNK, loud)); idx += 1
            idx += 1   # 1チャンク欠落
        peaks = await self.spk_frame_peaks(c, 3)   # nativeは応答を出すが、解除されていないので無音のまま
        self.assertEqual(peaks, [0, 0, 0])

    def test_resume_voice_ms_must_be_positive(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "relay.local.json"
            with self.assertRaises(ValueError):
                R.resolve_guard_setting(config, "resume_voice_ms", 0, 300.0, allow_zero=False)
            self.assertEqual(R.resolve_guard_setting(config, "resume_voice_ms", 100, 300.0, allow_zero=False), 100.0)

    def test_resolve_guard_setting_precedence_and_validation(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "relay.local.json"
            f = lambda cli=None: R.resolve_guard_setting(config, "max_unprompted_speech_s", cli, 15.0)
            self.assertEqual(f(), 15.0)
            config.write_text(json.dumps({"max_unprompted_speech_s": 8}))
            self.assertEqual(f(), 8.0)
            self.assertEqual(f(20), 20.0)
            self.assertEqual(f(0), 0.0)
            for bad in (-1, "10", True, None.__class__):
                with self.assertRaises(ValueError):
                    f(bad) if bad is not None.__class__ else R.resolve_guard_setting(config, "x", float("inf"), 1.0)


class PacedNative(ChattyNative):
    """実時間に近い間隔でフレームを出す偽native（BEE-666）。1回目の接続は長い旧応答（ピーク約16380）を出し続ける。
    interruptで作り直された2回目以降の接続は、restart_delay 秒後にHELLOを返し、その後に上りを受けたら新応答（ピーク約6550）を出す。"""
    frames = 60
    answer_frames = 3
    pace = 0.04
    restart_delay = 0.3
    gap = None                  # (開始, 終了) フレーム番号: 旧応答の途中に入れる無音の間
    no_hello = False            # 作り直し後の接続でHELLOを返さない（プリフィルが終わらない native）
    echo = False                # 作り直し後の接続は、上り4チャンクごとに1フレームを返す（出力を読まれないと詰まる native の再現）
    lockstep = False            # 作り直し後の接続は、上り4チャンクごとに1フレームを「送信し終えるまで」次の上りを読まない（入出力が互いを待つ native の再現）
    first_delay = 0.0           # echo: HELLO後、最初のフレームを出すまでの待ち（その間の上りは溜め、以降は約50msごとに1フレーム）

    def __init__(self, path):
        super().__init__(path)
        self.conns = 0
        self.old_closed = asyncio.Event()
        self.early_audio = 0    # 作り直し後の接続で、HELLO前に届いた上りチャンク数（0であるべき）
        self.audio2 = 0
        self.owed = 0
        self.audio2_peaks = []  # 作り直し後の接続が受けた上りチャンクのピーク（順序確認用）
        self.conn2_closed = asyncio.Event()

    @staticmethod
    def _silent(i):
        return struct.pack("<If", i, 50.0) + bytes(3200 * 2 * 4)

    async def handle(self, r, w):
        self.conns += 1
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        kind, payload = await n.read()
        self.started = json.loads(payload)
        if self.conns == 1:
            await n.send(R.N_HELLO, b"{}")
            try:
                for i in range(self.frames):
                    gap = self.gap and self.gap[0] <= i < self.gap[1]
                    await n.send(R.N_FRAME, self._silent(i) if gap else self._frame(i))
                    await asyncio.sleep(self.pace)
                while True:   # 旧セッションは黙ったまま続く（上りは読み捨て）
                    await n.send(R.N_FRAME, self._silent(self.frames))
                    await asyncio.sleep(self.pace)
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                self.old_closed.set()
                w.close()
            return
        hello_sent = False

        async def drain():
            while True:
                kind, _ = await n.read()
                if kind == R.N_AUDIO:
                    if not hello_sent:
                        self.early_audio += 1
                    self.audio2 += 1
                    self.audio2_peaks.append(float(np.abs(np.frombuffer(_, dtype="<f4")).max()))
                    if self.echo and hello_sent and self.audio2 % 4 == 0:
                        self.owed += 1

        reader = asyncio.ensure_future(drain())
        try:
            await asyncio.sleep(self.restart_delay)   # プリフィル
            if self.no_hello:
                await reader   # HELLOを返さない。中継が接続を閉じる（EOF）まで待つ
                return
            await n.send(R.N_HELLO, b"{}")
            hello_sent = True
            if self.lockstep:
                reader.cancel()   # drain は使わない。入力は下で1チャンクずつ読む
                await asyncio.gather(reader, return_exceptions=True)
                while True:
                    kind, data = await n.read()
                    if kind != R.N_AUDIO:
                        continue
                    self.audio2 += 1
                    self.audio2_peaks.append(float(np.abs(np.frombuffer(data, dtype="<f4")).max()))
                    if self.audio2 % 4 == 0:
                        up = np.repeat((np.arange(3200) % 1000 / 1000.0 * 0.2).astype("<f4"), 2)
                        await n.send(R.N_FRAME, struct.pack("<If", 200 + self.audio2, 50.0) + up.tobytes())   # 出力が詰まると、次の入力を読めない
            if self.echo:
                async def produce():
                    await asyncio.sleep(self.first_delay)
                    k = 0
                    while True:
                        if self.owed:
                            self.owed -= 1
                            k += 1
                            up = np.repeat((np.arange(3200) % 1000 / 1000.0 * 0.2).astype("<f4"), 2)
                            await n.send(R.N_FRAME, struct.pack("<If", 200 + k, 50.0) + up.tobytes())
                            await asyncio.sleep(0.05)
                        else:
                            await asyncio.sleep(0.01)
                prod = asyncio.ensure_future(produce())
                try:
                    await reader
                finally:
                    prod.cancel()
                return
            while self.audio2 < 5:
                await n.send(R.N_FRAME, self._silent(0))
                await asyncio.sleep(self.pace)
            for j in range(self.answer_frames):
                up = np.repeat((np.arange(3200) % 1000 / 1000.0 * 0.2).astype("<f4"), 2)
                await n.send(R.N_FRAME, struct.pack("<If", 100 + j, 50.0) + up.tobytes())
                await asyncio.sleep(self.pace)
            while True:
                await n.send(R.N_FRAME, self._silent(0))
                await asyncio.sleep(self.pace)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            reader.cancel()
            w.close()
            self.conn2_closed.set()


class QuietNative(FakeNative):
    """Haruが話していない（無音フレームだけ返し、speak_after フレーム目以降は発話する）偽native。"""
    speak_after = 10**9

    async def handle(self, r, w):
        n = R.Native(r, w)
        await n.send(R.N_ASSETS, b"{}")
        await n.read()
        await n.send(R.N_HELLO, b"{}")
        try:
            for i in range(200):
                body = np.repeat((np.arange(3200) % 1000 / 1000.0 * 0.5).astype("<f4"), 2).tobytes() if i >= self.speak_after else bytes(3200 * 2 * 4)
                await n.send(R.N_FRAME, struct.pack("<If", i, 50.0) + body)
                await asyncio.sleep(0.04)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()


class Interrupt(SpeechGuard):
    """BEE-666: 端末のタップ停止（interrupt）で、Haruの今の応答を打ち切る（nativeセッションを作り直す）。"""

    def mic_feeder(self, c, n=300, loud_chunks=0):
        loud = (np.sin(np.arange(R.CHUNK) / 5.0) * 8000).astype("<i2").tobytes()

        async def feed():   # 実時間より少し速く流す（1秒無入力で resync されるため、常に流す）
            for i in range(n):
                await c.send_bin(R.pack_audio(R.KIND_MIC, 0, i, i * R.CHUNK, loud if i < loud_chunks else bytes(R.CHUNK * 2)))
                await asyncio.sleep(0.03)
        return asyncio.ensure_future(feed())

    async def interrupt_and_collect(self, gap=None, loud_chunks=300, restart_delay=0.3):
        PacedNative.gap, PacedNative.restart_delay = gap, restart_delay
        try:
            port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0)
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c, loud_chunks=loud_chunks)
            try:
                peaks = []
                while len(peaks) < 150 and sum(1 for p in peaks if 5000 < p < 8000) < 3:
                    peaks += await self.spk_frame_peaks(c, 1)
            finally:
                t.cancel()
            return peaks
        finally:
            PacedNative.gap, PacedNative.restart_delay = None, 0.3

    async def test_interrupt_restarts_session_and_old_response_never_returns(self):
        peaks = await self.interrupt_and_collect()
        self.assertFalse(any(p > 10000 for p in peaks[3:]), peaks)                   # 旧応答（約16380）は二度と再生されない（先頭は送信中だった分）
        self.assertGreaterEqual(sum(1 for p in peaks if 5000 < p < 8000), 3, peaks)   # 新セッションの応答（約6550）は通る
        self.assertTrue(self.native.old_closed.is_set())                             # 旧セッションは閉じられた
        self.assertEqual(self.native.conns, 2)
        self.assertEqual(self.native.early_audio, 0)                                 # 作り直し中（HELLO前）の上りはnativeへ送らない

    async def test_long_pause_in_old_response_does_not_revive_it(self):
        peaks = await self.interrupt_and_collect(gap=(14, 24))   # 旧応答の途中に約1.3秒の間
        self.assertFalse(any(p > 10000 for p in peaks[3:]), peaks)

    async def test_new_session_answers_even_if_user_stopped_early(self):
        peaks = await self.interrupt_and_collect(loud_chunks=14, restart_delay=0.2)   # 約467msで話し終えた後も、新セッションは上りを受けて応答する
        self.assertGreaterEqual(sum(1 for p in peaks if 5000 < p < 8000), 3, peaks)

    async def test_playback_silent_during_restart(self):
        peaks = await self.interrupt_and_collect(restart_delay=1.0)
        first_new = next(i for i, p in enumerate(peaks) if 5000 < p < 8000)
        self.assertTrue(all(p == 0 for p in peaks[3:first_new]), peaks)   # プリフィル中は無音（旧応答も新応答も出ない）

    async def test_user_speech_right_after_tap_is_held_and_delivered_in_order(self):
        # プリフィル(0.8秒)中に約467ms話し、その後は無音。保持した有音入力が、準備完了後に先頭から新nativeへ届く
        await self.interrupt_and_collect(loud_chunks=14, restart_delay=0.8)
        peaks = self.native.audio2_peaks
        self.assertEqual(self.native.early_audio, 0)
        voiced = [i for i, p in enumerate(peaks) if p > 0.05]
        self.assertGreaterEqual(len(voiced), 10, peaks)
        self.assertEqual(voiced, list(range(voiced[0], voiced[0] + len(voiced))), peaks)   # 連続（順序・欠落なし）
        self.assertLess(voiced[0], 3, peaks)                                               # 先頭付近から届く（古い方から捨てられていない）

    async def test_device_keeps_receiving_silent_frames_during_restart(self):
        # 1秒を超えるプリフィルの間も、下りの無音フレームが途切れない（端末が stalled で再接続しない）。WebSocketは維持される
        PacedNative.restart_delay = 1.6
        try:
            port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0)
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c)
            stamps, ends, new_seen = [], 0, False
            try:
                while not new_seen:
                    m = await c.recv()
                    if isinstance(m, str):
                        self.assertNotEqual(json.loads(m).get("t"), "error")
                    elif m[0] == R.KIND_SPK:
                        stamps.append(time.monotonic())
                        ends += bool(m[1] & R.F_FRAME_END)
                        new_seen = 5000 < int(np.abs(np.frombuffer(m[8:], dtype="<i2")).max()) < 8000
            finally:
                t.cancel()
            during = stamps[8:]   # 先頭は旧応答の送信中だった分
            self.assertGreater(len(during), 20)
            self.assertLess(max(b - a for a, b in zip(during, during[1:])), 0.5)   # 下りが0.5秒以上途切れない
            self.assertGreater(ends, 10)
        finally:
            PacedNative.restart_delay = 0.3

    async def test_held_mic_is_forwarded_while_new_native_output_is_read(self):
        # 保持した上り（約4秒分、ソケットのバッファに収まらない量）の転送中も、新nativeの出力を読み続ける。読まないと native が詰まり、中継の書き込みが進まず切断される
        # 入力4チャンクごとに出力1フレームを送信し終えるまで次の入力を読まない native なので、中継が出力を読まずに入力を送り続けると詰まる
        PacedNative.lockstep, PacedNative.restart_delay = True, 4.0
        try:
            port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0, send_timeout=1.0)
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c, loud_chunks=300)
            try:
                peaks, tot = [], 0
                while tot < 14:
                    got = await self.spk_frame_peaks(c, 1)
                    peaks += got
                    tot = sum(1 for p in peaks if 5000 < p < 8000)
            finally:
                t.cancel()
            self.assertGreaterEqual(tot, 14, peaks)
            voiced = [i for i, p in enumerate(self.native.audio2_peaks) if p > 0.05]
            self.assertEqual(voiced, list(range(voiced[0], voiced[0] + len(voiced))))   # 発話順どおり・欠落なし
        finally:
            PacedNative.lockstep, PacedNative.restart_delay = False, 0.3

    async def test_silence_frame_is_completed_before_switching_to_real_audio(self):
        # 無音フレームの途中（2チャンク目の送信直後）に HELLO が届いても、フレームを最後まで送ってから切り替える
        PacedNative.restart_delay = 0.2
        port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0)
        orig = R.WebSocket.send
        st = {"armed": False, "ends": 0, "done": False}

        async def slow_send(ws, payload):
            await orig(ws, payload)
            if st["armed"] and not st["done"] and isinstance(payload, bytes) and payload[0] == R.KIND_SPK:
                if payload[1] & R.F_FRAME_END:
                    st["ends"] += 1
                elif st["ends"] >= 1 and not any(payload[8:]):   # 中継が送る無音フレームの途中のチャンク
                    st["done"] = True
                    await asyncio.sleep(0.5)   # この間に新nativeがHELLOを返す
        R.WebSocket.send = slow_send
        try:
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            st["armed"] = True
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c, loud_chunks=300)
            msgs, new_seen = [], False
            try:
                while not new_seen:
                    m = await c.recv()
                    if isinstance(m, bytes) and m[0] == R.KIND_SPK:
                        msgs.append(m)
                        new_seen = 5000 < int(np.abs(np.frombuffer(m[8:], dtype="<i2")).max()) < 8000
            finally:
                t.cancel()
        finally:
            R.WebSocket.send = orig
            PacedNative.restart_delay = 0.3
        self.assertTrue(st["done"])
        seqs = [struct.unpack("<H", m[2:4])[0] for m in msgs]
        idxs = [struct.unpack("<I", m[4:8])[0] for m in msgs]
        self.assertEqual(seqs, [(seqs[0] + i) & 0xFFFF for i in range(len(seqs))])     # seq が連続（重複なし）
        self.assertEqual(idxs, [idxs[0] + R.CHUNK * i for i in range(len(idxs))])      # sample_idx が連続
        ends = [i for i, m in enumerate(msgs) if m[1] & R.F_FRAME_END]
        self.assertTrue(all(b - a == 4 for a, b in zip(ends, ends[1:])), ends)           # すべてのフレームが4チャンクで FRAME_END 終わり

    async def test_frames_after_restart_are_paced_to_playback_time(self):
        # 保持入力の一括転送で native が実時間より速く出力しても、端末へは音声の時間軸に合わせて送る（端末の上限400msを超えて先送りしない）
        await self.paced_delivery(first_delay=0.0)

    async def test_pacing_holds_when_first_frame_is_late(self):
        # 最初のフレームが HELLO から遅れても（キューが一時的に空になっても）、その後の連続出力に対する送出ペースを維持する
        await self.paced_delivery(first_delay=0.35)

    async def test_downlink_queue_is_bounded_when_device_is_slow(self):
        # 端末への送出が native の出力より継続して遅くても、キューは上限（1.5秒分）を超えない。超えたら古いフレームを捨てる
        ChattyNative.frames = 60
        orig = R.WebSocket.send

        async def slow_send(ws, payload):
            if isinstance(payload, bytes) and payload[0] == R.KIND_SPK:
                await asyncio.sleep(0.1)   # 1フレーム(4チャンク)=0.4秒 > 音声時間0.133秒
            await orig(ws, payload)
        R.WebSocket.send = slow_send
        try:
            port = await self.boot(native_cls=ChattyNative, mode="mute", max_unprompted_speech=0)
            c = await self.ready_client(port)
            t = self.mic_feeder(c, n=1000)
            got = 0
            try:
                with self.assertLogs("haru_relay", "WARNING") as cm:
                    while True:
                        try:
                            m = await asyncio.wait_for(c.ws.recv(), 3)
                        except (asyncio.TimeoutError, R.WSClosed):
                            break
                        got += isinstance(m, bytes) and bool(m[1] & R.F_FRAME_END)
            finally:
                t.cancel()
        finally:
            R.WebSocket.send = orig
            ChattyNative.frames = 20
        self.assertTrue(any("downlink queue overflow" in l for l in cm.output))
        self.assertLess(got, 30)   # 60フレーム中、上限を超えた分は捨てられた（無制限に溜めて全部送ると60）

    async def paced_delivery(self, first_delay):
        PacedNative.echo, PacedNative.restart_delay, PacedNative.first_delay = True, 1.5, first_delay
        try:
            port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0, send_timeout=2.0)
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c, loud_chunks=300)
            stamps, chunk_in_frame = [], 0   # 新応答フレームの最後のチャンクの到着時刻
            try:
                while len(stamps) < 14:
                    m = await c.recv()
                    if isinstance(m, bytes) and m[0] == R.KIND_SPK:
                        pk = int(np.abs(np.frombuffer(m[8:], dtype="<i2")).max())
                        if 5000 < pk < 8000 or (stamps and not m[1] & R.F_FRAME_END):
                            chunk_in_frame += 1
                        if m[1] & R.F_FRAME_END:
                            if chunk_in_frame:
                                stamps.append(time.monotonic())
                            chunk_in_frame = 0
            finally:
                t.cancel()
        finally:
            PacedNative.echo, PacedNative.restart_delay, PacedNative.first_delay = False, 0.3, 0.0
        frame_s = R.FRAME_SAMPLES / R.RATE
        ahead = [(k + 1) * frame_s - (ts - stamps[0]) for k, ts in enumerate(stamps)]   # 端末のバッファに溜まる音声（概算、再生開始を最初のフレームとして）
        self.assertLess(max(ahead), 0.4, ahead)

    async def test_end_after_hello_before_switch_releases_new_connection(self):
        # HELLO 受信後、無音フレームの完了待ちの間に END が来ても、新しい native 接続を閉じる
        PacedNative.restart_delay = 0.2
        port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0)
        orig = R.WebSocket.send
        st = {"armed": False, "ends": 0, "done": False}

        async def slow_send(ws, payload):
            await orig(ws, payload)
            if st["armed"] and not st["done"] and isinstance(payload, bytes) and payload[0] == R.KIND_SPK:
                if payload[1] & R.F_FRAME_END:
                    st["ends"] += 1
                elif st["ends"] >= 1 and not any(payload[8:]):
                    st["done"] = True
                    await asyncio.sleep(1.0)   # この間に HELLO が届き、続いて END が届く
        R.WebSocket.send = slow_send
        made, closed = [], set()
        orig_connect, orig_close = R.Native.connect.__func__, R.Native.close

        async def connect(cls, *a, **k):
            n = await orig_connect(cls, *a, **k)
            made.append(n)
            return n

        def close(self):
            closed.add(id(self))
            return orig_close(self)
        R.Native.connect, R.Native.close = classmethod(connect), close
        try:
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            st["armed"] = True
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c, loud_chunks=300)
            try:
                while not st["done"]:
                    await c.recv()
                await asyncio.sleep(0.5)   # HELLO 後
                await c.send_json({"t": "stop", "reason": "touch"})
                await asyncio.wait_for(self.native.conn2_closed.wait(), 3)
                await asyncio.sleep(0.3)
            finally:
                t.cancel()
        finally:
            R.WebSocket.send = orig
            R.Native.connect, R.Native.close = classmethod(orig_connect), orig_close
            PacedNative.restart_delay = 0.3
        self.assertEqual(len(made), 2)   # 最初の接続と、作り直しの新接続
        self.assertTrue(all(id(n) in closed for n in made))   # 新しい native 接続は明示的に閉じられた（GC任せにしない）

    async def test_restart_prefill_timeout_releases_new_connection(self):
        PacedNative.no_hello = True
        try:
            port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0, prefill_timeout=0.3)
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c)
            try:
                err = None
                while err is None:
                    m = await c.recv()
                    if isinstance(m, str) and json.loads(m).get("t") == "error":
                        err = json.loads(m)
            finally:
                t.cancel()
            self.assertEqual(err["code"], "prefill_failed")
            await asyncio.wait_for(self.native.conn2_closed.wait(), 2)   # 未採用の新接続は閉じられた
        finally:
            PacedNative.no_hello = False

    async def test_end_during_restart_releases_new_connection(self):
        PacedNative.no_hello = True
        try:
            port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0)
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 2)
            await c.send_json({"t": "interrupt"})
            await asyncio.sleep(0.3)
            await c.send_json({"t": "stop", "reason": "touch"})   # 再準備中に END
            await asyncio.wait_for(self.native.conn2_closed.wait(), 3)
        finally:
            PacedNative.no_hello = False

    async def test_interrupt_silences_remaining_chunks_of_inflight_frame(self):
        # 送信途中のフレーム: 1チャンク目を送った直後（2〜4チャンク目の前）に interrupt が届く
        port = await self.boot(native_cls=PacedNative, mode="mute", max_unprompted_speech=0)
        orig, n_spk = R.WebSocket.send, [0]

        async def slow_send(ws, payload):
            await orig(ws, payload)
            if isinstance(payload, bytes) and payload[0] == R.KIND_SPK:
                n_spk[0] += 1
                if n_spk[0] == 9:   # 3フレーム目の1チャンク目の直後で、中継の下り送信を止める
                    await asyncio.sleep(0.4)
        R.WebSocket.send = slow_send
        try:
            c = await self.ready_client(port)
            peaks = []
            while len(peaks) < 12:
                m = await c.recv()
                if isinstance(m, bytes) and m[0] == R.KIND_SPK:
                    peaks.append(int(np.abs(np.frombuffer(m[8:], dtype="<i2")).max()))
                    if len(peaks) == 9:
                        await c.send_json({"t": "interrupt"})
        finally:
            R.WebSocket.send = orig
        self.assertTrue(all(p > 0 for p in peaks[:9]), peaks)   # 1チャンク目までは有音
        self.assertEqual(peaks[9:12], [0, 0, 0], peaks)         # 同じフレームの残りチャンクは無音

    async def test_interrupt_while_idle_does_not_mute_next_answer(self):
        QuietNative.speak_after = 15
        try:
            port = await self.boot(native_cls=QuietNative, mode="mute")
            c = await self.ready_client(port)
            await c.send_json({"t": "interrupt"})
            await c.send_json({"t": "interrupt"})
            t = self.mic_feeder(c)
            try:
                peaks = await self.spk_frame_peaks(c, 25)
            finally:
                t.cancel()
            self.assertTrue(all(p > 0 for p in peaks[18:]), peaks)   # 無発話時のタップの後に出た応答は有音で届く
            self.assertEqual(self.native.conns if hasattr(self.native, "conns") else 1, 1)   # セッションは作り直さない
        finally:
            QuietNative.speak_after = 10**9

    async def test_interrupt_after_response_ended_is_ignored(self):
        port = await self.boot(native_cls=ChattyNative, mode="mute", max_unprompted_speech=0)
        ChattyNative.frames = 3
        try:
            c = await self.ready_client(port)
            await self.spk_frame_peaks(c, 3)
            await asyncio.sleep(R.INTERRUPT_GRACE_S + 0.2)
            await c.send_json({"t": "interrupt"})
            await c.send_json({"t": "ping", "ts": 2})
            while True:
                m = await c.recv()
                if isinstance(m, str) and json.loads(m).get("t") == "pong":
                    break
        finally:
            ChattyNative.frames = 20


class ReferenceConfigTest(unittest.TestCase):
    def test_persistent_file_cli_precedence_and_invalid_path(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            config = folder / "relay.local.json"
            self.assertIsNone(R.resolve_reference(config))
            voice = folder / "ja.flac"
            alternate = folder / "alternate.flac"
            voice.write_bytes(b"fixture")
            alternate.write_bytes(b"fixture")
            config.write_text(json.dumps({"reference_path": str(voice)}))
            self.assertEqual(R.resolve_reference(config), str(voice.resolve()))
            self.assertEqual(R.resolve_reference(config, str(alternate)), str(alternate.resolve()))
            with self.assertRaises(ValueError):
                R.resolve_reference(config, str(folder / "missing.flac"))
            with self.assertRaises(ValueError):
                R.resolve_reference(config, "relative.flac")


class OutputGainTest(unittest.TestCase):
    def test_native_to_s16_applies_gain_to_peak(self):
        # native_to_s16 は偶数番サンプル(index 0,2,..)だけ採用する。
        # 入力 [1.0, -1.0, 0.5, -0.2] の偶数番は [1.0, 0.5]。
        # gain=1.0 で max=32767(1.0→clip)、gain=0.75 で max≈24575。
        x = np.array([1.0, -1.0, 0.5, -0.2], dtype="<f4")
        full = np.frombuffer(R.native_to_s16(x.tobytes(), gain=1.0), dtype="<i2")
        gained = np.frombuffer(R.native_to_s16(x.tobytes(), gain=0.75), dtype="<i2")
        # 偶数番だけ拾うので長さ2
        self.assertEqual(len(full), 2)
        self.assertEqual(int(full.max()), 32767)
        self.assertEqual(int(gained.max()), 24575)   # 32767 * 0.75 を整数へ
        self.assertEqual(list(gained), [24575, 12287])   # 0.5*0.75=0.375 → *32767≈12287

    def test_resolve_output_gain_precedence_and_validation(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "relay.local.json"
            # 未設定 → 1.0
            self.assertEqual(R.resolve_output_gain(config), 1.0)
            # json から読む
            config.write_text(json.dumps({"output_gain": 0.8}))
            self.assertEqual(R.resolve_output_gain(config), 0.8)
            # CLI 優先（json を上書き）
            self.assertEqual(R.resolve_output_gain(config, 0.75), 0.75)
            # 異常値は ValueError（0 / 負 / 1超 / 文字列 / bool）
            for bad in (0, -0.5, 1.5, "x", True):
                with self.assertRaises(ValueError):
                    R.resolve_output_gain(config, bad)
            # json が非オブジェクト → ValueError
            config.write_text("[1,2,3]")
            with self.assertRaises(ValueError):
                R.resolve_output_gain(config)


class RecorderTest(unittest.TestCase):
    def test_chunk_pair_is_all_or_nothing(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            rec = R.Recorder(Path(d), 0.005, ("mic", "mic_aec"))   # 約5.2KB
            pcm = bytes(1600)
            rec.chunk({"mic": pcm, "mic_aec": pcm}); rec.event("mic_sent", 0, 0)
            self.assertTrue(rec.active)
            rec.chunk({"mic": pcm, "mic_aec": pcm})   # 2回目は上限を超えるので、どちらも書かない
            self.assertFalse(rec.active)
            sizes = {p.name.split("-", 2)[-1]: p.stat().st_size for p in Path(d).glob("*.wav")}
            self.assertEqual(sizes["mic.wav"], sizes["mic_aec.wav"])
            self.assertEqual(sizes["mic.wav"], 44 + 1600)

    def test_cap_stops_recording(self):
        d = tempfile.mkdtemp()
        rec = R.Recorder(__import__("pathlib").Path(d), 0.001)   # 約1KB
        rec.audio("mic", bytes(4000))
        self.assertFalse(rec.active)
        rec.audio("mic", bytes(4000))   # 停止後は何もしない（例外なし）
        rec.event("x", 0, 0)
        rec.close()

    def test_disabled_when_unwritable(self):
        rec = R.Recorder(__import__("pathlib").Path("/proc/nonexistent/x"), 1)
        self.assertFalse(rec.active)


if __name__ == "__main__":
    unittest.main()
