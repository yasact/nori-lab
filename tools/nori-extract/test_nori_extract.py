"""音源分離を通さない自己チェック。動かし方は README.md の「確かめ方」"""
import numpy as np
from nori_extract import SR, analyze, report, sax_onsets

T, N = 60 / 200, 64
LAG, HANE, BASS = 0.10, 0.60, 0.04


def band(slur=False):
    n = int((N + 2) * T * SR)
    rng = np.random.default_rng(0)
    drums, bass = np.zeros(n, "float32"), np.zeros(n, "float32")
    tt = np.arange(int(0.25 * SR)) / SR
    for i in range(N):
        a = int((0.2 + i * T) * SR)
        drums[a:a + 2000] += rng.standard_normal(2000) * np.exp(-np.arange(2000) / 400)
        b = int((0.2 + (i + BASS) * T) * SR)
        bass[b:b + len(tt)] += np.sin(2 * np.pi * (80 + 10 * (i % 4)) * tt) * np.exp(-tt * 12)
    at = sorted([0.2 + (i + LAG) * T for i in range(N)] + [0.2 + (i + LAG + HANE) * T for i in range(N)])
    f = np.zeros(n)
    for k, t in enumerate(at):
        f[int(t * SR):] = [330, 392, 440, 523, 494, 392][k % 6]
    env = (f > 0).astype(float)
    if not slur:  # 舌を突く: 音の終わりに隙間
        for t in at[1:]:
            env[int((t - 0.02) * SR):int(t * SR)] = 0
    ph = 2 * np.pi * np.cumsum(f) / SR
    return (sum(np.sin(h * ph) / h for h in range(1, 6)) * env).astype("float32"), bass, drums, np.array(at)


for slur in (False, True):
    sax, bass, drums, at = band(slur)
    found = sax_onsets(sax)
    assert np.mean([abs(found - t).min() < 0.015 for t in at]) > 0.95, slur
    beats = 0.2 + np.arange(N) * T
    for b, times in ((beats, 1), (beats[::2], 2)):  # 半分のテンポで数えられても戻る
        r = analyze(sax, bass, drums, np.round(b / 0.02) * 0.02)
        text, d = report(r, "test")
        assert r["times"] == times and abs(d["bpm"] - 200) < 1, d
        for k, want in dict(lag=LAG, hane=HANE, bass=BASS, lag_bass=LAG - BASS).items():
            assert abs(d[k]["median"] - want) < 0.03, (slur, k, d[k], want)
        assert d["lag"]["n"] > 0.85 * N and "lag=0.1" in d["url"], d
r = analyze(sax, bass, drums, beats, bpm=100)  # 倍で数えたと教えたら半分にする
assert r["times"] == 0.5 and abs(r["bpm"] - 100) < 1
_, d = report(analyze(sax * 0, bass, drums, beats))  # サックスがいない: 落ちずに「測れない」
assert d["lag"]["n"] == 0 and d["url"] is None and d["warnings"]
print("ok")
