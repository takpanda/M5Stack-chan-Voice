#!/usr/bin/env python3
"""relay.py --record-dir が出す *-trace.csv から、Haruの発話区間にnativeへ渡った上り音声を集計する。

端末は上りサンプル idx と下りサンプル s を同じ時間軸で扱う（上りの最初のサンプル = 時刻0、
再生開始 P0 = jitter_ms 後）ので、端末がHaruの出力サンプル s を再生している間に取り込まれる
上りサンプルは idx ≒ s + jitter_ms*24 になる。これでHaruの再生区間と上りを対応付ける。

    python3 analyze.py 20261203-113147-trace.csv [--jitter-ms 150]

出力: 再生区間（Haruが発話中）と無音区間それぞれの、上りチャンク数・ピークの中央値/p95・飽和チャンク率。
- 飽和率が高い → ハウリング/エコー/ゲイン過大（「応答中の発話」として扱えない）
- 「応答中に話さない」run と「応答中に短い言葉を話す」run を比べ、再生区間のピーク/声ありチャンクが増えれば、発話がnativeへ届いている。
"""
import argparse
import csv
import statistics

RATE = 24000
SPK_ACTIVE_PEAK = 200
SAT_PCT = 5.0
VOICE_PEAK = 1000


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("trace")
    p.add_argument("--jitter-ms", type=int, default=150)
    a = p.parse_args()
    off = a.jitter_ms * RATE // 1000
    spk = []  # (start_sample, peak)
    mic = []  # (idx, peak, clip_pct)
    with open(a.trace) as f:
        for r in csv.DictReader(f):
            if r["event"] == "spk_frame":
                spk.append((int(r["idx"]), int(r["peak"])))
            elif r["event"] == "mic_sent":
                mic.append((int(r["idx"]), int(r["peak"]), float(r["clip_pct"])))
    active = [(s + off, s + off + 3200) for s, pk in spk if pk >= SPK_ACTIVE_PEAK]

    def in_active(i: int) -> bool:
        return any(lo <= i < hi for lo, hi in active)

    groups = {"Haru発話中": [], "Haru無音中": []}
    for i, pk, c in mic:
        groups["Haru発話中" if in_active(i) else "Haru無音中"].append((pk, c))
    for name, rows in groups.items():
        if not rows:
            print(f"{name}: チャンクなし")
            continue
        peaks = sorted(pk for pk, _ in rows)
        sat = sum(1 for _, c in rows if c >= SAT_PCT)
        voice = sum(1 for pk, c in rows if c < SAT_PCT and pk >= VOICE_PEAK)
        print(f"{name}: {len(rows)}チャンク ({len(rows) / 30:.1f}s) ピーク中央値={statistics.median(peaks)} "
              f"p95={peaks[int(len(peaks) * 0.95) - 1]} 飽和={100 * sat / len(rows):.0f}% 声あり(非飽和,peak>={VOICE_PEAK})={100 * voice / len(rows):.0f}%")


if __name__ == "__main__":
    main()
