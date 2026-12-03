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
import math
import re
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
    mic = []  # (idx, peak, clip_pct, raw_peak or None)。peak は native に渡した（AEC後の）値、raw_peak は AEC前
    with open(a.trace) as f:
        for r in csv.DictReader(f):
            if r["event"] == "spk_frame":
                spk.append((int(r["idx"]), int(r["peak"])))
            elif r["event"] == "mic_sent":
                m = re.search(r"raw_peak=(\d+)", r["extra"])
                mic.append((int(r["idx"]), int(r["peak"]), float(r["clip_pct"]), int(m.group(1)) if m else None))
    active = [(s + off, s + off + 3200) for s, pk in spk if pk >= SPK_ACTIVE_PEAK]

    def in_active(i: int) -> bool:
        return any(lo <= i < hi for lo, hi in active)

    groups = {"Haru発話中": [], "Haru無音中": []}
    raws = {"Haru発話中": [], "Haru無音中": []}
    for i, pk, c, raw in mic:
        g = "Haru発話中" if in_active(i) else "Haru無音中"
        groups[g].append((pk, c))
        if raw is not None:
            raws[g].append(raw)
    for name, rows in groups.items():
        if not rows:
            print(f"{name}: チャンクなし")
            continue
        peaks = sorted(pk for pk, _ in rows)
        sat = sum(1 for _, c in rows if c >= SAT_PCT)
        voice = sum(1 for pk, c in rows if c < SAT_PCT and pk >= VOICE_PEAK)
        print(f"{name}: {len(rows)}チャンク ({len(rows) / 30:.1f}s) ピーク中央値={statistics.median(peaks)} "
              f"p95={peaks[int(len(peaks) * 0.95) - 1]} 飽和={100 * sat / len(rows):.0f}% 声あり(非飽和,peak>={VOICE_PEAK})={100 * voice / len(rows):.0f}%")
        if raws[name]:   # 中継側エコー抑圧あり: 抑圧前（端末が送ったそのまま）との比較
            rp = sorted(raws[name])
            med_raw, med = statistics.median(rp), statistics.median(peaks)
            if med_raw <= 0:
                red = "n/a（抑圧前も0）"
            elif med <= 0:
                red = "完全抑圧（抑圧後の中央値0）"
            else:
                red = f"{20 * math.log10(med_raw / med):.1f}dB"
            print(f"  └ 抑圧前ピーク中央値={med_raw} p95={rp[int(len(rp) * 0.95) - 1]} → 抑圧後 中央値={med}（ピーク中央値の低減 {red}）")


if __name__ == "__main__":
    main()
