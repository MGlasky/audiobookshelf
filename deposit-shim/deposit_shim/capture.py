"""Apple capture route: bearer-gated /capture endpoint (OD-14 Wave 1).

One POST route serving three capture types from iPhone/Mac shortcuts:

- ``thought``        — HMAC-sign the intake body (hex, ``X-Obvious-Signature``,
                       raw body, keyed with OBVIOUS_INTAKE_WEBHOOK_SECRET) and
                       forward to the durable-work intake (OBVIOUS_INTAKE_URL),
                       per art_bX8JTCBA Addendum 3. The stale Bearer-token shape
                       in ``hermes/durable-work-webhook.json`` is NOT used.
- ``transcript``     — render canonical markdown via
                       ``registrar.frontmatter.render_transcript`` and write it
                       into the watched root as ``{stamp}-{key}-{slug}.md``.
- ``audio-fallback`` — park undecodable audio in a sibling of the watched root
                       (invisible to the registrar by construction: the
                       registrar lists only ``*.md`` at depth 1 of the root).

Fail-closed: the route registers only when CAPTURE_BEARER_TOKEN is configured;
missing or wrong bearer → 401, malformed JSON/payload → 400, and an
idempotency-key repeat → 200 ``{"status":"duplicate"}``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass

import aiohttp
from aiohttp import web

from registrar.frontmatter import render_transcript

log = logging.getLogger("deposit-shim.capture")

CAPTURE_TYPES = ("thought", "transcript", "audio-fallback")
CAPTURE_SOURCES = ("siri", "siri-voice-memo")
DEFAULT_AUDIO_INBOX = "/data/transcripts-audio-inbox"
FORWARD_TIMEOUT_SECONDS = 15
# Bound on the in-process dedupe set: one entry per accepted capture, so this
# is orders of magnitude above any real day's traffic.
SEEN_LIMIT = 4096


@dataclass(frozen=True)
class CaptureConfig:
    token: str
    intake_url: str | None = None
    intake_secret: str | None = None
    audio_dir: str = DEFAULT_AUDIO_INBOX


class RecentKeys:
    """Bounded in-process idempotency memory (insertion-ordered, FIFO evict)."""

    def __init__(self, limit: int = SEEN_LIMIT) -> None:
        self._limit = limit
        self._keys: dict[str, None] = {}

    def seen_before(self, key: str) -> bool:
        return key in self._keys

    def mark(self, key: str) -> None:
        self._keys[key] = None
        while len(self._keys) > self._limit:
            oldest = next(iter(self._keys))
            del self._keys[oldest]


def sign_intake_body(secret: str, raw_body: bytes) -> str:
    """Hex HMAC-SHA256 of the raw body — the X-Obvious-Signature value."""
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _first_line(text: str, fallback: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else fallback
    return line[:80]


def build_intake_body(capture_body: dict, *, created_at: str) -> bytes:
    """Wrap a thought capture in the durable-work intake payload contract
    (art_bX8JTCBA): source/type/idempotency_key/created_at/payload. The signer
    hashes exactly these bytes."""
    text = capture_body.get("text", "")
    if not isinstance(text, str):
        text = ""
    outer = {
        "source": "siri-capture",
        "type": "thought",
        "idempotency_key": capture_body["idempotency_key"],
        "created_at": created_at,
        "payload": {
            "title": _first_line(text, "Apple capture"),
            "text": text,
            "captured_at": capture_body.get("captured_at") or created_at,
            "capture_route": "shim-/capture",
        },
    }
    return json.dumps(outer, separators=(",", ":")).encode("utf-8")


async def forward_thought(
    intake_url: str, intake_secret: str, intake_body: bytes
) -> int:
    """POST the signed body to the durable-work intake; return its HTTP status."""
    headers = {
        "Content-Type": "application/json",
        "X-Obvious-Signature": sign_intake_body(intake_secret, intake_body),
    }
    timeout = aiohttp.ClientTimeout(total=FORWARD_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(intake_url, data=intake_body, headers=headers) as resp:
            return resp.status


def slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "capture"


def validate_capture_body(body: dict) -> str | None:
    """Return an error message for a malformed capture payload, else None."""
    ctype = body.get("type")
    if ctype not in CAPTURE_TYPES:
        return f"unsupported type: {ctype!r}"
    key = body.get("idempotency_key")
    if not isinstance(key, str) or not key.strip():
        return "missing idempotency_key"
    if ctype == "thought" and not isinstance(body.get("text"), str):
        return "thought requires text"
    if ctype == "transcript":
        if not isinstance(body.get("text"), str) or not body.get("text", "").strip():
            return "transcript requires text"
        source = body.get("source", "siri")
        if source not in CAPTURE_SOURCES:
            return f"unsupported source: {source!r}"
    if ctype == "audio-fallback" and not isinstance(body.get("audio_base64"), str):
        return "audio-fallback requires audio_base64"
    return None


def parse_captured_at(body: dict, *, fallback: dt.datetime) -> dt.datetime:
    """ISO captured_at from the payload (must be tz-aware), else now (UTC)."""
    value = body.get("captured_at")
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return fallback


def render_capture_transcript(
    body: dict, *, captured_at: dt.datetime, idempotency_key: str
) -> tuple[str, str]:
    """Render a transcript capture into (filename, canonical markdown)."""
    source = body.get("source", "siri")
    text = body.get("text", "").strip()
    title = body.get("title") or _first_line(text, "Siri capture")
    extra: dict = {"capture_route": "shim-/capture", "idempotency_key": idempotency_key}
    duration = body.get("duration")
    if isinstance(duration, str) and duration:
        extra["duration"] = duration
    markdown = render_transcript(
        source=source,
        captured_at=captured_at,
        title=title,
        body=text,
        **extra,
    )
    stamp = captured_at.strftime("%Y%m%d-%H%M%S")
    filename = f"{stamp}-{idempotency_key}-{slugify(title)}.md"
    return filename, markdown


def audio_filename(body: dict, *, captured_at: dt.datetime, idempotency_key: str) -> str:
    stamp = captured_at.strftime("%Y%m%d-%H%M%S")
    name = body.get("filename")
    ext = ".bin"
    if isinstance(name, str) and name:
        suffix = re.sub(r"[^A-Za-z0-9.]", "", name.rsplit(".", 1)[-1] if "." in name else "")
        if suffix and len(suffix) <= 8:
            ext = f".{suffix.lower()}"
    return f"{stamp}-{idempotency_key}-audio{ext}"


def make_capture_handler(watcher, config: CaptureConfig):
    """Build the /capture handler. Fail-closed: bad/missing bearer → 401,
    malformed payload → 400, idempotency-key repeat → 200 duplicate."""

    seen = RecentKeys()

    async def handle(request: web.Request) -> web.Response:
        supplied = request.headers.get("Authorization", "")
        token = supplied[len("Bearer "):] if supplied.startswith("Bearer ") else ""
        if not token or not secrets.compare_digest(token, config.token):
            return web.Response(status=401, text="unauthorized")

        raw = await request.read()
        try:
            body = json.loads(raw)
        except Exception:
            return web.Response(status=400, text="invalid json")
        if not isinstance(body, dict):
            return web.Response(status=400, text="invalid json")
        error = validate_capture_body(body)
        if error:
            return web.Response(status=400, text=error)

        key = body["idempotency_key"]
        if seen.seen_before(key):
            log.info("duplicate capture ignored: %s", key)
            return web.json_response({"status": "duplicate"})

        now = dt.datetime.now(dt.timezone.utc)
        ctype = body["type"]

        if ctype == "thought":
            if not (config.intake_url and config.intake_secret):
                return web.Response(status=503, text="intake forwarding not configured")
            intake_body = build_intake_body(body, created_at=now.isoformat())
            try:
                status = await forward_thought(
                    config.intake_url, config.intake_secret, intake_body
                )
            except (aiohttp.ClientError, asyncio.TimeoutError):
                log.exception("intake forward failed for %s", key)
                return web.Response(status=502, text="intake forward failed")
            if status // 100 != 2:
                log.error("intake rejected capture %s: upstream %s", key, status)
                return web.Response(status=502, text="intake rejected")
            seen.mark(key)
            log.info("forwarded thought %s to intake", key)
            return web.json_response({"status": "forwarded"})

        if ctype == "transcript":
            captured_at = parse_captured_at(body, fallback=now)
            filename, markdown = render_capture_transcript(
                body, captured_at=captured_at, idempotency_key=key
            )
            try:
                watcher.write_file(
                    f"{watcher.root}/{filename}", markdown.encode("utf-8")
                )
            except FileExistsError:
                log.info("duplicate transcript deposit ignored: %s", filename)
                seen.mark(key)
                return web.json_response({"status": "duplicate"})
            except Exception:
                log.exception("transcript deposit failed for %s", filename)
                return web.Response(status=500, text="deposit failed")
            seen.mark(key)
            log.info("deposited transcript %s", filename)
            return web.json_response({"status": "deposited", "file": filename})

        # audio-fallback: park the audio outside the watched root.
        captured_at = parse_captured_at(body, fallback=now)
        try:
            audio = base64.b64decode(body["audio_base64"], validate=True)
        except (binascii.Error, ValueError):
            return web.Response(status=400, text="invalid audio_base64")
        if not audio:
            return web.Response(status=400, text="empty audio payload")
        filename = audio_filename(
            body, captured_at=captured_at, idempotency_key=key
        )
        try:
            watcher.write_file(f"{config.audio_dir}/{filename}", audio)
        except FileExistsError:
            log.info("duplicate audio deposit ignored: %s", filename)
            seen.mark(key)
            return web.json_response({"status": "duplicate"})
        except Exception:
            log.exception("audio parking failed for %s", filename)
            return web.Response(status=500, text="parking failed")
        seen.mark(key)
        log.info("parked audio %s", filename)
        return web.json_response({"status": "parked", "file": filename})

    return handle


def register_capture_route(
    app: web.Application,
    watcher,
    capture_token: str | None,
    *,
    intake_url: str | None = None,
    intake_secret: str | None = None,
    audio_dir: str = DEFAULT_AUDIO_INBOX,
) -> bool:
    """Register /capture only when a bearer token is configured.

    Fail-closed from birth: no token means no route, and the existing
    Telegram/Granola listeners are unaffected (same shape as
    register_granola_route).
    """
    if not capture_token:
        return False
    if not (intake_url and intake_secret):
        log.warning(
            "OBVIOUS_INTAKE_URL/OBVIOUS_INTAKE_WEBHOOK_SECRET not set — "
            "thought captures will be refused (transcripts/audio still deposit)"
        )
    config = CaptureConfig(
        token=capture_token,
        intake_url=intake_url,
        intake_secret=intake_secret,
        audio_dir=audio_dir,
    )
    app.router.add_post("/capture", make_capture_handler(watcher, config))
    return True
