"""aec.py のテスト（シミュレーションしたエコー経路で、抑圧量と近端音声の通過を確認する）。

    python3 -m unittest test_aec -v
"""
import unittest

import numpy as np

from aec import CHUNK, RATE, EchoCanceller

JITTER_MS = 150
JIT = JITTER_MS * RATE // 1000


def simulate(seconds=20, near_at=None, delay=1500, nonlinear=True, seed=1):
    """音節状のノイズを参照に、遅延・反射・軽い非線形を通したエコー（+近端音声）のマイク信号を作る。"""
    rng = np.random.default_rng(seed)
    n = RATE * seconds
    env = np.repeat(rng.random(n // 2400 + 1) > 0.3, 2400)[:n]
    ref = (np.convolve(rng.standard_normal(n), np.ones(4) / 4, "same") * env * 8000).astype(np.int16)
    h = np.zeros(3000)
    h[delay], h[delay + 200], h[delay + 900] = 0.6, -0.3, 0.15
    echo = np.convolve(ref.astype(float), h)[:n]
    if nonlinear:
        echo = np.tanh(echo / 20000) * 20000
    near = np.zeros(n)
    if near_at is not None:
        a = int(near_at * RATE)
        near[a : a + RATE // 2] = rng.standard_normal(RATE // 2) * 3000
    mic = np.zeros(n)
    mic[JIT:] = echo[: n - JIT] + near[JIT:]   # 端末の上りidx ≒ 下りs + jitter
    mic += rng.standard_normal(n) * 20
    return ref, np.clip(mic, -32768, 32767).astype(np.int16), near


def run(ref, mic, **kw):
    a = EchoCanceller(JITTER_MS, **kw)
    out = []
    for k in range(len(ref) // CHUNK - 1):
        sl = slice(k * CHUNK, (k + 1) * CHUNK)
        a.push_ref(ref[sl].tobytes(), k * CHUNK)
        o, _ = a.process(mic[sl].tobytes(), k * CHUNK)
        out.append(np.frombuffer(o, "<i2"))
    return np.concatenate(out)


def rms(x, t0, t1):
    return float(np.sqrt((x[int(t0 * RATE) : int(t1 * RATE)].astype(float) ** 2).mean()))


class EchoCancellerTest(unittest.TestCase):
    def test_echo_is_suppressed_after_convergence(self):
        ref, mic, _ = simulate()
        out = run(ref, mic)
        # 収束後（8秒以降）のエコーは 20dB 以上小さくなる
        self.assertLess(rms(out, 8, 13.5), rms(mic, 8, 13.5) / 10)

    def test_near_end_speech_passes_during_echo(self):
        ref, mic, near = simulate(near_at=14)
        out = run(ref, mic)
        seg = slice(int(14 * RATE) + JIT, int(14.5 * RATE))
        self.assertGreater(rms(out, 14.2, 14.45), 0.5 * rms(near, 14.2, 14.45))
        self.assertGreater(float(np.abs(out[seg]).max()), 3000)

    def test_short_small_near_end_tone_over_strong_echo_is_kept(self):
        # 強いエコー中に重なる、エコーより小さい短い入力（BEE-658 レビュー指摘の再現）
        for nonlinear in (False, True):
            ref, mic, _ = simulate(nonlinear=nonlinear)
            t = np.arange(int(0.2 * RATE)) / RATE
            tone = (3000 * np.sin(2 * np.pi * 430 * t)).astype(int)
            a = int(9 * RATE) + JIT
            mic = mic.copy()
            mic[a : a + len(tone)] = np.clip(mic[a : a + len(tone)].astype(int) + tone, -32768, 32767)
            out = run(ref, mic)
            seg = out[a : a + len(tone)]
            chunks = [np.abs(seg[i : i + CHUNK]).max() for i in range(0, len(seg) - CHUNK + 1, CHUNK)]
            self.assertTrue(all(c > 1000 for c in chunks), (nonlinear, chunks))   # 上りの検出閾値(1000)を超える
            # 同じ区間のエコーのみ（トーンなし）は小さいまま
            self.assertLess(rms(out, 11, 12), rms(mic, 11, 12) / 10)   # -20dB 以上

    def test_weak_tone_over_very_strong_echo_is_kept(self):
        # マイクを3倍（強い回り込み）にし、ピーク1100の430Hzを5チャンク重ねる（BEE-658 再レビュー指摘）
        ref, mic, _ = simulate(nonlinear=True)
        mic = np.clip(mic.astype(int) * 3, -32768, 32767)
        t = np.arange(5 * CHUNK) / RATE
        tone = (1100 * np.sin(2 * np.pi * 430 * t)).astype(int)
        a = 9 * RATE + 2 * CHUNK
        base_out = run(ref, mic.astype(np.int16))
        mic2 = mic.copy()
        mic2[a : a + len(tone)] = np.clip(mic2[a : a + len(tone)] + tone, -32768, 32767)
        out = run(ref, mic2.astype(np.int16))
        seg = out[a : a + len(tone)].astype(float)
        self.assertTrue(all(np.abs(seg[i : i + CHUNK]).max() > 300 for i in range(0, len(seg), CHUNK)))
        # 入力由来の430Hz成分が出力に残る（振幅が入力の半分以上）
        comp = abs((seg * np.exp(-2j * np.pi * 430 * t)).mean()) * 2
        self.assertGreater(comp, 550)
        # トーンなしの同区間と同じ入力は抑圧される
        self.assertLess(float(np.abs(base_out[a : a + len(tone)]).max()), 150)

    def test_without_aec_echo_stays(self):
        ref, mic, _ = simulate()
        self.assertGreater(rms(mic, 8, 13.5), 1000)   # 比較用: 抑圧前のエコーは大きい

    def test_no_reference_is_passthrough(self):
        rng = np.random.default_rng(3)
        mic = (rng.standard_normal(RATE * 2) * 2000).astype(np.int16)
        a = EchoCanceller(JITTER_MS)
        out = np.concatenate([np.frombuffer(a.process(mic[k * CHUNK:(k + 1) * CHUNK].tobytes(), k * CHUNK)[0], "<i2")
                              for k in range(len(mic) // CHUNK)])
        self.assertLess(float(np.abs(out.astype(int) - mic[: len(out)]).max()), 3)

    def test_ref_gap_and_rewind_do_not_crash(self):
        a = EchoCanceller(JITTER_MS)
        c = np.zeros(CHUNK, "<i2").tobytes()
        a.push_ref(c, 0)
        a.push_ref(c, 10 * CHUNK)   # 穴
        a.push_ref(c, 2 * CHUNK)    # 逆行
        out, info = a.process(c, 0)
        self.assertEqual(len(out), CHUNK * 2)


if __name__ == "__main__":
    unittest.main()
