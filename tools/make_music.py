"""Make the built-in background music for Non-AI videos (agent/static/music/*.m4a).

Every note is synthesised here from sine waves, plucked strings and noise, so the tracks are our own work:
no samples, no outside music, no licence to worry about. Needs numpy and ffmpeg (only on the machine that
runs it, not on the server):  python tools/make_music.py
To use a different track instead, upload it on Videos > Non-AI Video > Music (it replaces that track).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np

SR = 44100
LENGTH = 32.0   # seconds; videos are at most 30
OUT = Path(__file__).resolve().parent.parent / "agent" / "static" / "music"
rng = np.random.default_rng(7)

NOTE = {n: i for i, n in enumerate(["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"])}


def hz(name: str) -> float:
    """'A4' -> 440.0"""
    n, octave = name[:-1], int(name[-1])
    return 440.0 * 2 ** ((NOTE[n] + 12 * (octave + 1) - 69) / 12)


def chord(root: str, kind: str = "maj", octave: int = 3) -> list[float]:
    base = hz(f"{root}{octave}")
    steps = {"maj": (0, 4, 7), "min": (0, 3, 7), "sus": (0, 5, 7), "maj7": (0, 4, 7, 11), "min7": (0, 3, 7, 10)}[kind]
    return [base * 2 ** (s / 12) for s in steps]


def env(n: int, a: float, d: float, s: float, r: float) -> np.ndarray:
    a, d, r = int(a * SR), int(d * SR), int(r * SR)
    e = np.full(n, s, dtype=np.float32)
    a = min(a, n)
    e[:a] = np.linspace(0, 1, a, endpoint=False)
    d = min(d, n - a)
    e[a:a + d] = np.linspace(1, s, d, endpoint=False)
    if r:
        r = min(r, n)
        e[-r:] *= np.linspace(1, 0, r)
    return e


def tone(f: float, dur: float, harm=(1.0, 0.3, 0.1), adsr=(0.01, 0.2, 0.5, 0.2), vib: float = 0.0) -> np.ndarray:
    n = int(dur * SR)
    t = np.arange(n) / SR
    phase = 2 * np.pi * f * t
    if vib:
        phase += vib * np.sin(2 * np.pi * 5 * t)
    w = sum(a * np.sin((k + 1) * phase) for k, a in enumerate(harm))
    return (w * env(n, *adsr)).astype(np.float32)


def pluck(f: float, dur: float, bright: float = 0.5) -> np.ndarray:
    """Karplus-Strong plucked string."""
    n = int(dur * SR)
    period = max(2, int(SR / f))
    buf = rng.uniform(-1, 1, period).astype(np.float32)
    out = np.empty(n, dtype=np.float32)
    decay = 0.996 - (1 - bright) * 0.004
    for i in range(n):
        out[i] = buf[i % period]
        buf[i % period] = decay * 0.5 * (buf[i % period] + buf[(i + 1) % period])
    return out * env(n, 0.002, 0.05, 1.0, 0.05)


def kick(dur: float = 0.35) -> np.ndarray:
    n = int(dur * SR)
    t = np.arange(n) / SR
    f = 50 + 90 * np.exp(-t * 30)
    return (np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 9)).astype(np.float32)


def noise_hit(dur: float, decay: float, hp: bool = True) -> np.ndarray:
    n = int(dur * SR)
    x = rng.uniform(-1, 1, n).astype(np.float32)
    if hp:
        x = np.diff(x, prepend=0)
    return x * np.exp(-np.arange(n) / SR * decay).astype(np.float32)


def clap() -> np.ndarray:
    x = noise_hit(0.25, 18, hp=False)
    for k in (0.01, 0.02):
        s = int(k * SR)
        x[s:] += noise_hit(0.25, 25, hp=False)[: len(x) - s] * 0.6
    return x * 0.5


class Track:
    def __init__(self) -> None:
        self.mix = np.zeros((int(LENGTH * SR) + SR, 2), dtype=np.float32)

    def add(self, sig: np.ndarray, at: float, gain: float = 1.0, pan: float = 0.0) -> None:
        s = int(at * SR)
        if s >= len(self.mix):
            return
        sig = sig[: len(self.mix) - s] * gain
        self.mix[s:s + len(sig), 0] += sig * (1 - max(0, pan))
        self.mix[s:s + len(sig), 1] += sig * (1 + min(0, pan))

    def save(self, name: str) -> None:
        x = self.mix[: int(LENGTH * SR)]
        # light room echo so it does not sound dry
        for delay, g in ((0.11, 0.18), (0.23, 0.1)):
            d = int(delay * SR)
            x[d:] += x[:-d][:, ::-1] * g
        x /= max(1e-6, np.abs(x).max()) / 0.85
        fade = int(1.5 * SR)
        x[-fade:] *= np.linspace(1, 0, fade)[:, None]
        pcm = (x * 32767).astype("<i2").tobytes()
        OUT.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(SR), "-ac", "2", "-i", "-",
                        "-c:a", "aac", "-b:a", "128k", str(OUT / f"{name}.m4a")], input=pcm, check=True)
        print("made", name)


def drums(tr: Track, bpm: float, start: float, end: float, kick_every=1, clap_on=(1, 3), hats=2, gain=1.0) -> None:
    beat = 60 / bpm
    b, k, h, c = 0, kick(), noise_hit(0.06, 60), clap()
    t = start
    while t < end:
        if b % kick_every == 0:
            tr.add(k, t, 0.9 * gain)
        if b % 4 in clap_on:
            tr.add(c, t, 0.45 * gain)
        for j in range(hats):
            tr.add(h, t + j * beat / hats, (0.18 if j else 0.12) * gain, pan=0.3)
        t += beat
        b += 1


def pad(tr: Track, prog, bar: float, start: float, end: float, gain=0.25, harm=(1, 0.25, 0.12, 0.05)) -> None:
    t, i = start, 0
    while t < end:
        for f in prog[i % len(prog)]:
            tr.add(tone(f, bar + 0.4, harm, (0.4, 0.3, 0.8, 0.6), vib=0.02), t, gain / len(prog[0]), pan=rng.uniform(-.4, .4))
        t += bar
        i += 1


def bass(tr: Track, roots, bar: float, start: float, end: float, per_bar=4, gain=0.5) -> None:
    t, i = start, 0
    while t < end:
        f = roots[i % len(roots)]
        for j in range(per_bar):
            tr.add(tone(f, bar / per_bar * 0.9, (1, 0.5, 0.25), (0.005, 0.1, 0.6, 0.05)), t + j * bar / per_bar, gain)
        t += bar
        i += 1


def arp(tr: Track, prog, bar: float, start: float, end: float, steps=8, gain=0.35, octave_up=2, use_pluck=True) -> None:
    t, i = start, 0
    while t < end:
        notes = [f * octave_up for f in prog[i % len(prog)]]
        seq = notes + notes[::-1][1:-1]
        for j in range(steps):
            f = seq[j % len(seq)]
            sig = pluck(f, bar / steps * 1.8, 0.6) if use_pluck else tone(f, bar / steps * 1.5, (1, 0.2), (0.005, 0.15, 0.3, 0.1))
            tr.add(sig, t + j * bar / steps, gain, pan=0.35 if j % 2 else -0.35)
        t += bar
        i += 1


def bright_business() -> None:
    bpm = 112; bar = 4 * 60 / bpm
    prog = [chord("C"), chord("G", octave=2), chord("A", "min", 2), chord("F", octave=2)]
    tr = Track()
    pad(tr, prog, bar, 0, LENGTH, 0.22)
    arp(tr, prog, bar, 0, LENGTH, 8, 0.3)
    bass(tr, [p[0] / 2 for p in prog], bar, bar, LENGTH, 4, 0.45)
    drums(tr, bpm, bar, LENGTH)
    tr.save("1-bright-business")


def calm_factory() -> None:
    bpm = 72; bar = 4 * 60 / bpm
    prog = [chord("D", "maj7"), chord("B", "min7", 2), chord("G", "maj7", 2), chord("A", "sus", 2)]
    tr = Track()
    pad(tr, prog, bar, 0, LENGTH, 0.35, harm=(1, 0.15, 0.05))
    arp(tr, prog, bar, bar / 2, LENGTH, 4, 0.22, octave_up=4, use_pluck=False)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 1, 0.35)
    tr.save("2-calm-factory")


def tech_pulse() -> None:
    bpm = 124; bar = 4 * 60 / bpm
    prog = [chord("A", "min", 2), chord("F", octave=2), chord("C"), chord("G", octave=2)]
    tr = Track()
    pad(tr, prog, bar, 0, LENGTH, 0.18, harm=(1, 0.5, 0.33, 0.25, 0.2))
    arp(tr, prog, bar, 0, LENGTH, 16, 0.22, octave_up=2, use_pluck=False)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 8, 0.5)
    drums(tr, bpm, bar / 2, LENGTH, hats=4)
    tr.save("3-tech-pulse")


def warm_acoustic() -> None:
    bpm = 96; bar = 4 * 60 / bpm
    prog = [chord("G", octave=2), chord("D", octave=2), chord("E", "min", 2), chord("C", octave=2)]
    tr = Track()
    beat = bar / 4
    t, i = 0.0, 0
    pattern = (0, 1, 1.5, 2, 3, 3.5)
    while t < LENGTH:
        notes = [f * 2 for f in prog[(i // 4) % len(prog)]] + [prog[(i // 4) % len(prog)][0] * 4]
        for p in pattern:
            st = t + p * beat
            for k, f in enumerate(notes):   # a strum: strings a few ms apart
                tr.add(pluck(f, 1.2, 0.5), st + k * 0.012, 0.22 if p == int(p) else 0.14, pan=-0.2 + k * 0.12)
        t += bar
        i += 4
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 2, 0.3)
    drums(tr, bpm, bar * 2, LENGTH, kick_every=2, clap_on=(2,), hats=1, gain=0.6)
    tr.save("4-warm-acoustic")


def rising_story() -> None:
    bpm = 100; bar = 4 * 60 / bpm
    prog = [chord("E", "min", 2), chord("C", octave=2), chord("G", octave=2), chord("D", octave=2)]
    tr = Track()
    pad(tr, prog, bar, 0, LENGTH, 0.3)
    arp(tr, prog, bar, bar * 2, LENGTH, 8, 0.25, octave_up=4, use_pluck=False)
    bass(tr, [p[0] / 2 for p in prog], bar, bar * 4, LENGTH, 2, 0.45)
    drums(tr, bpm, bar * 4, bar * 8, kick_every=2, clap_on=(), hats=1, gain=0.6)
    drums(tr, bpm, bar * 8, LENGTH)
    tr.save("5-rising-story")


if __name__ == "__main__":
    which = sys.argv[1:]
    for fn in (bright_business, calm_factory, tech_pulse, warm_acoustic, rising_story):
        if not which or fn.__name__ in which:
            fn()
