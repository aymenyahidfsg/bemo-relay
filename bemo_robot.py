"""BEMO character voice DSP (original in-repo procedural voice character).

Turns a clean base TTS line into BEMO's own character voice.  Active v5
character: "chip" (cartoon chipmunk style, modelled on the
acoustic traits of the owner's reference samples: higher pitch + formants,
per-language target F0, clean bright timbre, small room — no robot buzz or
motor bed).  The older robot-car presets (turbo / petit / astro / chrome)
remain available for comparison.  The SAME transform is applied to every
clip — offline library, auditions and runtime/online replies — so all bases
converge to one identity.

Pure numpy + ffmpeg (pitch shift via asetrate/atempo).  Deterministic.
"""
from __future__ import annotations

import math
import pathlib
import subprocess
import tempfile
import wave

import numpy as np

SR = 22050
FFMPEG = "ffmpeg"

# --------------------------------------------------------------------------- vocals / wav io
def read_wav(path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def write_wav(path, x: np.ndarray) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(np.round(x * 32767.0), -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def decode_audio(path, sr: int = SR) -> np.ndarray:
    """Decode any ffmpeg-readable audio file to float32 mono at `sr`."""
    cmd = [FFMPEG, "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(sr),
           "-f", "s16le", "-acodec", "pcm_s16le", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


# --------------------------------------------------------------------------- pitch / f0
def estimate_f0(x: np.ndarray, sr: int = SR, fmin_hz: float = 70.0,
                fmax_hz: float = 900.0) -> float:
    """Median octave-robust autocorrelation F0 over voiced frames."""
    frame = int(0.04 * sr)
    hop = int(0.01 * sr)
    lo, hi = max(1, int(sr / fmax_hz)), min(frame - 1, int(sr / fmin_hz))
    f0s = []
    for start in range(0, max(1, len(x) - frame), hop):
        f = x[start:start + frame]
        if len(f) < frame:
            break
        e = float(np.mean(f * f))
        if e < 1e-4:
            continue
        f = f - f.mean()
        ac = np.correlate(f, f, mode="full")[frame - 1:]
        if ac[0] <= 0:
            continue
        ac = ac / ac[0]
        seg = ac[lo:hi]
        if len(seg) < 3:
            continue
        kmax = int(np.argmax(seg)) + lo
        if ac[kmax] < 0.35:
            continue
        # prefer the shortest-lag strong local peak (avoids sub-harmonic octave errors
        # on very high cartoon voices while staying stable on normal base voices)
        k = kmax
        for j in range(lo, min(hi, len(ac) - 1)):
            if ac[j] >= 0.45 and ac[j] >= ac[j - 1] and ac[j] >= ac[j + 1] and ac[j] >= 0.85 * ac[kmax]:
                k = j
                break
        # parabolic refinement
        if 1 <= k < len(ac) - 1:
            a, b, c = ac[k - 1], ac[k], ac[k + 1]
            den = (a - 2 * b + c)
            off = 0.5 * (a - c) / den if abs(den) > 1e-9 else 0.0
        else:
            off = 0.0
        f0s.append(sr / (k + off))
    if not f0s:
        return 0.0
    return float(np.median(f0s))


def pitch_shift(x: np.ndarray, semitones: float, sr: int = SR) -> np.ndarray:
    """Shift pitch + formants by `semitones`, preserving duration (ffmpeg)."""
    if abs(semitones) < 0.05:
        return x
    r = 2.0 ** (semitones / 12.0)
    tempo = 1.0 / r
    # atempo stays in [0.5, 100]; chain two stages for extreme slows
    stages = []
    while tempo < 0.5:
        stages.append(0.5)
        tempo /= 0.5
    stages.append(tempo)
    af = f"asetrate={sr * r:.3f},aresample={sr}," + ",".join(f"atempo={t:.6f}" for t in stages)
    with tempfile.TemporaryDirectory(prefix="bemo_ps_") as td:
        a = pathlib.Path(td) / "a.wav"
        b = pathlib.Path(td) / "b.wav"
        write_wav(a, x)
        subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(a), "-af", af,
                        "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", str(b)], check=True)
        y = read_wav(b)
    # atempo/asetrate can introduce a few ms of drift; keep the expected length
    n = len(x)
    if len(y) > n:
        y = y[:n]
    elif len(y) < n:
        y = np.concatenate([y, np.zeros(n - len(y), dtype=np.float32)])
    return y


# --------------------------------------------------------------------------- spectral tools
def _freqs(n: int, sr: int = SR) -> np.ndarray:
    return np.fft.rfftfreq(n, 1.0 / sr)


def _hp_curve(f, fc, order=2):
    r = (f / fc) ** (2 * order)
    return r / (1.0 + r)


def _lp_curve(f, fc, order=2):
    r = (f / fc) ** (2 * order)
    return 1.0 / (1.0 + r)


def _peak_curve(f, fc, gain_db, q):
    w = f / max(fc, 1.0)
    g = 10 ** (gain_db / 20.0)
    bell = 1.0 / (1.0 + (q * (w - 1.0 / np.maximum(w, 1e-9))) ** 2)
    return 1.0 + (g - 1.0) * bell


def _apply_curve(x, f, curve):
    n = len(x)
    X = np.fft.rfft(x)
    return np.fft.irfft(X * curve, n).astype(np.float32)


def _fft_conv(x: np.ndarray, ir: np.ndarray) -> np.ndarray:
    n = len(x) + len(ir) - 1
    m = 1 << (n - 1).bit_length()
    y = np.fft.irfft(np.fft.rfft(x, m) * np.fft.rfft(ir, m), m)[:len(x)]
    return y.astype(np.float32)


# --------------------------------------------------------------------------- character presets
# target_f0_hz : all bases are pulled toward this pitch register (adaptive shift)
# ring/comb    : classic robot-car timbre (AM buzz + hollow comb)
# crush/drive  : retro toy electronics grit
# motor/blip   : robot-car signature layers (quiet motor bed + start "bip-bip")
# room         : small plastic-body / tabletop space
PRESETS: dict[str, dict] = {
    "chip": {
        "label": "Chip — صوت كرتوني عالي ومرح (مبني على عيّنات المالك — v5 ضبط النبرة)",
        "desc": "صوت كرتوني عالي ومرح مستوحى من عيّنات المالك: طبقة أعلى وفورمانت مرتفعة (~286Hz للعربي، ~450Hz للإنجليزي)، لمعان 1.2–2.5kHz أقوى وحدّة 3.8kHz أنعم لتقريب الطابع من العيّنات، مساحة صغيرة، بلا طنين روبوت ولا همهمة موتور ولا «بيب».",
        "target_f0_hz": 286.0, "target_f0_en_hz": 450.0, "shift_min": -8.0, "shift_max": 28.0,
        "ring_hz": 50.0, "ring_depth": 0.0, "ring_mix": 0.0,
        "comb_hz": 120.0, "comb_fb": 0.0,
        "double_ms": 1.0, "double_gain": 0.0,
        "buzz_hz": 0.0, "buzz_mix": 0.0,
        "crush_bits": 12.0, "crush_mix": 0.0,
        "hp_hz": 140.0, "lp_hz": 9500.0,
        "presence": [(1500.0, 3.5, 1.0), (2000.0, 2.0, 1.3), (3800.0, -3.0, 1.4)],
        "drive": 1.7, "dry_mix": 0.0,
        "motor_hz": 0.0, "motor_db": -60.0, "motor_wobble_hz": 4.0,
        "blip": False, "blip_db": -60.0, "blip_notes": [880.0], "blip_len_ms": 40.0,
        "room_ms": 200.0, "room_wet": 0.13,
    },
    "turbo": {
        "label": "Turbo — سيارة روبوت مرحة",
        "desc": "صوت صغير مرح بطابع سيارة روبوت: رنين خفيف، همهمة موتور هادئة، وصوت بداية «بيب-بيب».",
        "target_f0_hz": 215.0, "shift_min": -7.0, "shift_max": 10.0,
        "buzz_hz": 82.0, "buzz_mix": 0.2,
        "ring_hz": 42.0, "ring_depth": 0.42, "ring_mix": 0.55,
        "comb_hz": 118.0, "comb_fb": -0.42,
        "double_ms": 11.0, "double_gain": 0.22,
        "crush_bits": 10.0, "crush_mix": 0.5,
        "hp_hz": 150.0, "lp_hz": 6800.0,
        "presence": [(2100.0, 4.5, 1.1), (3900.0, 2.0, 1.6)],
        "drive": 2.2, "dry_mix": 0.72,
        "motor_hz": 86.0, "motor_db": -31.0, "motor_wobble_hz": 4.3,
        "blip": True, "blip_db": -17.0, "blip_notes": [880.0, 1174.7], "blip_len_ms": 55.0,
        "room_ms": 90.0, "room_wet": 0.11,
    },
    "petit": {
        "label": "Petit — روبوت سيارة صغير (نسخة 3 السابقة)",
        "desc": "روبوت صغير مرح أكثر «روبوتية»: طبقة محايدة لا تشبه صوت المرأة، رنين معدني وطابع روبوت واضح، همهمة موتور خفيفة و«بيب» قصير.",
        "target_f0_hz": 186.0, "shift_min": -8.0, "shift_max": 8.0,
        "ring_hz": 61.0, "ring_depth": 0.78, "ring_mix": 0.46,
        "comb_hz": 164.0, "comb_fb": -0.52,
        "double_ms": 6.5, "double_gain": 0.3,
        "crush_bits": 8.8, "crush_mix": 0.58,
        "buzz_hz": 104.0, "buzz_mix": 0.42,
        "hp_hz": 165.0, "lp_hz": 6500.0,
        "presence": [(2350.0, 4.0, 1.0), (4000.0, 2.6, 1.5)],
        "drive": 2.5, "dry_mix": 0.68,
        "motor_hz": 108.0, "motor_db": -32.0, "motor_wobble_hz": 5.4,
        "blip": True, "blip_db": -19.0, "blip_notes": [880.0, 1174.7], "blip_len_ms": 40.0,
        "room_ms": 62.0, "room_wet": 0.085,
    },
    "astro": {
        "label": "Astro — روبوت فضائي لطيف",
        "desc": "أنعم وأهدأ: رنين ناعم، صدى معدني خفيف، بلا موتور — لطيف للمشاعر الحساسة.",
        "target_f0_hz": 232.0, "shift_min": -6.0, "shift_max": 10.0,
        "buzz_hz": 96.0, "buzz_mix": 0.14,
        "ring_hz": 68.0, "ring_depth": 0.24, "ring_mix": 0.42,
        "comb_hz": 205.0, "comb_fb": -0.28,
        "double_ms": 14.0, "double_gain": 0.26,
        "crush_bits": 12.0, "crush_mix": 0.3,
        "hp_hz": 140.0, "lp_hz": 7200.0,
        "presence": [(1900.0, 3.0, 1.0), (3300.0, 1.5, 1.5)],
        "drive": 1.5, "dry_mix": 0.78,
        "motor_hz": 0.0, "motor_db": -60.0, "motor_wobble_hz": 4.0,
        "blip": True, "blip_db": -21.0, "blip_notes": [1174.7, 1568.0], "blip_len_ms": 60.0,
        "room_ms": 150.0, "room_wet": 0.16,
    },
    "chrome": {
        "label": "Chrome — روبوت معدني جاد",
        "desc": "أعمق وأثقل: طابع روبوت معدني بارد مع رنين قوي و«سيرفو» منخفض — شخصية سيارة أقوى.",
        "target_f0_hz": 162.0, "shift_min": -9.0, "shift_max": 7.0,
        "buzz_hz": 68.0, "buzz_mix": 0.26,
        "ring_hz": 33.0, "ring_depth": 0.5, "ring_mix": 0.58,
        "comb_hz": 92.0, "comb_fb": -0.5,
        "double_ms": 8.0, "double_gain": 0.2,
        "crush_bits": 9.5, "crush_mix": 0.55,
        "hp_hz": 110.0, "lp_hz": 6000.0,
        "presence": [(1700.0, 4.0, 1.0), (3000.0, 2.0, 1.5)],
        "drive": 2.7, "dry_mix": 0.7,
        "motor_hz": 72.0, "motor_db": -29.0, "motor_wobble_hz": 3.6,
        "blip": True, "blip_db": -19.0, "blip_notes": [659.3, 523.3], "blip_len_ms": 62.0,
        "room_ms": 110.0, "room_wet": 0.13,
    },
}
DEFAULT_PRESET = "chip"


def target_f0_for(preset_name: str, lang: str = "ar") -> float:
    """Target F0 for a preset in a given base language ('ar' default, 'en' optional)."""
    preset = PRESETS[preset_name]
    if lang == "en" and "target_f0_en_hz" in preset:
        return float(preset["target_f0_en_hz"])
    return float(preset["target_f0_hz"])


# --------------------------------------------------------------------------- signature layers
def _make_blip(preset: dict, rng: np.random.Generator) -> np.ndarray:
    if not preset.get("blip"):
        return np.zeros(0, dtype=np.float32)
    notes = preset["blip_notes"]
    seg = int(preset["blip_len_ms"] / 1000.0 * SR)
    parts = []
    for i, f in enumerate(notes):
        n = int(seg * (0.72 if i == 0 else 1.0))
        t = np.arange(n) / SR
        env = np.minimum(1.0, t / 0.006) * np.exp(-t / (0.55 * n / SR))
        # soft square-ish toy beep, gentle pitch scoop up at onset
        f_curve = f * (0.94 + 0.06 * np.minimum(1.0, t / 0.015))
        ph = 2 * np.pi * np.cumsum(f_curve) / SR
        w = np.sin(ph) + 0.33 * np.sin(3 * ph) + 0.18 * np.sin(5 * ph)
        parts.append(w * env)
        parts.append(np.zeros(int(0.022 * SR)))
    x = np.concatenate(parts).astype(np.float32)
    # tiny speaker band + growth
    n = len(x)
    f = _freqs(n)
    x = _apply_curve(x, f, _hp_curve(f, 520, 1) * _lp_curve(f, 4200, 2))
    return x


def _make_motor(n: int, preset: dict) -> np.ndarray:
    lvl = preset.get("motor_db", -60.0)
    if preset.get("motor_hz", 0.0) <= 0 or lvl <= -55:
        return np.zeros(n, dtype=np.float32)
    t = np.arange(n) / SR
    f0 = preset["motor_hz"]
    wob = 1.0 + 0.035 * np.sin(2 * np.pi * preset.get("motor_wobble_hz", 4.0) * t)
    ph = 2 * np.pi * np.cumsum(f0 * wob) / SR
    w = np.zeros(n)
    for k in range(1, 9):
        w += (1.0 / k ** 0.9) * np.sin(k * ph + 0.3 * k)
    f = _freqs(n)
    # electric toy motor: nasal band around 300-1100 Hz, little low rumble
    w = _apply_curve(w, f, _hp_curve(f, 180, 2) * _lp_curve(f, 1400, 2) *
                     (0.5 + 1.2 / (1.0 + ((f - 420.0) / 220.0) ** 2)))
    w = w / (np.max(np.abs(w)) + 1e-9)
    return (w * (10 ** (lvl / 20.0))).astype(np.float32)


def _make_room_ir(preset: dict, rng: np.random.Generator) -> np.ndarray:
    ms = preset.get("room_ms", 90.0)
    n = max(8, int(ms / 1000.0 * SR))
    t = np.arange(n) / SR
    ir = rng.standard_normal(n) * np.exp(-t / (ms / 1000.0 / 4.5))
    # early reflections for a small plastic body
    for ms_d, g in [(11.0, 0.5), (19.0, 0.35), (31.0, 0.22)]:
        idx = int(ms_d / 1000.0 * SR)
        if idx < n:
            ir[idx] += g
    f = _freqs(n)
    ir = _apply_curve(ir, f, _hp_curve(f, 280, 1) * _lp_curve(f, 4200, 1))
    ir = ir / (np.sqrt(np.sum(ir * ir)) + 1e-9)
    return ir.astype(np.float32)


# --------------------------------------------------------------------------- main transform
def robotize(x: np.ndarray, preset_name: str = DEFAULT_PRESET, seed: int = 20261216,
             target_f0_hz: float | None = None) -> np.ndarray:
    """Apply the BEMO character preset to a mono float clip at 22,050 Hz."""
    preset = PRESETS[preset_name]
    rng = np.random.default_rng(seed)
    x = np.asarray(x, dtype=np.float32)
    x = x - float(x.mean())
    # 1) adaptive pitch targeting (pitch + formants) toward the preset register
    tgt = target_f0_hz or target_f0_for(preset_name)
    f0 = estimate_f0(x)
    if f0 > 0:
        st = 12.0 * math.log2(tgt / f0)
        st = max(preset["shift_min"], min(preset["shift_max"], st))
    else:
        st = 0.0
    if abs(st) >= 0.1:
        x = pitch_shift(x, st)
    # 2) pad for blip / tail room, normalise speech core to a known peak
    x = x / (np.max(np.abs(x)) + 1e-9)
    blip = _make_blip(preset, rng)
    pre = np.zeros(max(0, len(blip) + int(0.05 * SR)), dtype=np.float32)
    if len(blip):
        x_blip = blip * (10 ** (preset.get("blip_db", -18.0) / 20.0))
        pre[:len(blip)] += x_blip
    speech = x * (10 ** (preset.get("dry_mix", 0.72) / 20.0))
    full = np.concatenate([pre, speech]).astype(np.float32)
    n = len(full)
    t = np.arange(n) / SR
    # 3) robot timbre: ring/AM buzz + hollow comb + detuned short double
    ring = 1.0 - preset["ring_depth"] * 0.5 * (1.0 + np.sin(2 * np.pi * preset["ring_hz"] * t))
    full_am = full * ring * (1 - preset["ring_mix"]) + full * preset["ring_mix"]
    f = _freqs(n)
    delay = 1.0 / preset["comb_hz"]
    comb_H = 1.0 + preset["comb_fb"] * np.exp(-2j * np.pi * f * delay)
    hollow = _apply_curve(full_am, f, comb_H)
    d = int(preset["double_ms"] / 1000.0 * SR)
    doubled = full_am.copy()
    doubled[d:] += preset["double_gain"] * full_am[:-d] if d > 0 else 0.0
    wet = 0.62 * hollow + 0.38 * doubled
    # 3b) fixed-pitch robot buzz (ring-mod with a buzzy artificial carrier):
    #     the key "non-human" colour — stronger on Petit so it never reads as a woman.
    buzz_hz = preset.get("buzz_hz", 0.0)
    buzz_mix = preset.get("buzz_mix", 0.0)
    if buzz_hz > 0 and buzz_mix > 0 and n > SR:
        ph = 2 * np.pi * buzz_hz * t + 0.25 * np.sin(2 * np.pi * 5.5 * t)
        carrier = np.tanh(2.2 * np.sin(ph))          # square-ish pulse -> rich robot sidebands
        ringmod = wet * (0.62 + 0.38 * carrier)
        wet = (wet * (1 - buzz_mix) + ringmod * buzz_mix * 1.45).astype(np.float32)
    # 4) small-body EQ: highpass + lowpass + toy-speaker presence peaks
    eq = _hp_curve(f, preset["hp_hz"], 2) * _lp_curve(f, preset["lp_hz"], 2)
    for fc, gdb, q in preset.get("presence", []):
        eq = eq * _peak_curve(f, fc, gdb, q)
    wet = _apply_curve(wet, f, eq)
    # 5) grit: soft saturation + light bit crush
    drive = preset.get("drive", 2.0)
    wet = np.tanh(drive * wet / (np.max(np.abs(wet)) + 1e-9)) / np.tanh(drive)
    q = 2 ** (preset["crush_bits"] - 1)
    crushed = np.round(wet * q) / q
    wet = wet * (1 - preset["crush_mix"]) + crushed * preset["crush_mix"]
    # 6) robot-car layer (off for chip): quiet motor bed under the speech, plus start blip
    motor = _make_motor(n, preset)
    env = np.abs(full)
    k = int(0.04 * SR)
    env = np.convolve(env, np.ones(k, dtype=np.float32) / k, mode="same")
    env = env / (np.max(env) + 1e-9)
    wet = wet + motor * (0.35 + 0.65 * env)
    # restore blip at full strength (it was filtered with speech chain above)
    if len(blip):
        b = blip * (10 ** (preset.get("blip_db", -18.0) / 20.0))
        wet[:len(b)] = wet[:len(b)] * 0.35 + b
    # 7) small-body room
    ir = _make_room_ir(preset, rng)
    rev = _fft_conv(wet, ir)
    wet = (1 - preset["room_wet"]) * wet + preset["room_wet"] * rev * 2.2
    # 8) tail fade + final soft limit
    tail = int(0.025 * SR)
    if len(wet) > 2 * tail:
        wet[:tail] *= np.linspace(0, 1, tail, dtype=np.float32)
        wet[-tail:] *= np.linspace(1, 0, tail, dtype=np.float32)
    wet = wet - float(wet.mean())
    peak = np.max(np.abs(wet)) + 1e-9
    wet = np.tanh(1.15 * wet / peak) / np.tanh(1.15) * 0.92
    return wet.astype(np.float32)
