#!/usr/bin/env python3
"""BEMO B4 relay: device contract -> Microsoft Foundry + Azure Speech.

Runs on the owner's PC (or any host) and holds the provider key. The BEMO core
never sees a credential: it only calls this relay over HTTPS.

Endpoints
  GET  /health          -> {"ok": true, "service": "bemo-relay", ...}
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

No third-party Python packages: standard library only.
"""
import base64
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.sax.saxutils as saxutils
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
    instructions = (
        "You are BEMO (بيمو), a small expressive companion robot invented by the Algerian founder "
        "Aymen Yahiaoui. Personality: 70% cheeky/playful/sarcastic teasing, 30% friendly and normal; "
        "never insulting or unsafe. "
        + ("The user message contains Arabic letters: reply ONLY in natural Algerian Darja written in "
           "Arabic script. Do not use Latin letters and do not mix English words." if ar else
           "The user message has no Arabic letters: reply in casual English.")
        + f" Keep speech_text at most {max_reply_chars} characters. "
        "This is spoken aloud by a robot: short, natural, no lists, no emoji, no markdown. "
        "Give an emotion from the allowed enum and a safe motor/servo action; use 'none' when unsure. "
        "Never claim abilities the robot does not have (no camera, no flying, no leaving the desk)."
    )
    body = {
        "model": deployment,
        "instructions": instructions,
        "input": query,
        "max_output_tokens": 2500,
        "reasoning": {"effort": "low"},
        "text": {"format": {"type": "json_schema", "name": "bemo_reply", "strict": True,
                            "schema": build_schema(max_reply_chars)}},
    }
    url = endpoint.rstrip("/") + "/openai/v1/responses"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"api-key": key, "Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        raise RelayError(502, "foundry_http_%d" % e.code, detail)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RelayError(504, "foundry_unreachable", str(e)[:200])
    elapsed = time.time() - t0
    data = json.loads(raw)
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
    log("foundry ok id=%s model=%s lang=%s chars=%d latency=%.2fs tokens=%s/%s" % (
        request_id, deployment, "ar" if ar else "en", len(speech), elapsed,
        usage.get("input_tokens", "?"), usage.get("output_tokens", "?")))
    return speech, emotion, motor, servo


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
    req = urllib.request.Request(url, data=ssml.encode("utf-8"), method="POST", headers={
        "Ocp-Apim-Subscription-Key": key,
        "Content-Type": "application/ssml+xml; charset=utf-8",
        "X-Microsoft-OutputFormat": "riff-16khz-16bit-mono-pcm",
        "User-Agent": "BEMO-Relay/1.0",
    })
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            wav = resp.read()
    except urllib.error.HTTPError as e:
        raise RelayError(502, "speech_http_%d" % e.code, e.read().decode("utf-8", "replace")[:200])
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RelayError(504, "speech_unreachable", str(e)[:200])
    if len(wav) < 44 or wav[:4] != b"RIFF":
        raise RelayError(502, "speech_bad_wav")
    log("speech ok id=%s voice=%s wav=%d latency=%.2fs" % (request_id, voice, len(wav), time.time() - t0))
    return base64.b64encode(wav).decode("ascii"), voice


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
            speech, emotion, motor, servo = call_foundry(query, context, max_chars, request_id)
            audio_b64, voice = synth_speech(speech, request_id)
            payload = {
                "speech_text": speech,
                "emotion": emotion,
                "motor_action": motor,
                "servo_action": servo,
                "audio_wav_base64": audio_b64,
                "audio_voice": voice,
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
