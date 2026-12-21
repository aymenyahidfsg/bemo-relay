#!/usr/bin/env python3
"""BEMO B4 relay: device contract -> Microsoft Foundry + Azure Speech.

Runs on the owner's PC (or any host) and holds the provider key. The BEMO core
never sees a credential: it only calls this relay over HTTPS.

Endpoints
  GET  /health          -> {"ok": true, "service": "bemo-relay", "persona": ...,
                           "audio_filter": "chip", ...}
  POST /bemo/cloud      -> validated flat JSON reply (speech_text, emotion,
                           motor_action, servo_action, base64 WAV from Azure
                           Speech, voice id, provider label)

Config (environment, or KEY=VALUE files loaded from ~/.bemo/foundry.env then
~/.bemo/relay.env, env vars win):
  AZURE_FOUNDRY_API_KEY        required, never logged
  FOUNDRY_PROJECT_ENDPOINT     required, e.g.
                               https://<resource>.services.ai.azure.com/api/projects/<project>
  FOUNDRY_DEPLOYMENT           default gpt-5-mini
  SPEECH_REGION                default francecentral
  BEMO_RELAY_HOST              default 127.0.0.1
  BEMO_RELAY_PORT              default 8787
  BEMO_RELAY_TOKEN             optional shared secret; when set the device must
                               send X-Bemo-Relay-Token

Personality: the system instructions come from bemo_persona.py (same file for
the host relay and the container image), so every cloud reply uses one BEMO
character and one voice.

Dependencies: the standard library plus numpy and ffmpeg, needed by BEMO's own
chip voice filter (bemo_chip.py -> scripts/voice/bemo_voice.py +
bemo_robot.py). Cloud replies are returned as mono PCM 16-bit WAV at 22,050 Hz,
the same format the offline library uses.
"""
import base64
import hmac
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
import xml.sax.saxutils as saxutils
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bemo_chip
import bemo_speech_text
from bemo_persona import PERSONA_VERSION, build_instructions

EMOTIONS = [
    "neutral", "happy", "content", "relieved", "playful", "proud", "smug", "excited",
    "love", "worried", "sad", "surprised", "angry", "annoyed", "sleepy", "bored",
    "confused", "focused", "curious", "grateful", "sympathetic", "hopeful", "guilty",
    "disgusted", "dizzy", "shy", "thoughtful", "determined", "grumpy", "overjoyed",
    "lonely", "comforted", "eager", "astounded", "tender", "restless",
]
MOTOR_ACTIONS = [
    "none", "stop", "move_forward_small", "move_back_small", "turn_left_small",
    "turn_right_small", "step_back_flinch", "greet_dance", "birthday_dance",
    "servo_nod", "servo_shake", "servo_look_around", "servo_center", "startle_snap",
]
SERVO_ACTIONS = ["none", "nod_yes", "servo_nod", "servo_shake", "servo_look_around", "servo_center"]
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
MAX_BODY = 64 * 1024
CLOUD_MODE = False          # set in main(); Azure Container Apps sets BEMO_CLOUD_MODE=1
RATE_LIMIT = 30             # requests per client IP per window
RATE_WINDOW_S = 60.0
_rate_lock = threading.Lock()
_rate_hits = {}             # ip -> deque[timestamps]


def load_env_files():
    home = os.path.expanduser("~")
    for name in ("foundry.env", "relay.env"):
        path = os.path.join(home, ".bemo", name)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def cfg(name, default=""):
    return os.environ.get(name, default).strip()


def log(msg):
    print(time.strftime("%H:%M:%S") + " " + msg, flush=True)


# --------------------------------------------------------------- warm TLS links
# One kept-alive HTTPS connection per host. The first request of a process pays
# the TLS handshake; later requests reuse the socket. A stale socket is dropped
# and the request is retried once, so nothing can hang on the device.
_pool = {}
_pool_lock = threading.Lock()


def _drop(host):
    with _pool_lock:
        conn = _pool.pop(host, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def https_post(url, headers, body, timeout=45):
    """POST to `url` on a reused connection. Returns (status, body_bytes).

    Raises RelayError(504) when the host cannot be reached and
    RelayError(502) when the host answers with an error status.
    """
    parts = urllib.parse.urlsplit(url)
    host, path = parts.netloc, parts.path + (("?" + parts.query) if parts.query else "")
    last = None
    for attempt in (0, 1):
        with _pool_lock:
            conn = _pool.get(host)
            if conn is None:
                conn = http.client.HTTPSConnection(host, timeout=timeout)
                _pool[host] = conn
        try:
            conn.request("POST", path, body=body,
                         headers=dict(headers, Connection="keep-alive"))
            resp = conn.getresponse()
            data = resp.read()
            if resp.will_close:
                _drop(host)
            if resp.status >= 400:
                raise RelayError(502, "http_%d" % resp.status,
                                 data.decode("utf-8", "replace")[:300])
            return resp.status, data
        except RelayError:
            raise
        except (http.client.HTTPException, OSError) as e:
            _drop(host)
            last = e
            if attempt:
                break
    raise RelayError(504, "unreachable", str(last)[:200])


def allow_request(client_ip):
    """Simple per-IP sliding window. Keeps a public endpoint from draining credit."""
    now = time.monotonic()
    with _rate_lock:
        q = _rate_hits.setdefault(client_ip, deque())
        while q and now - q[0] > RATE_WINDOW_S:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return False
        q.append(now)
        if len(_rate_hits) > 1024:  # keep memory bounded
            for ip in [k for k, v in _rate_hits.items() if not v]:
                _rate_hits.pop(ip, None)
        return True


def token_ok(provided):
    expected = cfg("BEMO_RELAY_TOKEN")
    if not expected:
        return not CLOUD_MODE  # host dev mode may run without a token; cloud may not
    return hmac.compare_digest(provided or "", expected)


class RelayError(Exception):
    def __init__(self, status, code, detail=""):
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail


def truncate_cp(text, limit):
    """Trim to at most `limit` code points at a word boundary when possible."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip("،,;.:!؟ ")


def build_schema(max_reply_chars):
    return {
        "type": "object",
        "properties": {
            "speech_text": {"type": "string"},
            "emotion": {"type": "string", "enum": EMOTIONS},
            "motor_action": {"type": "string", "enum": MOTOR_ACTIONS},
            "servo_action": {"type": "string", "enum": SERVO_ACTIONS},
        },
        "required": ["speech_text", "emotion", "motor_action", "servo_action"],
        "additionalProperties": False,
    }


def call_foundry(query, context, max_reply_chars, request_id):
    key = cfg("AZURE_FOUNDRY_API_KEY")
    endpoint = cfg("FOUNDRY_PROJECT_ENDPOINT")
    deployment = cfg("FOUNDRY_DEPLOYMENT", "gpt-5-mini")
    if not key or not endpoint:
        raise RelayError(503, "relay_not_configured")
    ar = bool(ARABIC_RE.search(query))
    # One persona, one voice: the instructions come from bemo_persona.py only.
    instructions = build_instructions(ar, max_reply_chars)
    body = {
        "model": deployment,
        "instructions": instructions,
        "input": query,
        "max_output_tokens": 2500,
        # FOUNDRY_EFFORT=minimal cuts thinking time; low keeps more nuance.
        "reasoning": {"effort": cfg("FOUNDRY_EFFORT", "low")},
        "text": {"format": {"type": "json_schema", "name": "bemo_reply", "strict": True,
                            "schema": build_schema(max_reply_chars)}},
    }
    url = endpoint.rstrip("/") + "/openai/v1/responses"
    t0 = time.time()
    _, raw = https_post(url, {"api-key": key, "Content-Type": "application/json"},
                        json.dumps(body).encode("utf-8"), timeout=45)
    elapsed = time.time() - t0
    data = json.loads(raw.decode("utf-8"))
    text = None
    for item in data.get("output", []):
        if item.get("type") == "message":
            for content in item.get("content", []):
                if content.get("type") == "output_text":
                    text = content.get("text")
    if not text:
        raise RelayError(502, "foundry_empty_reply", "status=" + str(data.get("status")))
    try:
        reply = json.loads(text)
    except json.JSONDecodeError:
        raise RelayError(502, "foundry_bad_json", text[:200])
    speech = str(reply.get("speech_text", "")).strip()
    if not speech:
        raise RelayError(502, "foundry_empty_speech")
    speech = truncate_cp(speech, max_reply_chars)
    emotion = reply.get("emotion") if reply.get("emotion") in EMOTIONS else "neutral"
    motor = reply.get("motor_action") if reply.get("motor_action") in MOTOR_ACTIONS else "none"
    servo = reply.get("servo_action") if reply.get("servo_action") in SERVO_ACTIONS else "none"
    usage = data.get("usage", {})
    log("foundry ok id=%s model=%s persona=%s lang=%s chars=%d latency=%.2fs tokens=%s/%s" % (
        request_id, deployment, PERSONA_VERSION, "ar" if ar else "en", len(speech), elapsed,
        usage.get("input_tokens", "?"), usage.get("output_tokens", "?")))
    return speech, emotion, motor, servo, elapsed


def synth_speech(text, request_id):
    key = cfg("AZURE_FOUNDRY_API_KEY")
    region = cfg("SPEECH_REGION", "francecentral")
    ar = bool(ARABIC_RE.search(text))
    voice = "ar-DZ-AminaNeural" if ar else "en-US-EmmaMultilingualNeural"
    lang = "ar-DZ" if ar else "en-US"
    ssml = (
        "<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='%s'>"
        "<voice name='%s'>%s</voice></speak>" % (lang, voice, saxutils.escape(text))
    )
    url = "https://%s.tts.speech.microsoft.com/cognitiveservices/v1" % region
    t0 = time.time()
    # Same base format as the offline library (24 kHz mp3), so the chip filter
    # gets the same input it gets offline.
    _, raw = https_post(url, {
        "Ocp-Apim-Subscription-Key": key,
        "Content-Type": "application/ssml+xml; charset=utf-8",
        "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
        "User-Agent": "BEMO-Relay/1.1",
    }, ssml.encode("utf-8"), timeout=30)
    if len(raw) < 512:
        raise RelayError(502, "speech_bad_audio")
    t_speech = time.time() - t0
    info = {"voice": voice, "speech_ms": round(t_speech * 1000.0, 1),
            "base_bytes": len(raw), "filter": "none", "filter_ms": 0.0}
    if bemo_chip.enabled():
        try:
            audio, chip = bemo_chip.apply_chip(raw, "ar" if ar else "en")
            info.update(filter=chip.get("filter", "chip"),
                        filter_ms=float(chip.get("filter_ms", 0.0)),
                        f0_in_hz=chip.get("f0_in_hz"), f0_out_hz=chip.get("f0_out_hz"),
                        f0_target_hz=chip.get("f0_target_hz"))
        except Exception as e:  # never lose the reply: fall back to the raw base line
            log("chip failed id=%s %r" % (request_id, e))
            audio = bemo_chip.to_wav_22050(raw)
    else:
        audio = bemo_chip.to_wav_22050(raw)
    if len(audio) < 44 or audio[:4] != b"RIFF":
        raise RelayError(502, "speech_bad_wav")
    info["audio_bytes"] = len(audio)
    info["audio_ms"] = bemo_chip.wav_duration_ms(audio)
    log("speech ok id=%s voice=%s base=%dB out=%dB filter=%s speech=%.2fs filter=%.2fs tts_chars=%d" % (
        request_id, voice, len(raw), len(audio), info["filter"],
        info["speech_ms"] / 1000.0, info["filter_ms"] / 1000.0, len(text)))
    return base64.b64encode(audio).decode("ascii"), info


class Handler(BaseHTTPRequestHandler):
    server_version = "BemoRelay/1.0"
    protocol_version = "HTTP/1.1"

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            self._send(200, {"ok": True, "service": "bemo-relay", "provider": "microsoft-foundry+azure-speech",
                             "model": cfg("FOUNDRY_DEPLOYMENT", "gpt-5-mini"),
                             "region": cfg("SPEECH_REGION", "francecentral"),
                             "persona": PERSONA_VERSION,
                             "pronunciation": "bemo_voice.plan_segments",
                             "pronunciation_ar_entries": len(bemo_speech_text.profile().get("pronunciation_ar", {})),
                             "audio_filter": bemo_chip.CHARACTER if bemo_chip.enabled() else "none",
                             "mode": "cloud" if CLOUD_MODE else "host"})
        else:
            self._send(404, {"ok": False, "error": "not_found"})

    def do_POST(self):
        if self.path.split("?")[0] not in ("/bemo/cloud", "/"):
            self._send(404, {"ok": False, "error": "not_found"})
            return
        request_id = uuid.uuid4().hex[:12]
        try:
            if not allow_request(self.client_address[0]):
                raise RelayError(429, "rate_limited")
            if not token_ok(self.headers.get("X-Bemo-Relay-Token", "")):
                raise RelayError(401, "unauthorized")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise RelayError(400, "bad_length")
            if length <= 0 or length > MAX_BODY:
                raise RelayError(413, "body_too_large")
            raw = self.rfile.read(length)
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RelayError(400, "bad_json")
            if req.get("schema") != "bemo.cloud.request.v1":
                raise RelayError(400, "bad_schema")
            query = req.get("query")
            if not isinstance(query, str) or not query.strip():
                raise RelayError(400, "bad_query")
            query = query.strip()[:256]
            context = req.get("context") if isinstance(req.get("context"), str) else ""
            context = context[:128]
            max_chars = req.get("max_reply_chars")
            if not isinstance(max_chars, int) or not (1 <= max_chars <= 240):
                raise RelayError(400, "bad_reply_limit")
            t0 = time.time()
            speech, emotion, motor, servo, t_foundry = call_foundry(query, context, max_chars, request_id)
            # Same pronunciation pass as the offline library (one map, one code
            # path). The reply text sent to the device stays unvocalised.
            tts_text = bemo_speech_text.speech_text_for_tts(speech)
            audio_b64, audio_info = synth_speech(tts_text, request_id)
            total = time.time() - t0
            payload = {
                "speech_text": speech,
                "emotion": emotion,
                "motor_action": motor,
                "servo_action": servo,
                "audio_wav_base64": audio_b64,
                "audio_voice": audio_info["voice"],
                "audio_filter": audio_info["filter"],
                "server_ms": {
                    "foundry": round(t_foundry * 1000.0, 1),
                    "speech": audio_info["speech_ms"],
                    "filter": round(float(audio_info["filter_ms"]), 1),
                    "total": round(total * 1000.0, 1),
                },
                "provider": "microsoft-foundry:%s+azure-speech:%s" % (
                    cfg("FOUNDRY_DEPLOYMENT", "gpt-5-mini"), cfg("SPEECH_REGION", "francecentral")),
                "request_id": request_id,
            }
            log("relay 200 id=%s query_chars=%d total=%.2fs audio_b64=%d" % (
                request_id, len(query), time.time() - t0, len(audio_b64)))
            self._send(200, payload)
        except RelayError as e:
            log("relay %d id=%s error=%s %s" % (e.status, request_id, e.code, e.detail))
            self._send(e.status, {"ok": False, "error": e.code, "request_id": request_id})
        except Exception as e:  # keep the device fail-closed, never hang
            log("relay 500 id=%s error=internal %s" % (request_id, repr(e)[:200]))
            self._send(500, {"ok": False, "error": "internal", "request_id": request_id})

    def log_message(self, fmt, *args):
        pass


def main():
    global CLOUD_MODE
    CLOUD_MODE = os.environ.get("BEMO_CLOUD_MODE", "").strip() == "1"
    if not CLOUD_MODE:
        load_env_files()
    host = cfg("BEMO_RELAY_HOST", "0.0.0.0" if CLOUD_MODE else "127.0.0.1")
    port = int(cfg("BEMO_RELAY_PORT") or os.environ.get("PORT", "").strip() or "8787")
    if not 1 <= port <= 65535:
        print("relay: invalid port %d" % port, flush=True)
        return 2
    if not cfg("AZURE_FOUNDRY_API_KEY") or not cfg("FOUNDRY_PROJECT_ENDPOINT"):
        print("relay: missing AZURE_FOUNDRY_API_KEY / FOUNDRY_PROJECT_ENDPOINT", flush=True)
        return 2
    if CLOUD_MODE and not cfg("BEMO_RELAY_TOKEN"):
        print("relay: cloud mode requires BEMO_RELAY_TOKEN", flush=True)
        return 2
    log("bemo relay listening on %s:%d mode=%s (model=%s region=%s)" % (
        host, port, "cloud" if CLOUD_MODE else "host",
        cfg("FOUNDRY_DEPLOYMENT", "gpt-5-mini"), cfg("SPEECH_REGION", "francecentral")))
    ThreadingHTTPServer((host, port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
