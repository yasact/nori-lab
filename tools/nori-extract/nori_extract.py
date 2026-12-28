# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["audio-separator[cpu]==0.49.2", "beat-this==1.1.0", "numpy", "scipy", "soundfile"]
# ///
"""バンドの録音（4ビート）から、サックスとベースが拍のどこにいるかを測る。使い方と精度は README.md。"""
import argparse, hashlib, json, logging, os, subprocess, sys, tempfile, urllib.parse, warnings
from pathlib import Path
import numpy as np
import soundfile as sf
from scipy.ndimage import maximum_filter1d, median_filter

warnings.filterwarnings("ignore", "All-NaN")  # 測れない拍は nan のまま進めて、report で「測れなかった」と出す
SR = 44100
HOP, WIN = 220, 1024  # 5ms / 23ms
os.environ.setdefault("TQDM_DISABLE", "1")
CACHE = Path(os.environ.get("NORI_CACHE", Path.home() / ".cache/nori-extract"))
WIND, DEMUCS = "17_HP-Wind_Inst-UVR.pth", "htdemucs_ft.yaml"


# ---- 音の立ち上がり ----
def flux(x, fmin, fmax, per_oct=24, comp=10):
    """帯域ごとの log 音量の増え方（SuperFlux 方式）。窓は中心合わせなので、立ち上がりの時刻は前後に片寄らない"""
    x = np.pad(x, WIN // 2)
    n = 1 + (len(x) - WIN) // HOP
    f = np.fft.rfftfreq(WIN, 1 / SR)
    edges = fmin * 2 ** (np.arange(0, np.log2(fmax / fmin) * per_oct + 1) / per_oct)
    band = np.digitize(f, edges)
    ids = [b for b in range(1, len(edges)) if (band == b).any()]
    starts = np.array([np.argmax(band == b) for b in ids] + [np.argmax(band == len(edges)) if (band == len(edges)).any() else len(f)])
    w = np.hanning(WIN).astype(np.float32)
    out = np.empty((n, len(ids)), np.float32)
    for i in range(0, n, 4096):  # 長い曲でメモリを使いすぎないように分ける
        idx = np.arange(i, min(n, i + 4096))[:, None] * HOP + np.arange(WIN)
        m = np.abs(np.fft.rfft(x[idx] * w, axis=1))
        out[i:i + 4096] = np.add.reduceat(m[:, :starts[-1]], starts[:-1], axis=1)
    ref = np.percentile(out, 99) + 1e-9
    lg = np.log1p(comp * out / ref)
    lag = 2
    d = np.zeros(n)
    d[lag:] = np.maximum(0, lg[lag:] - maximum_filter1d(lg, 3, axis=1)[:-lag]).mean(1)
    return d, -lag / 2  # 差分を取った 2 コマの真ん中が時刻


def onsets(x, fmin, fmax, thr=0.25, gap=0.05):
    """(時刻 [s], 強さ)。強さは、はっきりした音（上位 10%）を 1 とした比"""
    d, off = flux(x, fmin, fmax)
    base = median_filter(d, int(0.3 * SR / HOP) | 1)
    e = d - base
    r = int(gap * SR / HOP)
    pk = np.flatnonzero((e == maximum_filter1d(e, 2 * r + 1)) & (e > 0))
    pk = pk[(pk > 0) & (pk < len(e) - 1)]
    if not len(pk):
        return np.array([]), np.array([])
    top = np.percentile(e[pk], 90)
    pk = pk[e[pk] > thr * top]
    a, b, c = d[pk - 1], d[pk], d[pk + 1]
    frac = np.clip(0.5 * (a - c) / (a - 2 * b + c - 1e-12), -0.5, 0.5)
    return (pk + frac + off) * HOP / SR, e[pk] / top


def pitch_changes(x):
    """音程の変わり目のだいたいの時刻。舌を突かずに指だけで変えた音（スラー）は音量がほとんど動かず、onsets では落ちる"""
    import librosa
    y = librosa.resample(x, orig_sr=SR, target_sr=SR // 2)
    f0 = librosa.yin(y, fmin=100, fmax=1600, sr=SR // 2, frame_length=1024, hop_length=HOP // 2)
    rms = librosa.feature.rms(y=y, frame_length=1024, hop_length=HOP // 2)[0]
    p = median_filter(12 * np.log2(f0 / 440), 5)
    quiet = 0.05 * np.percentile(rms, 95)
    k = int(0.05 * SR / HOP)
    out, i = [], k
    while i < len(p) - k:
        a, b = p[i - k:i - 2], p[i + 3:i + 1 + k]  # 前後とも安定した音程であること（しゃくり・雑音を除く）
        ra, rb = np.median(rms[i - k:i - 2]), np.median(rms[i + 3:i + 1 + k])
        if np.ptp(a) < 0.7 and np.ptp(b) < 0.7 and abs(np.median(b) - np.median(a)) > 0.7 and min(ra, rb) > quiet and rb > 0.3 * ra:
            out.append(i)
            i += k
        i += 1
    return np.array(out, float) * HOP / SR


def sax_onsets(x):
    """音量の立ち上がり ＋ 音程の変わり目。時刻はどちらも flux の山で決めて、ものさしをそろえる"""
    t, _ = onsets(x, 200, 4000)
    d, off = flux(x, 200, 4000)
    r, extra = int(0.03 * SR / HOP), []
    for c in pitch_changes(x):
        i = int(c * SR / HOP)
        lo = max(0, i - r)
        v = (lo + np.argmax(d[lo:i + r + 1]) + off) * HOP / SR
        if all(abs(u - v) > 0.05 for u in (*t, *extra)):
            extra.append(v)
    return np.sort(np.concatenate([t, extra]))


# ---- 音源分離と拍 ----
def separate(wav, model, key, wanted):
    """分離した音を cache に置いて返す。wanted は {stem 名: ファイル名}"""
    d = CACHE / key
    if not all((d / f"{v}.wav").exists() for v in wanted.values()):
        from audio_separator.separator import Separator
        d.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=d) as tmp:  # 途中で止めても、書きかけを次回使わない
            s = Separator(output_dir=tmp, model_file_dir=str(CACHE / "models"), log_level=logging.WARNING, normalization_threshold=1.0, sample_rate=SR)
            s.load_model(model)
            s.separate(str(wav), dict(wanted))
            for v in wanted.values():
                os.replace(f"{tmp}/{v}.wav", d / f"{v}.wav")
    return {v: d / f"{v}.wav" for v in wanted.values()}


def load(p):
    x, sr = sf.read(p, dtype="float32", always_2d=True)
    assert sr == SR, (p, sr)
    return x.mean(1)


def cache_dir(src, start, end):
    st = src.stat()
    return CACHE / hashlib.sha1(f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|{start}|{end}".encode()).hexdigest()[:16]


def stems_of(src, start, end):
    d = cache_dir(src, start, end)
    key = d.name
    d.mkdir(parents=True, exist_ok=True)
    mix = d / "mix.wav"
    if not mix.exists():
        cut = ["-ss", str(start)] + (["-to", str(end)] if end else [])
        subprocess.run(["ffmpeg", "-v", "error", "-y", *cut, "-i", str(src), "-ac", "2", "-ar", str(SR), str(d / "part.wav")], check=True)
        os.replace(d / "part.wav", mix)
    r = separate(mix, DEMUCS, key, {"Drums": "drums", "Bass": "bass", "Other": "other", "Vocals": "vocals"})
    r |= separate(mix, WIND, key, {"Woodwinds": "wind", "No Woodwinds": "nowind"})
    b = d / "beats.json"
    if not b.exists():
        from beat_this.inference import File2Beats
        (d / "part.json").write_text(json.dumps([list(map(float, v)) for v in File2Beats(device="cpu", dbn=False)(str(mix))]))
        os.replace(d / "part.json", b)
    return {k: load(p) for k, p in r.items()}, np.array(json.loads(b.read_text())[0])


# ---- 拍の格子と 8 分音符の組 ----
def nearest(t, at):
    """at の各時刻にいちばん近い t。t が空なら全部 nan"""
    if not len(t):
        return np.full(len(at), np.nan)
    i = np.clip(np.searchsorted(t, at), 1, max(1, len(t) - 1))
    a, b = t[i - 1], t[np.minimum(i, len(t) - 1)]
    return np.where(abs(a - at) <= abs(b - at), a, b)


def smooth(y, half=4):
    """前後 half 拍の直線あてはめ。(その拍の時刻, 1拍の長さ)。使える拍が 4 つ未満のところは nan"""
    n = len(y)
    pos, T = np.full(n, np.nan), np.full(n, np.nan)
    for i in range(n):
        k = np.arange(max(0, i - half), min(n, i + half + 1))
        k = k[np.isfinite(y[k])]
        if len(k) >= 4:
            T[i], pos[i] = np.polyfit(k - i, y[k], 1)
    return pos, T


def fix_tempo(beats, bass_t, bpm=None):
    """拍検出は速い曲を半分のテンポで数えやすい。ウォーキングベースは毎拍鳴るので、拍の真ん中にもベースがいれば倍にする。
    bpm を渡せばそれに合わせる。(拍, 倍率)"""
    T = np.median(np.diff(beats))
    halves = lambda b: np.sort(np.concatenate([b, (b[:-1] + b[1:]) / 2]))
    if bpm:
        r = T * bpm / 60
        if r > 1.4:
            return halves(beats), 2
        if r < 0.7:  # 倍で数えていたら、ベースがよく鳴っているほうの半分を残す
            hit = [np.mean(abs(nearest(bass_t, b) - b) < 0.15 * T) for b in (beats[::2], beats[1::2])]
            return beats[int(hit[1] > hit[0])::2], 0.5
        return beats, 1
    mid = (beats[:-1] + beats[1:]) / 2
    on, off = (np.mean(abs(nearest(bass_t, b) - b) < 0.1 * T) for b in (beats, mid))
    return (halves(beats), 2) if off > 0.6 * on and 60 / T < 160 else (beats, 1)


def steady_beats(beats, bass_t, drum_t):
    """速い曲では拍検出が途中で裏に滑る。ベース・ドラム・拍検出の 3 つを証拠にして、テンポがほぼ一定で
    いちばんつじつまの合う拍の列を選び直す（Ellis 2007 の動的計画法）"""
    iv = np.diff(beats)
    mid = np.percentile(iv, 50, method="nearest")  # median だと 2 種類の間隔が同数のとき、どちらでもない値になる
    T = iv[abs(iv / mid - 1) < 0.15].mean()
    dt = 0.005
    n = int((max(beats[-1], bass_t.max(initial=0), drum_t.max(initial=0)) + T) / dt) + 1
    x = np.arange(n) * dt
    score = np.zeros(n)
    for t, w in ((bass_t, 1.0), (drum_t, 1.0), (beats, 1.0)):
        if len(t):
            score += w * np.exp(-0.5 * ((nearest(t, x) - x) / (0.06 * T)) ** 2)
    lo, hi = int(0.8 * T / dt), int(1.25 * T / dt) + 1
    step = np.arange(lo, hi)
    cost = 100 * np.log(step * dt / T) ** 2
    best, prev = score.copy(), np.full(n, -1)
    for i in range(lo, n):
        k = step[step <= i]
        v = best[i - k] - cost[:len(k)]
        a = np.argmax(v)
        if v[a] > 0:
            best[i] += v[a]
            prev[i] = i - k[a]
    i = n - hi + np.argmax(best[-hi:])
    out = []
    while i >= 0:
        out.append(i * dt)
        i = prev[i]
    return np.array(out[::-1])


def beat_grid(beats, drum_t):
    """拍の列を、近くのドラムの音に合わせ直す。(拍ごとのドラムの時刻 or nan, なめらかな拍, 1拍の長さ)"""
    pos, T = smooth(beats)
    off = nearest(drum_t, pos) - pos
    off = np.nanmedian(np.where(abs(off) < 0.2 * T, off, np.nan))  # 拍の列全体の片寄りを先に取る
    for _ in range(2):
        d = nearest(drum_t, pos + off)
        d[~(abs(d - pos - off) < 0.12 * T)] = np.nan
        pos, T = smooth(d)
        off = 0
    d[~((abs(d - pos) < 0.1 * T) & (abs(T / np.nanmedian(T) - 1) < 0.15))] = np.nan
    return d, pos, T


def analyze(sax, bass, drums, beats, bpm=None):
    """音（モノラル波形）と拍検出の結果から、拍ごとの値を出す。sax などは分離した音でも元のトラックでもよい"""
    bt, _ = onsets(bass, 40, 1000)
    beats, times = fix_tempo(beats, bt, bpm)
    dt, _ = onsets(drums, 3000, 16000, thr=0.15)
    ride, pos, T = beat_grid(steady_beats(beats, bt, dt), dt)
    n, ok = len(ride), np.isfinite(ride)
    st = sax_onsets(sax)
    b = nearest(bt, ride)
    b[~(abs(b - ride) < 0.2 * T)] = np.nan

    why = dict.fromkeys(["ドラムの拍が取れない", "サックスの音が拍の近くにない", "8分音符2つの形でない（長い音・3連・16分など）"], 0)
    why["ドラムの拍が取れない"] = int((~ok).sum())
    rows, m = [], 0.05
    for last in (False, True):  # 1 回目でだいたいの遅れを見て、2 回目でその周りから表拍を選ぶ
        rows = []
        for i in np.flatnonzero(ok):
            ph = (st - ride[i]) / T[i]
            j = np.flatnonzero(abs(ph - m) < (0.2 if last else 0.25))
            if not len(j):
                why["サックスの音が拍の近くにない"] += last
                continue
            j = j[np.argmin(abs(ph[j] - m))]
            k = j + 1
            pair = k < len(ph) and 0.35 <= ph[k] - ph[j] <= 0.85
            pair = pair and (k + 1 >= len(ph) or ph[k + 1] - ph[j] >= 0.8) and (j == 0 or ph[j] - ph[j - 1] > 0.12)
            if not pair:
                why["8分音符2つの形でない（長い音・3連・16分など）"] += last
                continue
            rows.append((i, ph[j], ph[k] - ph[j], (st[j] - b[i]) / T[i], j, k))
        if rows:
            m = float(np.median([r[1] for r in rows]))
    r = np.array(rows).reshape(-1, 6)
    return dict(beats=n, bpm=60 / np.nanmedian(T) if ok.any() else np.nan, idx=r[:, 0].astype(int),
                lag=r[:, 1], hane=r[:, 2], ura=r[:, 1] + r[:, 2], lag_bass=r[:, 3], bass=((b - ride) / T)[ok], why=why, times=times, hint=bpm,
                ride=ride, pos=pos, sax=st, used=r[:, 4:].astype(int))


def stat(v):
    v = v[np.isfinite(v)]
    if len(v) < 2:
        return dict(n=len(v), median=None, sd=None, q1=None, q3=None, ci=None)
    bs = np.median(np.random.default_rng(0).choice(v, (1000, len(v))), axis=1)
    f = lambda x: round(float(x), 4)
    return dict(n=len(v), median=f(np.median(v)), sd=f(v.std()), q1=f(np.percentile(v, 25)), q3=f(np.percentile(v, 75)), ci=[f(np.percentile(bs, 2.5)), f(np.percentile(bs, 97.5))])


# ---- 表示 ----
def report(r, name=""):
    q = {k: stat(r[k]) for k in ("lag", "hane", "ura", "bass", "lag_bass")}
    bpm, n = r["bpm"], q["lag"]["n"]
    out = ["テンポ " + (f"{bpm:.0f} bpm" if np.isfinite(bpm) else "測れなかった") + ({2: "（拍検出が半分で数えていたので倍にした）", 0.5: "（拍検出が倍で数えていたので半分にした）"}.get(r["times"], ""))]
    label = dict(lag="遅れ値（ドラム基準・アプリと同じ）", lag_bass="遅れ値（ベース基準・論文と同じ）", hane="ハネ値", ura="裏拍値（ドラム基準）", bass="ベースの位置（ドラム基準）")
    for k, l in label.items():
        v = q[k]
        out.append(f"{l}: " + ("測れなかった" if v["median"] is None else
                   f"{v['median']:+.3f} 拍（{v['median'] * 6e4 / bpm:+.0f} ms）  95%の幅 {v['ci'][0]:+.3f}〜{v['ci'][1]:+.3f}  ばらつき SD {v['sd']:.3f}  音 {v['n']}"))
    out.append(f"使えた8分音符の組 {n} / 全部で {r['beats']} 拍。外した拍: " + "、".join(f"{k} {v}" for k, v in r["why"].items()))
    no_bass = len(r["bass"]) - q["bass"]["n"]
    out.append(f"ベースが取れなかった拍: ドラムが取れた {len(r['bass'])} 拍のうち {no_bass}")
    bad = []
    if n < 30:
        bad.append(f"8分音符の組が {n} 個しかない（30 以上ほしい。区間を長く取る）")
    if n >= 2 and q["lag"]["sd"] > 0.09:
        bad.append("サックスの位置が散らばりすぎて、決まったノリとは言えない（8分音符が続く区間を選ぶ）")
    if r["why"]["ドラムの拍が取れない"] > 0.25 * r["beats"]:
        bad.append("ドラムの拍が 4 分の 1 以上取れていない（テンポ違いなら --bpm を付ける）")
    if q["bass"]["n"] < 30:
        bad.append(f"ベースが {q['bass']['n']} 拍しか取れていない（30 以上ほしい）。ベースの位置とベース基準の遅れ値は使わない")
    elif q["lag_bass"]["n"] < 30 <= n:
        bad.append(f"ベース基準の遅れ値は、音が {q['lag_bass']['n']} 個しかない（30 以上ほしい）")
    if r["hint"] and not abs(bpm / r["hint"] - 1) < 0.1:
        bad.append(f"--bpm {r['hint']:g} とテンポが合わない（直せるのは半分・倍の数え間違いだけ）")
    out += [f"⚠️ {b}" for b in bad]
    url = None
    if n >= 10:
        clip = lambda x, lo, hi: min(hi, max(lo, x))  # 範囲は index.html の数値欄と同じ
        p = dict(n=name[:40], bpm=round(clip(bpm, 40, 400)), lag=round(clip(q["lag"]["median"], -0.5, 0.5), 3), hane=round(clip(q["hane"]["median"] * 100, 30, 90), 1))
        if q["bass"]["n"] >= 30 and q["bass"]["median"]:
            p["bl"] = round(clip(q["bass"]["median"], -0.2, 0.2), 3)
        url = "https://yasact.github.io/nori-lab/?" + urllib.parse.urlencode({k: v for k, v in p.items() if v != ""})
        out.append(f"ノリ・ラボで聴く: {url}")
    return "\n".join(out), dict(bpm=round(float(bpm), 1) if np.isfinite(bpm) else None, beats=r["beats"], excluded=r["why"], no_bass=no_bass, warnings=bad, url=url, **q)


def seconds(s):
    """「83.5」「1:23.5」のどちらでも"""
    t = 0.0
    for p in s.split(":"):
        t = t * 60 + float(p)
    return t


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("audio", type=Path)
    ap.add_argument("--start", type=seconds, default=0.0, help="サックスのソロの始まり（1:23 か 83）")
    ap.add_argument("--end", type=seconds, help="ソロの終わり")
    ap.add_argument("--bpm", type=float, help="だいたいのテンポ。半分や倍に数え間違えたとき用")
    ap.add_argument("--name", default="", help="共有 URL に入れる名前")
    ap.add_argument("--json", action="store_true", help="結果を JSON で出す")
    a = ap.parse_args()
    if not a.audio.is_file():
        ap.error(f"ファイルがない: {a.audio}")
    if a.end is not None and a.end <= a.start:
        ap.error("--end は --start より後にする")
    if a.bpm is not None and not 0 < a.bpm < float("inf"):
        ap.error("--bpm は 0 より大きい数にする")
    s, beats = stems_of(a.audio, a.start, a.end)
    if len(beats) < 8:
        sys.exit("拍が見つからなかった（8 拍未満）")
    text, data = report(analyze(s["wind"], s["bass"], s["drums"], beats, a.bpm), a.name)
    print(json.dumps(data, ensure_ascii=False, indent=2) if a.json else text)


if __name__ == "__main__":
    main()
