"""音源分離を通さない自己チェック。動かし方は README.md の「確かめ方」"""
import base64
import json
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import listen
import nori_extract
from nori_extract import SR, analyze, report, sax_onsets, steady_beats, stems_of

T, N = 60 / 200, 64
LAG, HANE, BASS = 0.10, 0.60, 0.04


def band(slur=False, inner=(0, HANE), bass_beats=N):
    n = int((N + 2) * T * SR)
    rng = np.random.default_rng(0)
    drums, bass = np.zeros(n, "float32"), np.zeros(n, "float32")
    tt = np.arange(int(0.25 * SR)) / SR
    for i in range(N):
        a = int((0.2 + i * T) * SR)
        drums[a:a + 2000] += rng.standard_normal(2000) * np.exp(-np.arange(2000) / 400)
        if i >= bass_beats:
            continue
        b = int((0.2 + (i + BASS) * T) * SR)
        bass[b:b + len(tt)] += np.sin(2 * np.pi * (80 + 10 * (i % 4)) * tt) * np.exp(-tt * 12)
    at = sorted(0.2 + (i + LAG + x) * T for i in range(N) for x in inner)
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
json.dumps(report(analyze(sax, bass, drums * 0, beats))[1], allow_nan=False)  # ドラムがいなくても JSON が壊れない

T = 60 / 120  # 1 拍に 3 つ以上ある形は、8分音符の組に数えない
for inner in ((0, 0.5, 0.75), (0, 0.4, 0.7), (0, 1 / 3, 2 / 3)):
    s3, b3, d3, _ = band(inner=inner)
    n = report(analyze(s3, b3, d3, 0.2 + np.arange(N) * T))[1]["lag"]["n"]
    assert n <= 2, (inner, n)
s4, b4, d4, _ = band(bass_beats=5)  # ベースが少ない: 警告を出し、URL に入れない
_, d = report(analyze(s4, b4, d4, 0.2 + np.arange(N) * T, bpm=150))
assert "bl=" not in d["url"] and any("ベースが" in w for w in d["warnings"]) and any("--bpm" in w for w in d["warnings"]), d
mixed = np.cumsum([0.3] * 16 + [0.6] * 16)  # 半分だけ倍の間隔でも落ちない
assert len(steady_beats(mixed, mixed, mixed)) > 16

with tempfile.TemporaryDirectory() as tmp:  # 切り出しが途中で失敗したら、書きかけを完成品として残さない
    nori_extract.CACHE = Path(tmp)
    src = Path(tmp) / "x.wav"
    src.write_bytes(b"x")
    real = subprocess.run
    def broken(cmd, **_):
        Path(cmd[-1]).write_bytes(b"half")
        raise subprocess.CalledProcessError(1, "ffmpeg")
    subprocess.run = broken
    try:
        stems_of(src, 0, None)
        raise AssertionError("失敗が伝わっていない")
    except subprocess.CalledProcessError:
        assert not list(Path(tmp).rglob("mix.wav"))
    finally:
        subprocess.run = real
x = np.zeros(130 * SR, "float32")  # 聴き比べページの波形: 1 秒 200 マスちょうどで、後ろでもずれない
x[120 * SR:] = 1
p = np.frombuffer(base64.b64decode(listen.peaks(x)), np.uint8)
assert len(p) == 26000 and np.argmax(p > 0) == 24000, (len(p), np.argmax(p > 0))
print("ok")
