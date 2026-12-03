"""中継側の参照付きエコー抑圧（BEE-658）。numpy のみ。

中継は下り（Haruの出力）を正確に知っており、端末は上りidxと下りsを同じ時間軸で扱う
（上りidx ≒ 下りs + jitter_ms*24 + 音響/I2S遅延）。この下りを参照に、
  1. 分割ブロック周波数領域の適応フィルタ（PBFDAF / NLMS系）で線形エコーを引き、
  2. 残差が元のマイク音より十分小さい（=エコーだけ）チャンクは残留エコー抑圧で絞る
ことで、nativeに渡す上りからHaru自身の声を除く。端末の変更は不要。

使い方（1チャンク = 800サンプル）:
    aec = EchoCanceller(jitter_ms=150)
    aec.push_ref(spk_pcm_s16, spk_idx)         # 下りを端末へ送るたびに
    out_pcm, info = aec.process(mic_pcm_s16, mic_idx)   # 上りを native へ渡す前に
"""

from __future__ import annotations

import numpy as np

RATE = 24000
CHUNK = 800                     # 上りの固定チャンク長（33.3ms）。ブロック長と同じ
DEFAULT_PARTITIONS = 16         # 16 x 33ms = 533ms のエコー経路をカバー
PRE_MARGIN = CHUNK              # 参照を1チャンク分「早め」に取り、音響遅延の下限の不確かさを吸収する
REF_KEEP = RATE * 4             # 参照の保持量（4秒）
EPS = 1e-9
SUPPRESS_MARGIN = 2.0          # 基準の何倍までを「エコーのみ」とみなすか
BASE_RELAX = 1.002             # 通したチャンクごとに基準を緩める率（近端音声の最中は実質固定）


class EchoCanceller:
    def __init__(self, jitter_ms: int = 150, partitions: int = DEFAULT_PARTITIONS, mu: float = 0.3,
                 suppress_ratio: float = 0.02, suppress_floor: float = 0.0, ref_active_peak: float = 200 / 32768):
        self.B = CHUNK
        self.P = partitions
        self.mu = mu
        self.jitter_off = jitter_ms * RATE // 1000
        self.suppress_ratio = suppress_ratio     # 残差/推定エコーの上限（未収束時の初期基準。実測で下がる）
        self.suppress_floor = suppress_floor     # 抑圧時の最小ゲイン（0 = 完全に無音）
        self.ref_active = ref_active_peak
        self.W = np.zeros((self.P, self.B + 1), dtype=np.complex128)
        self.power = np.full(self.B + 1, 1e-4)   # 参照パワーの平滑値（ビンごと、全パーティション合計）
        self.ref = np.zeros(0, dtype=np.float32)
        self.ref_base = 0                        # self.ref[0] の下りサンプルidx
        self.ref_end = 0                         # 次に積む下りidx
        self._gain = 1.0
        self.base = suppress_ratio / SUPPRESS_MARGIN   # エコーのみの残差/推定エコー比の初期値（未収束）

    # ------------------------------------------------------------- 参照
    def push_ref(self, pcm: bytes, idx: int) -> None:
        """下り音声（24kHz s16le）を、端末へ送るサンプルidx付きで積む。"""
        x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if idx != self.ref_end:      # 下りの連続性が崩れた（再接続等）。idx位置を優先して穴は無音
            if idx > self.ref_end:
                self._append(np.zeros(idx - self.ref_end, dtype=np.float32))
            else:                    # 逆行: 履歴を捨てて取り直す
                self.ref = np.zeros(0, dtype=np.float32)
                self.ref_base = idx
            self.ref_end = idx
        self._append(x)
        self.ref_end = idx + len(x)

    def _append(self, x: np.ndarray) -> None:
        self.ref = np.concatenate((self.ref, x))
        extra = len(self.ref) - REF_KEEP
        if extra > 0:
            self.ref = self.ref[extra:]
            self.ref_base += extra

    def _ref_slice(self, lo: int, n: int) -> np.ndarray:
        """下りidx [lo, lo+n) の参照。範囲外は0。"""
        out = np.zeros(n, dtype=np.float32)
        a, b = max(lo, self.ref_base), min(lo + n, self.ref_end)
        if b > a:
            out[a - lo : b - lo] = self.ref[a - self.ref_base : b - self.ref_base]
        return out

    # ------------------------------------------------------------- 処理
    def process(self, pcm: bytes, idx: int) -> tuple[bytes, dict]:
        """上り1チャンク（CHUNKサンプル）からエコーを引く。返り値: (s16le PCM, 計測値)。"""
        B, P = self.B, self.P
        d = np.frombuffer(pcm, dtype="<i2").astype(np.float64) / 32768.0
        # この上りチャンクに対応する参照ブロックの先頭（下りidx）。過去パーティションは B ずつ遡る
        start = idx - self.jitter_off + PRE_MARGIN
        # 各パーティションの窓 [start - p*B - B, start - p*B + B)（overlap-save: 直前B + 現在B）
        win = np.stack([self._ref_slice(start - p * B - B, 2 * B) for p in range(P)]).astype(np.float64)
        X = np.fft.rfft(win, axis=1)                         # (P, B+1)
        ref_peak = float(np.abs(win[0, B:]).max())
        y = np.fft.irfft((self.W * X).sum(axis=0), n=2 * B)[B:]
        e = d - y
        e_mic, e_res, e_echo = float((d * d).sum()), float((e * e).sum()), float((y * y).sum())

        # 適応（参照が無いときは更新しない）
        if np.abs(win).max() > 1e-4:
            self.power = 0.9 * self.power + 0.1 * (np.abs(X) ** 2).sum(axis=0)
            E = np.fft.rfft(np.concatenate((np.zeros(B), e)))
            grad = np.conj(X) * E[None, :] / (self.power[None, :] + EPS * P + 1e-6)
            self.W += self.mu * grad
            # 勾配制約: 各パーティションのフィルタを時間領域で B サンプルに切り詰める
            w = np.fft.irfft(self.W, n=2 * B, axis=1)
            w[:, B:] = 0.0
            self.W = np.fft.rfft(w, axis=1)

        # 残留エコー抑圧: 参照が鳴っていて、残差がマイク音に比べて十分小さい=エコーだけ、のとき絞る
        # 判定の基準は固定値でなく、このセッションで実測した「エコーのみのときの残差/推定エコー比」(self.base)。
        # 基準の SUPPRESS_MARGIN 倍（約+3dB）を超えて残差が増えたら、近端音声が混ざったとみなして通す
        # （弱い近端音声は絶対値では残留エコーより小さくても、基準比では必ず増える）
        ref_on = ref_peak >= self.ref_active and e_echo > 1e-6
        r = e_res / e_echo if ref_on else None
        echo_only = ref_on and r < SUPPRESS_MARGIN * self.base
        if echo_only:
            self.base = 0.95 * self.base + 0.05 * r        # 収束に合わせて基準が下がる（追従）
        elif ref_on:
            self.base = min(self.suppress_ratio, self.base * BASE_RELAX)   # 経路変化に備え、ゆっくり緩む
        # 保持（ホールド）は置かない: 近端音声の立ち上がりチャンクを落とさないため、判定はチャンクごと
        suppress = echo_only
        target = self.suppress_floor if suppress else 1.0
        # 絞るのは速く、戻すのは次チャンクで（チャンク内は線形補間でクリックを避ける）
        g = np.linspace(self._gain, target, B, endpoint=False)
        self._gain = target
        out = e * g
        s16 = (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        return s16, {"e_mic": e_mic, "e_res": e_res, "e_echo": e_echo, "suppressed": suppress, "ref_peak": ref_peak}
