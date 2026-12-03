"""relay.py のテスト。偽のnativeサーバーと偽の端末(WebSocketクライアント)で一連の流れを確認する。

    python3 -m unittest test_relay -v
"""
import asyncio
import json
import os
import struct
import tempfile
import unittest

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
        self.w.write(mask_frame(1, json.dumps(o).encode()))
        await self.w.drain()

    async def send_bin(self, b):
        self.w.write(mask_frame(2, b))
        await self.w.drain()

    async def recv(self):
        return await asyncio.wait_for(self.ws.recv(), 5)


async def open_client(port):
    r, w = await asyncio.open_connection("127.0.0.1", port)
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
        self.relay = R.Relay(self.sock)
        self.server = await asyncio.start_server(self.relay.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        self.nserver.close()

    async def handshake(self, c):
        await c.send_json({"t": "hello", "proto": 1, "device_id": "t", "fw": "t", "rates": [24000], "modes": ["full"], "chunk_samples": 800})
        cfg = json.loads(await c.recv())
        self.assertEqual((cfg["t"], cfg["sample_rate"], cfg["chunk_samples"]), ("config", 24000, 800))
        await c.send_json({"t": "start", "language": "ja"})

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
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        await w.drain()
        self.assertIn(b"404", await r.readline())


if __name__ == "__main__":
    unittest.main()
