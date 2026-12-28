# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["audio-separator[cpu]==0.49.2", "beat-this==1.1.0", "numpy", "scipy", "soundfile", "pedalboard"]
# ///
"""測った拍と音の頭をクリックで重ねて、耳で確かめるページを作る。録音が入るので、出力は repo の外にだけ書ける。

  uv run tools/nori-extract/listen.py songs.json 出力.html
  songs.json: [{"title": "...", "note": "...", "audio": "曲.flac", "start": 87.1, "end": 129.8, "credit": "..."}]
"""
import base64, json, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import numpy as np
import soundfile as sf
from nori_extract import SR, analyze, cache_dir, report, seconds, stems_of

HERE = Path(__file__).resolve().parent
LEAD, MARK = 0.25, 0.10  # 先頭の無音と、その中の目印の位置 [s]。mp3 の頭に付く遅れを、ページが目印で測って取り除く


def mp3(x, kbps, tmp):
    lead = np.zeros(int(LEAD * SR), "float32")
    m = int(MARK * SR)
    lead[m - 8:m + 9] = 0.9 * np.hanning(17)
    sf.write(tmp / "a.wav", np.concatenate([lead, x]), SR)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp / "a.wav", "-c:a", "libmp3lame", "-b:a", f"{kbps}k", tmp / "a.mp3"], check=True)
    return base64.b64encode((tmp / "a.mp3").read_bytes()).decode()


def level(x, rms=0.13):
    x = x * rms / np.sqrt((x**2).mean())
    return np.tanh(x * 0.9) / 0.9  # 飛び出た山だけ丸める


def peaks(x, per_sec=200):
    n = SR // per_sec
    p = np.abs(x[:len(x) // n * n]).reshape(-1, n).max(1)
    return base64.b64encode(np.uint8(np.clip(p / np.percentile(p, 99.5), 0, 1) * 255)).decode()


def song(c):
    with tempfile.TemporaryDirectory() as t:
        return build(c, Path(t))


def build(c, tmp):
    from pedalboard import time_stretch
    s, beats = stems_of(Path(c["audio"]), c["start"], c["end"])
    a = analyze(s["wind"], s["bass"], s["drums"], beats, c.get("bpm"))
    text, d = report(a, c["title"])
    ok = np.isfinite(a["ride"])
    n = np.arange(len(ok))
    fin = np.isfinite(a["pos"])
    grid = np.interp(n, n[fin], a["pos"][fin], left=np.nan, right=np.nan)
    beat = np.where(ok, a["ride"], grid)
    keep = beat > 0  # 両端の、ドラムもならした拍もないところ（NaN）はここで落ちる
    used = np.zeros(len(a["sax"]), bool)
    used[a["used"].ravel()] = True
    lag, hane, bl = d["lag"]["median"], d["hane"]["median"], d["bass"]["median"] or 0

    mix = sf.read(cache_dir(Path(c["audio"]), c["start"], c["end"]) / "mix.wav", dtype="float32", always_2d=True)[0].mean(1)
    dur = len(mix) / SR
    half = time_stretch(mix[None], SR, stretch_factor=0.5, high_quality=True, transient_mode="crisp")[0]
    half = np.pad(half, (0, max(0, 2 * len(mix) - len(half))))[:2 * len(mix)]
    lab = []
    g = grid[grid > 0]
    g = np.append(g, 2 * g[-1] - g[-2])
    for k in (1, 2):
        (tmp / "beats.json").write_text(json.dumps(list(g * k)))
        subprocess.run(["node", HERE / "render-synth.mjs", tmp / "s.wav", f"beats={tmp / 'beats.json'}", f"lag={lag}", f"hane={hane * 100}", f"bl={bl}", f"sec={dur * k + 2}"], check=True, cwd=HERE.parents[1])
        lab.append(np.pad(sf.read(tmp / "s.wav", dtype="float32")[0].mean(1), (0, SR))[:int(dur * k * SR)])
    T = np.diff(g)
    f = lambda v: [round(float(x), 4) for x in v]
    return dict(title=c["title"], note=c["note"], credit=c["credit"], dur=dur, stats=d, start=c["start"],
                beats=f(beat[keep]), ok=[bool(x) for x in ok[keep]], sax=f(a["sax"]), used=[bool(x) for x in used],
                pairs=[f(a["sax"][p]) + [round(float(l), 3), round(float(h), 3)] for p, l, h in zip(a["used"], a["lag"], a["hane"])],
                lab=dict(beats=f(g[:-1]), sax=f(np.sort(np.concatenate([g[:-1] + lag * T, g[:-1] + (lag + hane) * T])))),
                peaks=dict(mix=peaks(mix), sax=peaks(s["wind"]), lab=peaks(lab[0])),
                audio=dict(mix=[mp3(level(mix), 112, tmp), mp3(level(half), 112, tmp)], lab=[mp3(level(x), 80, tmp) for x in lab]))


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    out = Path(sys.argv[2]).resolve()
    if subprocess.run(["git", "-C", out.parent, "rev-parse"], capture_output=True).returncode == 0:
        sys.exit("出力先が git の repo の中。録音が入るので、repo の外に書く")
    songs = json.loads(Path(sys.argv[1]).read_text())
    with ThreadPoolExecutor(3) as ex:
        data = list(ex.map(song, [c | {k: seconds(str(c[k])) for k in ("start", "end")} for c in songs]))
    blob = json.dumps(dict(lead=LEAD, mark=MARK, songs=data), ensure_ascii=False).replace("<", "\\u003c")
    out.write_text((HERE / "listen.html").read_text().replace("/*DATA*/null", blob))
    print(out, f"{out.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
