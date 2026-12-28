// ノリ・ラボのシンセ（src/audio.ts をそのまま使う）で、正解の分かっている音を wav に書き出す。
//   npm i --no-save node-web-audio-api
//   node tools/nori-extract/render-synth.mjs out.wav bpm=180 lag=0.075 hane=60 bl=0.02 yure=0 sec=60 prog=blues
import { readFileSync, writeFileSync } from 'node:fs';
import { createServer } from 'vite';
import { OfflineAudioContext } from 'node-web-audio-api';

const [outPath, ...rest] = process.argv.slice(2);
if (!outPath || outPath.includes('=')) throw new Error('usage: render-synth.mjs out.wav [bpm=180 lag=0.075 hane=60 bl=0 yure=0 sec=60 prog=blues solo=horn|bass|drums beats=拍の時刻.json]');
const o = { bpm: 180, lag: 0.075, hane: 60, bl: 0, yure: 0, sec: 60, prog: 'blues', solo: '', ...Object.fromEntries(rest.map(a => a.split('='))) };
const SR = 44100, sec = +o.sec;
// beats: 拍の時刻 [s] の配列。渡すと bpm の代わりに 1 拍ごとの長さを合わせ、録音と同じ位置で鳴らす（listen.py が使う）
const beats = o.beats && JSON.parse(readFileSync(o.beats, 'utf8'));
if (beats && !beats.every((b, i) => !i || b > beats[i - 1])) throw new Error('beats は増えていく時刻の配列'); // 間隔 0 だとスケジューラが止まらない
// shortcut: 先読みが 0.15 秒なので、前ノリが約 0.12 秒を超えると表拍が遅れて鳴る。遅い曲の強い前ノリを測るなら、先読みを延ばす
if (beats && -o.lag * Math.max(...beats.slice(1).map((b, i) => b - beats[i])) > 0.12) console.warn('⚠️ 前ノリが大きく、ノリラボの表拍が少し遅れて鳴る');
if (beats) o.bpm = 60 / (beats[1] - beats[0]);

// audio.ts は画面のチェックボックスと実時間の AudioContext を前提にしているので、その 2 つだけ差し替える
const on = { 'm-ride': !o.solo || o.solo === 'drums', 'm-hh': !o.solo || o.solo === 'drums', 'm-bass': !o.solo || o.solo === 'bass', 'm-horn': !o.solo || o.solo === 'horn' };
globalThis.document = { getElementById: id => ({ checked: on[id] ?? false }) };
let now = 0, tick;
class FakeLive extends OfflineAudioContext {
  constructor() { super(2, SR * sec, SR); }
  get currentTime() { return now; }
  get state() { return 'running'; }
}
globalThis.window = { AudioContext: FakeLive };

const vite = await createServer({ server: { middlewareMode: true, watch: null, hmr: false, ws: false }, appType: 'custom', logLevel: 'error' });
const { P } = await vite.ssrLoadModule('/src/state.ts');
const music = await vite.ssrLoadModule('/src/music.ts');
const audio = await vite.ssrLoadModule('/src/audio.ts');
Object.assign(P, { bpm: +o.bpm, lag: +o.lag, dist: +o.hane, bassLag: +o.bl, yureD: +o.yure, yureU: +o.yure });
music.buildProg(o.prog);
audio.initAudio();
const realSetInterval = globalThis.setInterval;
globalThis.setInterval = f => { tick = f; return 0; };
audio.startScheduler();
globalThis.setInterval = realSetInterval;
let first; // 最初の拍が鳴る時刻
for (; now < sec - 1; now += 0.025) {
  if (beats) {
    const i = (audio.beatLog.at(-1)?.[1] ?? -1) + 1; // 次に鳴らす拍
    if (i >= beats.length - 1) break;
    P.bpm = 60 / (beats[i + 1] - beats[i]);
  }
  tick();
  first ??= audio.beatLog[0]?.[0];
}

const buf = await audio.ctx.startRendering();
const n = buf.length, shift = beats ? Math.round((beats[0] - first) * SR) : 0;
const [l, r] = [0, 1].map(c => { const d = buf.getChannelData(c); return shift ? Float32Array.from(d, (_, i) => d[i - shift] ?? 0) : d; });
const wav = Buffer.alloc(44 + n * 4);
wav.write('RIFF', 0); wav.writeUInt32LE(36 + n * 4, 4); wav.write('WAVEfmt ', 8); wav.writeUInt32LE(16, 16);
wav.writeUInt16LE(1, 20); wav.writeUInt16LE(2, 22); wav.writeUInt32LE(SR, 24); wav.writeUInt32LE(SR * 4, 28);
wav.writeUInt16LE(4, 32); wav.writeUInt16LE(16, 34); wav.write('data', 36); wav.writeUInt32LE(n * 4, 40);
const s16 = x => Math.round(Math.max(-1, Math.min(1, x)) * 32767);
for (let i = 0; i < n; i++) { wav.writeInt16LE(s16(l[i]), 44 + i * 4); wav.writeInt16LE(s16(r[i]), 46 + i * 4); }
writeFileSync(outPath, wav);
await vite.close();
process.exit(0);
