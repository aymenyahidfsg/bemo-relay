"""BEMO voice engine (v5): base TTS + original in-repo character DSP (scripts/voice/bemo_robot.py).

Owner feedback shaped this version:
  * The character voice is BEMO's identity, applied identically to auditions,
    offline library and runtime replies.  Active v5 character: "chip" — a
    high, bright cartoon "chipmunk" voice modelled on the owner's Fish Audio
    reference samples (pitch + formants shifted up, ~286 Hz Arabic / ~450 Hz
    English target, presence around 1.5-2 kHz, softer 3.8 kHz, no robot
    buzz/motor).  Older robot-car presets stay for A/B.
  * v5 pronunciation pass: expanded Latin->Arabic lexicon (case-insensitive
    phrases + more words), optional `pronunciation_ar` word/phrase overrides
    (Darja vocalisation for the Arabic base; display text is never changed)
    and optional `pronunciation_en` respellings for pure-English lines.
  * Arabic / Darja pronunciation: any sentence containing Arabic letters is voiced by the
    Arabic base ONLY.  Latin tokens inside it are rewritten to Arabic script for pronunciation
    (XO -> إكس أو, O -> أو, X -> إكس, Hello -> أهلاً, Three cups -> ثلاثة كؤوس...) so English
    is never stitched into an Arabic sentence.
  * Pure English sentences use the English base and are never touched by the Arabic lexicon.
  * Procedural SFX were removed entirely (owner rejected them); SFX are real Kenney CC0 recordings.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import wave

import numpy as np

import bemo_robot as br

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
VOICE_DIR = ROOT / "artifacts" / "voice"
PROFILE_PATH = VOICE_DIR / "voice_profile.json"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

TARGET_LUFS = -16.0
PEAK_DBFS = -1.5
SAMPLE_RATE = 22050

ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_WORD_RE = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")
TOKEN_RE = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*|[\u0600-\u06FF]+|[0-9]+(?:[.,][0-9]+)?|[^\sA-Za-z0-9\u0600-\u06FF]+|\s+")
# Arabic letters + harakat only (no Arabic punctuation/digits/tatweel), so a
# pronunciation override still matches a word next to «،» or «؟».
ARABIC_WORD_RE = re.compile(r"[\u0621-\u063A\u0641-\u064A\u0671-\u06D3\u064B-\u065F\u0670]+")
HARAKAT_RE = re.compile(r"[\u064B-\u065F\u0670]")
TATWEEL_RE = re.compile(r"\u0640+")
ZERO_WIDTH_RE = re.compile(r"[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF]")
SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([،؛؟!.,:;])")
MULTI_SPACE_RE = re.compile(r"[ \t\u00A0]{2,}")


def load_profile() -> dict:
    """Load the voice profile. BEMO_VOICE_PROFILE can point at a copy of it
    (the cloud relay image ships the same file at /app/voice_profile.json, so the
    online path and the offline generator use one profile and one pass)."""
    override = os.environ.get("BEMO_VOICE_PROFILE", "").strip()
    path = pathlib.Path(override) if override else PROFILE_PATH
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- profile helpers
def active_character(profile: dict, override: str | None = None) -> str:
    name = override or profile["character"]["active"]
    if name not in br.PRESETS:
        raise KeyError(f"unknown character preset {name!r}")
    return name


def base_ar(profile: dict, override: str | None = None) -> dict:
    sec = profile["base_voices"]["arabic"]
    vid = override or sec["default"]
    cand = next((c for c in sec["candidates"] if c["id"] == vid), {"id": vid, "gender": "female", "label": vid})
    return cand


def base_en(profile: dict, override: str | None = None, ar_gender: str = "female") -> dict:
    sec = profile["base_voices"]["english"]
    if override:
        vid = override
    else:
        vid = sec.get("by_gender", {}).get(ar_gender) or sec["default"]
    cand = next((c for c in sec["candidates"] if c["id"] == vid), {"id": vid, "gender": "female", "label": vid})
    return cand


def active_identity(profile: dict, character: str | None = None,
                    ar_voice: str | None = None, en_voice: str | None = None) -> dict:
    """Canonical description of the BEMO voice identity used in manifests/logs."""
    ch = active_character(profile, character)
    ar = base_ar(profile, ar_voice)
    en = base_en(profile, en_voice, ar.get("gender", "female"))
    return {
        "id": f"bemo_robotcar.{ch}",
        "character": ch,
        "label": f"BEMO Voice — {br.PRESETS[ch]['label']}",
        "base_arabic_voice_id": ar["id"],
        "base_english_voice_id": en["id"],
        "provider_default": profile.get("provider_default", "edge"),
        "license_status": profile.get("license_status", ""),
    }


def active_voice(profile: dict | None = None) -> dict:
    """Backward-compatible: returns the active identity dict."""
    return active_identity(profile or load_profile())


def prosody_for(profile: dict, emotion: str, tone: str) -> tuple[str, str]:
    """Return (rate, pitch) strings for TTS from emotion + tone presets."""
    base = profile["emotion_prosody"].get(emotion, profile["emotion_prosody"]["neutral"])
    rate = int(base.get("rate_pct", 0))
    pitch = int(base.get("pitch_hz", 0))
    if tone == "cheeky":
        adj = profile.get("tone_adjust", {}).get("cheeky", {})
        rate += int(adj.get("rate_pct", 0))
        pitch += int(adj.get("pitch_hz", 0))
    return f"{rate:+d}%", f"{pitch:+d}Hz"


# --------------------------------------------------------------------------- text -> segments
FALLBACK_DIGRAPHS = [
    ("ch", "تش"), ("sh", "ش"), ("th", "ث"), ("ph", "ف"), ("kh", "خ"), ("gh", "غ"),
    ("ck", "ك"), ("qu", "كو"), ("oo", "و"), ("ee", "ي"), ("ou", "او"), ("ai", "اي"),
]
FALLBACK_LETTERS = {
    "a": "ا", "b": "ب", "c": "ك", "d": "د", "e": "ي", "f": "ف", "g": "غ", "h": "ه",
    "i": "ي", "j": "ج", "k": "ك", "l": "ل", "m": "م", "n": "ن", "o": "و", "p": "ب",
    "q": "ق", "r": "ر", "s": "س", "t": "ت", "u": "و", "v": "ف", "w": "و", "x": "كس",
    "y": "ي", "z": "ز",
}
# Arabic names of English letters for unknown acronyms (AI, GO, LED...).
LETTER_NAMES_AR = {
    "a": "إيه", "b": "بي", "c": "سي", "d": "دي", "e": "إي", "f": "إف", "g": "جي",
    "h": "إتش", "i": "آي", "j": "جي", "k": "كاي", "l": "إل", "m": "إم", "n": "إن",
    "o": "أو", "p": "بي", "q": "كيو", "r": "آر", "s": "إس", "t": "تي", "u": "يو",
    "v": "في", "w": "دبليو", "x": "إكس", "y": "واي", "z": "زد",
}

# Letters the ar-DZ base voice cannot read: measured with the ASR check
# (scripts/b4/cloud/pron_eval.py). «ڨ» and «گ» were dropped or read as a glottal
# stop; «ق» is read clearly in Darja words (the dialect reads ق as /g/ anyway).
DIALECT_LETTER_FIX = str.maketrans({"ڨ": "ق", "گ": "ق"})


def clean_tts_text(text: str) -> str:
    """Normalise text right before TTS: strip tatweel/zero-width chars, fix
    spacing around punctuation, collapse repeated spaces, turn ellipsis into an
    Arabic comma, and replace letters the base voice cannot pronounce."""
    t = ZERO_WIDTH_RE.sub("", text)
    t = t.translate(DIALECT_LETTER_FIX)
    t = t.replace("ـ", "").replace("…", "،")
    t = SPACE_BEFORE_PUNCT_RE.sub(r"\1", t)
    t = MULTI_SPACE_RE.sub(" ", t)
    return t.strip()


def _bare_ar(s: str) -> str:
    """Arabic word without harakat/tatweel, used for tolerant override lookup."""
    return TATWEEL_RE.sub("", HARAKAT_RE.sub("", s))


# Prefix/suffix handling so ONE map entry also covers the clitic forms that
# Darja writes as one word (والظل، للحاسوب، قدمك، قالتلو). The map keeps the base
# word; the pass adds the clitic with its own vowel.
CLITIC_PREFIX = {"و": "وَ", "ف": "فَ", "ب": "بِ", "ك": "كَ", "ل": "لِ"}
CLITIC_SUFFIX = {"هاش": "هَاش", "هَا": "هَا", "هُمْ": "هُمْ", "كُمْ": "كُمْ",
                 "كِش": "كِش", "نَا": "نَا", "ك": "ك", "ه": "ه", "و": "و"}
SUN_LETTERS = "تثدذرزسشصضطظلن"


def pronunciation_lookup(word: str, mapping: dict, depth: int = 0) -> str | None:
    """Find the TTS form of `word`: exact, bare, or with its clitics.

    Deterministic and recursion-limited. Returns None when the word is unknown,
    so the caller can leave it untouched (never invent a pronunciation).
    """
    if not word:
        return None
    if word in mapping:
        return mapping[word]
    bare = _bare_ar(word)
    if bare in mapping:
        return mapping[bare]
    if depth >= 3 or len(bare) < 4:
        return None

    # definite article: الحساس -> ال + حساس
    if bare.startswith("ال") and len(bare) >= 5:
        val = pronunciation_lookup(bare[2:], mapping, depth + 1)
        if val:
            return "ال" + val
    # ل + ال written as «لل»: للحاسوب -> لِل + حاسوب
    if bare.startswith("لل") and len(bare) >= 5:
        val = pronunciation_lookup("ال" + bare[2:], mapping, depth + 1)
        if val:
            return "لِل" + val[2:]

    # possessive / object suffix: قدمك -> قدم + ك
    for suf in sorted(CLITIC_SUFFIX, key=len, reverse=True):
        if bare.endswith(suf) and len(bare) - len(suf) >= 3:
            val = pronunciation_lookup(bare[:-len(suf)], mapping, depth + 1)
            if val:
                return val + CLITIC_SUFFIX[suf]

    # conjunction / preposition: والظل -> و + الظل
    if bare[0] in CLITIC_PREFIX and len(bare) >= 4:
        val = pronunciation_lookup(bare[1:], mapping, depth + 1)
        if val:
            return CLITIC_PREFIX[bare[0]] + val
    return None


def pronunciation_mode() -> str:
    """BEMO_PRON_MODE: full (default) | sound (respellings only) | off.

    `full` is the default because the pre-generated offline library was made
    with the whole map: online must use the same text to sound the same.
    """
    mode = os.environ.get("BEMO_PRON_MODE", "full").strip().lower()
    return mode if mode in ("full", "sound", "off") else "full"


_pron_cache: dict[tuple[int, str], dict] = {}


def pronunciation_map(mapping: dict) -> dict:
    """The map as the active mode wants it (cached per profile object)."""
    mode = pronunciation_mode()
    if mode == "off":
        return {}
    if mode == "full":
        return mapping
    key = (id(mapping), mode)
    cached = _pron_cache.get(key)
    if cached is None:
        cached = {k: v for k, v in mapping.items() if _bare_ar(k) != _bare_ar(v)}
        _pron_cache[key] = cached
    return cached


def _apply_pronunciation(text: str, mapping: dict) -> str:
    """Apply TTS-only pronunciation overrides to Arabic-script words/phrases.

    Multi-word keys are replaced first (literal, with or without harakat/tatweel),
    then single words.  A catalog token that already carries harakat (e.g. «كمّل»,
    «مرحباً») still matches the bare-keyed override.  The text shown to the user
    (catalog) is never changed; only the TTS input changes.
    """
    mapping = pronunciation_map(mapping)
    if not mapping:
        return text
    bare_index: dict[str, str] = {}
    for k, v in mapping.items():
        bare_index.setdefault(_bare_ar(k), v)
    for ph in sorted((k for k in mapping if " " in k), key=len, reverse=True):
        text = text.replace(ph, mapping[ph])
        ph_bare = _bare_ar(ph)
        if ph_bare != ph:
            # also match the phrase when the source text has no harakat/tatweel
            text = re.sub(r"(?<![\u0621-\u064A])" + re.escape(ph_bare) + r"(?![\u0621-\u064A])",
                          mapping[ph], text)

    def repl(m: re.Match) -> str:
        w = m.group(0)
        if w in mapping:
            return mapping[w]
        bare = _bare_ar(w)
        if bare in mapping:
            return mapping[bare]
        if bare in bare_index:
            return bare_index[bare]
        found = pronunciation_lookup(w, mapping)
        return found if found else w

    return ARABIC_WORD_RE.sub(repl, text)


def _apply_pronunciation_en(text: str, profile: dict) -> str:
    mapping = profile.get("pronunciation_en", {})
    if not mapping:
        return text

    def repl(m: re.Match) -> str:
        w = m.group(0)
        return mapping.get(w) or mapping.get(w.lower()) or w

    return LATIN_WORD_RE.sub(repl, text)


def _latin_to_arabic(word: str) -> str:
    """Best-effort Arabic-script transliteration fallback for an unknown Latin token.

    Short ALL-CAPS tokens (AI, LED, OK...) are spelled with Arabic letter names
    so acronyms are pronounced letter by letter.  Everything else uses phonetic
    digraphs + single-letter fallback.
    """
    if word.isupper() and 2 <= len(word) <= 5 and all(c.lower() in LETTER_NAMES_AR for c in word):
        return " ".join(LETTER_NAMES_AR[c.lower()] for c in word)
    w = word.lower()
    out = []
    i = 0
    while i < len(w):
        for a, b in FALLBACK_DIGRAPHS:
            if w.startswith(a, i):
                out.append(b)
                i += len(a)
                break
        else:
            ch = w[i]
            if ch in FALLBACK_LETTERS:
                out.append(FALLBACK_LETTERS[ch])
            elif ch.isdigit() or ch in "-'":
                out.append(ch)
            i += 1
    return "".join(out)


def arabicize_text(text: str, profile: dict) -> str:
    """Rewrite every Latin token of an Arabic-containing sentence into Arabic script.

    Common phrases (lexicon_phrases_ar) are replaced first, then word-level
    lexicon_ar, then a deterministic letter fallback.  Pure English text is
    returned unchanged by callers (this helper is only used on Arabic text).
    """
    lexicon = profile.get("lexicon_ar", {})
    phrases = profile.get("lexicon_phrases_ar", {})
    out = text
    for ph in sorted(phrases, key=len, reverse=True):
        # case-insensitive phrase match, whole Latin words only
        out = re.sub(r"(?<![A-Za-z])" + re.escape(ph) + r"(?![A-Za-z])", phrases[ph], out,
                     flags=re.IGNORECASE)

    def repl(m: re.Match) -> str:
        w = m.group(0)
        mapped = lexicon.get(w) or lexicon.get(w.lower())
        return mapped if mapped else _latin_to_arabic(w)

    out = LATIN_WORD_RE.sub(repl, out)
    # TTS-only Darja/Arabic vocalisation overrides (display text unchanged)
    return clean_tts_text(_apply_pronunciation(out, profile.get("pronunciation_ar", {})))


def _apply_lexicon(text: str, lexicon: dict[str, str]) -> str:
    def repl(m: re.Match) -> str:
        w = m.group(0)
        return lexicon.get(w) or lexicon.get(w.lower()) or w
    return LATIN_WORD_RE.sub(repl, text)


def plan_segments(text: str, profile: dict) -> list[tuple[str, str]]:
    """Return the base-voice plan [('ar'|'en', part), ...] for a text.

    Rules (v3 — owner feedback: never mix English inside Arabic sentences):
      * Text WITHOUT Arabic letters (pure English/numbers): never touched by the
        Arabic lexicon, returned whole as one English segment.
      * Text WITH Arabic letters: rendered ONLY by the Arabic base.  Every Latin
        token is rewritten into Arabic script for pronunciation (phrases first,
        then lexicon_ar: XO -> إكس أو, O -> أو, X -> إكس, Hello -> أهلاً,
        Three cups -> ثلاثة كؤوس...; unknown tokens use a letter fallback).
        No English segment is produced, so the output is one consistent Arabic
        base line before the character DSP is applied.
    """
    raw = text.strip()
    if not raw:
        return []
    if not ARABIC_RE.search(raw):
        return [("en", clean_tts_text(_apply_pronunciation_en(raw, profile)))]
    return [("ar", arabicize_text(raw, profile).strip())]


# --------------------------------------------------------------------------- TTS providers
def _edge_save(text: str, voice: str, rate: str, pitch: str, mp3_path: pathlib.Path) -> None:
    import edge_tts  # lazy import

    async def _run():
        last = None
        for attempt in range(4):
            try:
                c = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
                await c.save(str(mp3_path))
                if mp3_path.exists() and mp3_path.stat().st_size > 512:
                    return
                last = RuntimeError("empty audio")
            except Exception as e:  # network hiccup: retry with backoff
                last = e
            await asyncio.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"edge-tts failed for {voice}: {last!r}")

    asyncio.run(_run())


def _azure_save(text: str, voice: str, rate: str, pitch: str, mp3_path: pathlib.Path) -> None:
    """Licensed production path: same base voice id, Azure Speech REST (mp3 24k)."""
    import urllib.request
    import xml.sax.saxutils as sx

    key = os.environ.get("AZURE_SPEECH_KEY")
    region = os.environ.get("AZURE_SPEECH_REGION")
    if not key or not region:
        raise RuntimeError("AZURE_SPEECH_KEY / AZURE_SPEECH_REGION not set")
    lang = "ar-DZ" if voice.startswith("ar-") else "en-US"
    ssml = (
        f"<speak version='1.0' xml:lang='{lang}'>"
        f"<voice name='{voice}'><prosody rate='{rate}' pitch='{pitch}'>"
        f"{sx.escape(text)}</prosody></voice></speak>"
    )
    req = urllib.request.Request(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
        data=ssml.encode("utf-8"),
        headers={
            "Ocp-Apim-Subscription-Key": key,
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
            "User-Agent": "BEMO-B3",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        mp3_path.write_bytes(resp.read())


# --------------------------------------------------------------------------- report / manifest helpers
def postprocess(mp3_path: pathlib.Path, wav_path: pathlib.Path, trim: bool = True,
                character: str | None = None, character_seed: int = 20261216,
                lang: str | None = None, measure: bool = True) -> dict:
    """Decode TTS audio -> optional BEMO character transform -> trim, loudnorm, WAV.

    `lang` is the base language of the clip ('ar' or 'en') and selects any
    per-language target F0 of the character preset (e.g. chip: 290 Hz ar / 430 Hz en).
    Returns character info: {'character': name|None, 'f0_in_hz': ..., 'f0_target_hz': ...}.

    `measure=False` skips the two informational F0 estimates (input/out) for
    latency on small machines. The audio is unchanged: the character transform
    gets its own target and measures the input pitch itself.
    """
    wav_path = pathlib.Path(wav_path)
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    info = {"character": None}
    with tempfile.TemporaryDirectory(prefix="bemo_post_") as td:
        if character:
            x = br.decode_audio(mp3_path)
            f0 = br.estimate_f0(x) if measure else 0.0
            target = br.target_f0_for(character, lang or "ar")
            # apply and record how far the adaptive pitch targeting moved this base
            y = br.robotize(x, character, seed=character_seed, target_f0_hz=target)
            src = pathlib.Path(td) / "robot.wav"
            br.write_wav(src, y)
            info = {"character": character, "f0_in_hz": round(f0, 1),
                    "f0_target_hz": round(target, 1), "lang": lang or "ar"}
        else:
            src = pathlib.Path(mp3_path)
        af = []
        if trim:
            af.append("silenceremove=start_periods=1:start_duration=0.02:start_threshold=-45dB")
            af.append("areverse")
            af.append("silenceremove=start_periods=1:start_duration=0.02:start_threshold=-45dB")
            af.append("areverse")
        af.append(f"loudnorm=I={TARGET_LUFS}:TP={PEAK_DBFS}:LRA=9")
        af.append(f"aresample={SAMPLE_RATE}")
        cmd = [
            FFMPEG, "-y", "-v", "error", "-i", str(src),
            "-af", ",".join(af), "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "pcm_s16le", str(wav_path),
        ]
        subprocess.run(cmd, check=True)
    with wave.open(str(wav_path), "rb") as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    z = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if measure and len(z) > 2000:
        info["f0_out_hz"] = round(br.estimate_f0(z), 1)
    return info


def wav_info(wav_path: pathlib.Path) -> dict:
    with wave.open(str(wav_path), "rb") as w:
        frames = w.getnframes()
        rate = w.getframerate()
        ch = w.getnchannels()
        width = w.getsampwidth()
    data = pathlib.Path(wav_path).read_bytes()
    return {
        "sample_rate_hz": rate,
        "channels": ch,
        "bits": width * 8,
        "codec": "PCM_S16LE" if width == 2 else f"PCM_{width * 8}",
        "duration_ms": int(round(frames * 1000.0 / rate)),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _piper_save(text: str, lang: str, wav_path: pathlib.Path) -> None:
    """Fully local/offline TTS via Piper (MIT licence).  The same BEMO character
    DSP, prosody, pronunciation pass and post chain are applied afterwards, so
    offline lines get the same BEMO voice character as online lines.

    Needs: BEMO_PIPER_EXE (piper executable) and BEMO_PIPER_MODEL_AR /
    BEMO_PIPER_MODEL_EN (local .onnx voice model paths).
    """
    exe = os.environ.get("BEMO_PIPER_EXE") or shutil.which("piper")
    if exe and pathlib.Path(exe).exists():
        exe = str(pathlib.Path(exe).resolve())
    model = os.environ.get("BEMO_PIPER_MODEL_AR" if lang == "ar" else "BEMO_PIPER_MODEL_EN")
    if not exe:
        raise RuntimeError("local provider: set BEMO_PIPER_EXE to the piper executable")
    if not model or not pathlib.Path(model).exists():
        raise RuntimeError(f"local provider: set BEMO_PIPER_MODEL_{lang.upper()} to a local voice model")
    wav_path = pathlib.Path(wav_path).resolve()
    proc = subprocess.run([exe, "--model", str(pathlib.Path(model).resolve()),
                           "--output_file", str(wav_path)],
                          input=text.encode("utf-8"), capture_output=True)
    if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 512:
        raise RuntimeError(f"piper failed for {text!r}: {proc.stderr.decode('utf-8', 'replace')[:200]}")


# --------------------------------------------------------------------------- synthesis core
def _seg_plan_for_job(text: str, profile: dict, voice_id: str | None = None,
                      ar_voice: str | None = None, en_voice: str | None = None) -> list[tuple[str, str]]:
    segs = plan_segments(text, profile)
    if not segs:
        raise ValueError(f"no speakable text in {text!r}")
    if voice_id:  # explicit override: single base voice for the whole text
        if ARABIC_RE.search(text):
            return [("ar", arabicize_text(text, profile).strip())]
        return [("en", text.strip())]
    return segs


async def _synth_one(job: dict, profile: dict, log=print) -> dict:
    """Synthesize one job (text + out + prosody + identity overrides). Returns info dict."""
    out = pathlib.Path(job["out"])
    out.parent.mkdir(parents=True, exist_ok=True)
    provider = job.get("provider") or profile.get("provider_default", "edge")
    character = job["character"]
    rate = job.get("rate", "+0%")
    pitch = job.get("pitch", "+0Hz")
    ar = base_ar(profile, job.get("ar_voice"))
    en = base_en(profile, job.get("en_voice"), ar.get("gender", "female"))
    segs = _seg_plan_for_job(job["text"], profile, job.get("voice_id"), job.get("ar_voice"), job.get("en_voice"))
    last_err = None
    for attempt in range(4):
        try:
            with tempfile.TemporaryDirectory(prefix="bemo_tts_") as td:
                td = pathlib.Path(td)
                waves: list[np.ndarray] = []
                used: list[dict] = []
                for i, (cls, seg_text) in enumerate(segs):
                    vid = en["id"] if cls == "en" else ar["id"]
                    mp3 = td / f"seg{i}.mp3"
                    src_path = mp3
                    if provider == "edge":
                        import edge_tts
                        c = edge_tts.Communicate(seg_text, vid, rate=rate, pitch=pitch)
                        await c.save(str(mp3))
                        if not mp3.exists() or mp3.stat().st_size < 512:
                            raise RuntimeError(f"empty audio for segment {seg_text!r}")
                    elif provider == "azure":
                        _azure_save(seg_text, vid, rate, pitch, mp3)
                    elif provider == "local":
                        src_path = td / f"seg{i}.wav"
                        _piper_save(seg_text, cls, src_path)
                    else:
                        raise ValueError(f"unknown provider {provider}")
                    waves.append(br.decode_audio(src_path))
                    used.append({"lang": cls, "voice_id": vid, "text": seg_text})
                if len(waves) == 1:
                    x = waves[0]
                else:
                    gap = np.zeros(int(0.14 * SAMPLE_RATE), dtype=np.float32)
                    parts = []
                    for i, w in enumerate(waves):
                        if i:
                            parts.append(gap)
                        parts.append(w)
                    x = np.concatenate(parts).astype(np.float32)
                # trim silence once before the character pass so motor/blip timing is clean
                raw_wav = td / "combined.wav"
                br.write_wav(raw_wav, x)
                # pure-English clips use the English target; anything with Arabic uses the Arabic target
                lang_key = "en" if used and all(u["lang"] == "en" for u in used) else "ar"
                info = postprocess(raw_wav, out, trim=True, character=character, character_seed=job.get("seed", 20261216),
                                   lang=lang_key)
            wi = wav_info(out)
            wi.update({
                "voice_id": f"bemo_robotcar.{character}",
                "character": character,
                "base_voice_ids": (sorted({f"local-piper:{u['lang']}" for u in used}) if provider == "local"
                                   else sorted({u["voice_id"] for u in used})),
                "segments": used,
                "provider": provider,
                "rate": rate,
                "pitch": pitch,
                **{k: v for k, v in info.items() if k != "character"},
            })
            log(f"[{out.name}] {wi['duration_ms']} ms  {wi['voice_id']}  bases={','.join(wi['base_voice_ids'])}")
            return wi
        except Exception as e:
            last_err = e
            if attempt < 3:
                await asyncio.sleep(0.7 * (attempt + 1))
    log(f"FAILED {out.name}: {last_err!r}")
    return {"error": repr(last_err)}


async def synthesize_many(jobs: list[dict], concurrency: int = 4, log=print) -> list[dict]:
    """Run many synthesis jobs. Each job: text, out, rate, pitch, provider, character (+ optional ar_voice/en_voice/voice_id)."""
    profile = load_profile()
    sem = asyncio.Semaphore(concurrency)
    results: list[dict | None] = [None] * len(jobs)

    async def one(i: int, job: dict):
        async with sem:
            j = dict(job)
            j.setdefault("character", active_character(profile))
            results[i] = await _synth_one(j, profile, log=log)

    await asyncio.gather(*(one(i, j) for i, j in enumerate(jobs)))
    return results  # type: ignore[return-value]


def _cache_key(text: str, character: str, rate: str, pitch: str, provider: str,
               ar_voice: str, en_voice: str, profile: dict) -> str:
    payload = json.dumps({"text": text, "character": character, "rate": rate, "pitch": pitch,
                          "provider": provider, "ar": ar_voice, "en": en_voice,
                          "profile": profile.get("profile_id")}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def synthesize(text: str, out_wav: pathlib.Path, character: str | None = None,
               rate: str = "+0%", pitch: str = "+0Hz", provider: str = "edge",
               ar_voice: str | None = None, en_voice: str | None = None,
               cache: bool = False, offline: bool = False,
               cache_dir: str | pathlib.Path | None = None) -> dict:
    """Synthesize arbitrary text with the BEMO character voice and write the standard WAV.

    Offline parity: every generated line runs through the same pronunciation
    pass, prosody, base routing, character DSP and post chain as the offline
    library.  With `cache=True` the exact WAV is kept in `runtime_cache/`, so a
    line generated once online replays byte-identically offline (`offline=True`,
    cache hit) or is synthesised locally with `provider="local"` (Piper + same
    BEMO character).
    """
    profile = load_profile()
    ch = active_character(profile, character)
    ident = active_identity(profile, ch, ar_voice, en_voice)
    cdir = pathlib.Path(cache_dir) if cache_dir else (VOICE_DIR / "runtime_cache")
    key = _cache_key(text, ch, rate, pitch, provider, ident["base_arabic_voice_id"],
                     ident["base_english_voice_id"], profile)
    cpath, cmeta = cdir / f"{key}.wav", cdir / f"{key}.json"
    out_wav = pathlib.Path(out_wav)
    if (cache or offline) and cpath.exists() and cmeta.exists():
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cpath, out_wav)
        info = json.loads(cmeta.read_text(encoding="utf-8"))
        info["cache_hit"] = True
        return info
    if offline and provider != "local":
        raise RuntimeError("offline mode: no cached audio for this line "
                           "(generate it online once, or use --provider local)")
    job = {"text": text, "out": str(out_wav), "rate": rate, "pitch": pitch, "provider": provider,
           "character": ch, "ar_voice": ar_voice, "en_voice": en_voice}
    res = asyncio.run(_synth_one(job, profile, log=lambda *_: None))
    if "error" in res and "duration_ms" not in res:
        raise RuntimeError(res["error"])
    if cache and out_wav.exists():
        cdir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out_wav, cpath)
        cmeta.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        res["cache_key"] = key
    return res
