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


# ---------- catchy, beat-driven tracks (21 Dec 2026: "light music, not catchy") ----------
# Each has a clear repeating hook (a short tune that comes back every 2 bars), strong drums from the first beat and
# a pumping feel. Still our own synthesised notes: no samples, no licence needed.

def lead(f: float, dur: float, bright: float = 1.0) -> np.ndarray:
    """A bright synth lead (saw-like, slightly detuned) for hooks."""
    n = int(dur * SR)
    t = np.arange(n) / SR
    w = np.zeros(n, dtype=np.float32)
    for det in (0.997, 1.0, 1.003):
        ph = 2 * np.pi * f * det * t
        w += sum((0.6 * bright) ** (k) / (k + 1) * np.sin((k + 1) * ph) for k in range(6)).astype(np.float32)
    return (w / 3 * env(n, 0.005, 0.08, 0.7, min(0.08, dur / 3))).astype(np.float32)


def melody(tr: Track, notes: str, start: float, end: float, step: float, gain: float, inst=None, pan: float = 0.0,
           loop: bool = True) -> None:
    """notes: space separated, e.g. 'E5 . G5 A5 - C6' ('.' = rest, '-' = hold the note before one more step)."""
    seq = notes.split()
    inst = inst or (lambda f, d: lead(f, d))
    t = start
    while t < end:
        i = 0
        while i < len(seq) and t < end:
            tok = seq[i]
            hold = 1
            while i + hold < len(seq) and seq[i + hold] == "-":
                hold += 1
            if tok not in (".", "-"):
                tr.add(inst(hz(tok), step * hold * 0.95), t, gain, pan)
            t += step * hold
            i += hold
        if not loop:
            break


def dhol(high: bool) -> np.ndarray:
    """Bhangra dhol: deep 'dagga' or sharp 'tilli' (a pitched drop plus a slap of noise)."""
    n = int((0.25 if high else 0.45) * SR)
    t = np.arange(n) / SR
    f0, f1, dec = (300, 190, 22) if high else (130, 70, 9)
    f = f1 + (f0 - f1) * np.exp(-t * 40)
    body = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * dec)
    slap = noise_hit(n / SR, 60 if high else 35)[:n] * (0.5 if high else 0.25)
    return (body + slap).astype(np.float32)


def tabla(kind: str) -> np.ndarray:
    """'na' (ringing high), 'ge' (bending low), 'ti' (short dry)."""
    n = int(0.3 * SR)
    t = np.arange(n) / SR
    if kind == "ge":
        f = 90 + 60 * np.exp(-t * 12)
        return (np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 8)).astype(np.float32)
    if kind == "na":
        w = sum(a * np.sin(2 * np.pi * 520 * k * t) for k, a in ((1, 1), (2.01, 0.4), (2.98, 0.25)))
        return (w * np.exp(-t * 14) + noise_hit(0.3, 90)[:n] * 0.3).astype(np.float32)
    return (noise_hit(0.3, 70)[:n] * 0.6 + np.sin(2 * np.pi * 700 * t) * np.exp(-t * 40)).astype(np.float32)


def pump(tr: Track, prog, bar: float, start: float, end: float, gain: float = 0.3) -> None:
    """Chords that duck on every beat (the 'pumping' dance feel)."""
    beat = bar / 4
    t, i = start, 0
    while t < end:
        for b in range(4):
            for f in prog[i % len(prog)]:
                n = int(beat * SR)
                sig = tone(f * 2, beat, (1, 0.5, 0.3, 0.2), (0.06, 0.05, 0.9, 0.04))
                sig *= np.minimum(1.0, np.arange(n) / (0.09 * SR)).astype(np.float32) ** 1.5
                tr.add(sig, t + b * beat, gain / len(prog[0]), pan=rng.uniform(-.3, .3))
        t += bar
        i += 1


def four_floor(tr: Track, bpm: float, start: float, end: float, gain: float = 1.0, offbeat_hat: bool = True) -> None:
    beat = 60 / bpm
    k, c, h = kick(), clap(), noise_hit(0.05, 70)
    t, b = start, 0
    while t < end:
        tr.add(k, t, 1.0 * gain)
        if b % 2 == 1:
            tr.add(c, t, 0.55 * gain)
        if offbeat_hat:
            tr.add(h, t + beat / 2, 0.3 * gain, pan=0.25)
        tr.add(h, t + beat / 4, 0.08 * gain, pan=-0.25)
        tr.add(h, t + 3 * beat / 4, 0.08 * gain, pan=-0.25)
        t += beat
        b += 1


def desi_dhol() -> None:
    """Bhangra-style dhol beat with a tumbi-like hook (plucked, high)."""
    bpm = 102; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("D", "maj", 3), chord("C", "maj", 3), chord("G", "maj", 2), chord("D", "maj", 3)]
    tr = Track()
    lo, hi = dhol(False), dhol(True)
    # chaal: DHA . na DHA . na DHA na (8th notes)
    pattern = [(0, 0), (0.75, 1), (1, 0), (1.75, 1), (2, 0), (2.5, 1), (3, 0), (3.5, 1), (3.75, 1)]
    t = 0.0
    while t < LENGTH:
        for p, h in pattern:
            tr.add(hi if h else lo, t + p * beat, 0.55 if h else 0.95, pan=0.15 if h else 0)
        t += bar
    tr_hook = "D5 . F#5 A5 . A5 B5 A5 F#5 . E5 D5 . E5 F#5 ."
    melody(tr, tr_hook, bar * 1, LENGTH, beat / 2, 0.42, inst=lambda f, d: pluck(f, max(0.2, d * 1.4), 0.9), pan=0.2)
    melody(tr, tr_hook, bar * 1, LENGTH, beat / 2, 0.16, inst=lambda f, d: lead(f * 2, d * 0.6), pan=-0.2)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 4, 0.4)
    pad(tr, prog, bar, 0, LENGTH, 0.12)
    clap_hits = clap()
    t = 0.0
    while t < LENGTH:   # hey! claps on 2 and 4
        tr.add(clap_hits, t + beat, 0.5)
        tr.add(clap_hits, t + 3 * beat, 0.5)
        t += bar
    tr.save("6-desi-dhol")


def pop_hook() -> None:
    """Happy upbeat pop: four-on-the-floor, pumping chords and a singable synth hook."""
    bpm = 120; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("C"), chord("G", octave=2), chord("A", "min", 2), chord("F", octave=2)]
    tr = Track()
    four_floor(tr, bpm, 0, LENGTH)
    pump(tr, prog, bar, 0, LENGTH, 0.3)
    hook = "E5 G5 A5 . G5 E5 D5 - C5 D5 E5 . G5 - E5 . E5 G5 A5 . C6 B5 A5 - G5 E5 D5 . C5 - - ."
    melody(tr, hook, bar * 2, LENGTH, beat / 2, 0.3)
    t, i = 0.0, 0
    while t < LENGTH:   # off-beat bass
        f = prog[i % 4][0] / 2
        for b in range(4):
            tr.add(tone(f, beat / 2 * 0.9, (1, 0.6, 0.3), (0.005, 0.05, 0.7, 0.03)), t + b * beat + beat / 2, 0.5)
        t += bar
        i += 1
    tr.save("7-pop-hook")


def tabla_groove() -> None:
    """Indian fusion: tabla-like groove, sitar-like plucked hook, warm bass."""
    bpm = 108; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("A", "min", 2), chord("G", octave=2), chord("F", octave=2), chord("G", octave=2)]
    tr = Track()
    ge, na, ti = tabla("ge"), tabla("na"), tabla("ti")
    pattern = [(0, ge), (0.5, na), (1, ti), (1.5, na), (2, ge), (2.25, ge), (2.5, na), (3, ti), (3.5, na), (3.75, ti)]
    t = 0.0
    while t < LENGTH:
        for p, s in pattern:
            tr.add(s, t + p * beat, 0.7 if s is ge else 0.45, pan=-0.15 if s is na else 0.1)
        t += bar
    k = kick()
    t = bar * 2
    while t < LENGTH:
        tr.add(k, t, 0.8)
        tr.add(k, t + 2.5 * beat, 0.6)
        tr.add(clap(), t + beat * 1, 0.3)
        tr.add(clap(), t + beat * 3, 0.3)
        t += bar
    hook = "A4 C5 D5 E5 . E5 G5 E5 D5 . C5 D5 E5 - - . A4 C5 D5 E5 . G5 A5 G5 E5 D5 C5 . A4 - - ."
    melody(tr, hook, bar, LENGTH, beat / 2, 0.45, inst=lambda f, d: pluck(f, max(0.25, d * 1.6), 0.95), pan=0.15)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 2, 0.42)
    pad(tr, prog, bar, 0, LENGTH, 0.1)
    tr.save("8-tabla-groove")


def power_drive() -> None:
    """Energetic dance track: short build, then a big pumping drop with a hook."""
    bpm = 126; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("F", octave=2), chord("G", octave=2), chord("A", "min", 2), chord("C")]
    tr = Track()
    four_floor(tr, bpm, 0, bar * 2, 0.6, offbeat_hat=False)
    t = bar * 1.5
    s = noise_hit(bar / 2, 0.5)
    tr.add(s * np.linspace(0, 1, len(s)).astype(np.float32), bar * 1.5, 0.25)     # riser into the drop
    four_floor(tr, bpm, bar * 2, LENGTH, 1.0)
    pump(tr, prog, bar, 0, LENGTH, 0.36)
    hook = "A5 . A5 C6 . A5 G5 . F5 . F5 G5 A5 . . . A5 . A5 C6 . D6 C6 . A5 . G5 . F5 - - ."
    melody(tr, hook, bar * 2, LENGTH, beat / 2, 0.28)
    melody(tr, hook, bar * 2, LENGTH, beat / 2, 0.12, inst=lambda f, d: lead(f / 2, d), pan=0.3)
    bass(tr, [p[0] / 2 for p in prog], bar, bar * 2, LENGTH, 8, 0.45)
    tr.save("9-power-drive")


def funky_bounce() -> None:
    """Funky and fun: bouncing bass, claps, guitar-like chops and a short horn-like hook."""
    bpm = 112; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("E", "min7", 2), chord("A", "maj", 2)]
    tr = Track()
    drums(tr, bpm, 0, LENGTH, kick_every=1, clap_on=(1, 3), hats=4, gain=0.9)
    t, i = 0.0, 0
    groove = [(0, 1), (0.75, 1), (1.5, 2), (2, 1), (2.75, 1.5), (3.25, 2), (3.5, 1)]
    while t < LENGTH:
        root = prog[i % 2][0] / 2
        for p, mult in groove:
            tr.add(tone(root * mult, beat * 0.35, (1, 0.7, 0.4, 0.2), (0.003, 0.06, 0.5, 0.03)), t + p * beat, 0.55)
        for p in (0.5, 1.5, 2.5, 3.5):   # guitar chops on the off-beats
            for k, f in enumerate(prog[i % 2]):
                tr.add(pluck(f * 2, 0.12, 0.8), t + p * beat + k * 0.006, 0.16, pan=0.35)
        t += bar
        i += 1
    hook = "B4 D5 E5 . . E5 G5 E5 D5 . B4 . . . . . B4 D5 E5 . . G5 A5 G5 E5 . D5 . . . . ."
    melody(tr, hook, bar * 2, LENGTH, beat / 2, 0.3, inst=lambda f, d: lead(f, d, 0.8))
    tr.save("10-funky-bounce")


def flute(f: float, dur: float) -> np.ndarray:
    """A soft flute-like tone with a little wobble."""
    return tone(f, dur, (1.0, 0.18, 0.06), (0.03, 0.08, 0.8, 0.08), vib=0.012)


def bell(f: float, dur: float) -> np.ndarray:
    n = int(max(0.5, dur) * SR)
    t = np.arange(n) / SR
    w = sum(a * np.sin(2 * np.pi * f * k * t) * np.exp(-t * d) for k, a, d in ((1, 1, 5), (2.76, 0.35, 9), (5.4, 0.15, 14)))
    return w.astype(np.float32)


def square(f: float, dur: float) -> np.ndarray:
    """Old video game sound."""
    n = int(dur * SR)
    t = np.arange(n) / SR
    w = sum(np.sin(2 * np.pi * f * k * t) / k for k in (1, 3, 5, 7))
    return (w * 0.7 * env(n, 0.004, 0.05, 0.6, min(0.05, dur / 3))).astype(np.float32)


def garba_night() -> None:
    """Garba-style: rolling dhol, claps between the beats and a flute-like tune."""
    bpm = 116; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("G", "maj", 2), chord("G", "maj", 2), chord("C"), chord("D", "maj", 3)]
    tr = Track()
    lo, hi, cl = dhol(False), dhol(True), clap()
    t = 0.0
    while t < LENGTH:
        for p, h in [(0, 0), (0.5, 1), (0.75, 1), (1, 0), (1.5, 1), (2, 0), (2.5, 1), (2.75, 1), (3, 0), (3.25, 1), (3.5, 1)]:
            tr.add(hi if h else lo, t + p * beat, 0.42 if h else 0.95, pan=0.2 if h else 0)
        for p in (0.5, 1.5, 2.5, 3.5):
            tr.add(cl, t + p * beat, 0.4, pan=-0.2)
        t += bar
    tune = "D5 G5 G5 A5 B5 - A5 G5 A5 B5 C6 B5 A5 - G5 . B5 B5 A5 G5 A5 - G5 E5 D5 E5 G5 A5 G5 - - ."
    melody(tr, tune, bar, LENGTH, beat / 2, 0.4, inst=flute)
    melody(tr, tune, bar, LENGTH, beat / 2, 0.16, inst=lambda f, d: pluck(f, max(0.2, d), 0.8), pan=0.3)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 4, 0.36)
    pad(tr, prog, bar, 0, LENGTH, 0.12)
    tr.save("11-garba-night")


def trap_bounce() -> None:
    """Deep long bass drum, a clap on beat 3, fast hats with rolls and a dark bell tune."""
    bpm = 140; beat = 60 / bpm; bar = 4 * beat
    roots = [hz("A1"), hz("A1"), hz("F1"), hz("G1")]
    tr = Track()
    k, c, h = kick(), clap(), noise_hit(0.04, 90)
    t, i = 0.0, 0
    while t < LENGTH:
        f = roots[i % 4]
        for p, d in ((0, 1.4), (1.5, 0.45), (2.5, 1.4)):
            tr.add(k, t + p * beat, 0.9)
            tr.add(tone(f, beat * d, (1, 0.6, 0.35, 0.2), (0.004, 0.2, 0.7, 0.08)), t + p * beat, 0.6)
        tr.add(c, t + 2 * beat, 0.75)
        for q in range(16):
            tr.add(h, t + q * beat / 4, 0.24 if q % 2 == 0 else 0.12, pan=0.25)
        if i % 2:
            for q in range(6):
                tr.add(h, t + 3 * beat + q * beat / 6, 0.2, pan=-0.3)
        t += bar
        i += 1
    tune = "A5 . C6 . E6 . D6 C6 . . B5 . C6 . A5 . A5 . C6 . F6 . E6 D6 . . C6 . B5 . G5 ."
    melody(tr, tune, 0, LENGTH, beat / 2, 0.38, inst=bell, pan=0.1)
    pad(tr, [chord("A", "min", 3), chord("A", "min", 3), chord("F", octave=3), chord("G", octave=3)], bar, 0, LENGTH, 0.14)
    tr.save("12-trap-bounce")


def retro_arcade() -> None:
    """Playful old video game tune over a dance beat."""
    bpm = 128; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("C"), chord("A", "min", 2), chord("F", octave=2), chord("G", octave=2)]
    tr = Track()
    four_floor(tr, bpm, 0, LENGTH, 0.9)
    t, i = 0.0, 0
    while t < LENGTH:   # quick broken chords
        notes = prog[i % 4]
        for q in range(16):
            tr.add(square(notes[q % len(notes)] * 2, beat / 4 * 0.8), t + q * beat / 4, 0.1, pan=0.4 if q % 2 else -0.4)
        t += bar
        i += 1
    tune = "C6 E6 G6 E6 C6 . D6 E6 A5 C6 E6 C6 A5 . B5 C6 F5 A5 C6 A5 F6 . E6 D6 G5 B5 D6 G6 F6 E6 D6 ."
    melody(tr, tune, 0, LENGTH, beat / 2, 0.26, inst=square)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 8, 0.4)
    tr.save("13-retro-arcade")


def street_beat() -> None:
    """Slow heavy hip-hop beat with a plucked sitar-style tune."""
    bpm = 96; beat = 60 / bpm; bar = 4 * beat
    prog = [chord("D", "min", 2), chord("D", "min", 2), chord("A#", "maj", 2), chord("C", "maj", 2)]
    tr = Track()
    k, c, h = kick(0.45), clap(), noise_hit(0.05, 60)
    t = 0.0
    while t < LENGTH:
        for p in (0, 0.75, 2.25, 2.5):
            tr.add(k, t + p * beat, 1.0 if p in (0, 2.5) else 0.7)
        for p in (1, 3):
            tr.add(c, t + p * beat, 0.7)
        for q in range(8):
            tr.add(h, t + q * beat / 2 + (0.03 if q % 2 else 0), 0.2, pan=0.2)
        t += bar
    tune = "D5 . F5 G5 A5 . G5 F5 D5 . C5 D5 . . A4 . D5 . F5 G5 A5 C6 A5 G5 F5 . G5 F5 D5 - - ."
    melody(tr, tune, 0, LENGTH, beat / 2, 0.5, inst=lambda f, d: pluck(f, max(0.3, d * 1.7), 0.95), pan=0.12)
    bass(tr, [p[0] / 2 for p in prog], bar, 0, LENGTH, 4, 0.5)
    pad(tr, prog, bar, 0, LENGTH, 0.12)
    tr.save("14-street-beat")


if __name__ == "__main__":
    which = sys.argv[1:]
    for fn in (bright_business, calm_factory, tech_pulse, warm_acoustic, rising_story, desi_dhol, pop_hook,
               tabla_groove, power_drive, funky_bounce, garba_night, trap_bounce, retro_arcade, street_beat):
        if not which or fn.__name__ in which:
            fn()
