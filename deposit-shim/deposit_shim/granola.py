"""Granola webhook verification, rendering, and note enrichment.

Webhook half: Granola signs every delivery per the Standard Webhooks
specification — an HMAC-SHA256 over ``{webhook-id}.{webhook-timestamp}.
{raw body}``, keyed with the base64-decoded part of the endpoint's
``whsec_`` signing secret (docs.granola.ai/webhooks, verified 2026-12-06).
Granola does not support custom auth headers, so signature verification IS
the auth mechanism — same fail-closed discipline as the Telegram
secret-token gate.

Payloads carry no note content — only event_id, event_type, note_id and
occurred_at. The deposit is therefore a two-stage capture:

1. stub — the handler writes a metadata stub immediately (the webhook must
   answer within 15 s; fetching inline risks the deadline and a retry storm).
2. fill — for ``note.generated`` events, when GRANOLA_API_KEY is configured,
   a background task fetches the full note (title, summary, private notes,
   transcript) from ``GET /v1/notes/{note_id}?include=transcript`` with the
   ``grn_`` Bearer API key (docs.granola.ai, verified 2026-12-07) and
   overwrites the same file in place via ``SSHWatcher.update_file``. The
   registrar's next poll re-registers the new content hash and re-embeds it.
   A failed fetch leaves the stub — nothing is lost, and the backfill script
   (backfill_granola.py) retries on demand.

Deduplication: only ``note.generated`` triggers a fetch. ``note.access_granted``
events for a note that was already generated would deposit byte-identical
content under a different event_id, so they keep their stubs (the backfill
script rewrites those into pointers to the generated file).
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
import os
import secrets
import time

import aiohttp
from aiohttp import web

from registrar.frontmatter import render_transcript

from .render import UnsupportedUpdate

log = logging.getLogger("deposit-shim.granola")

SIGNATURE_TOLERANCE_SECONDS = 300  # Standard Webhooks replay window
GRANOLA_API_BASE = "https://public-api.granola.ai/v1"
FETCH_TIMEOUT_SECONDS = 20


def verify_signature(
    signing_secret: str | None,
    webhook_id: str | None,
    timestamp: str | None,
    signature_header: str | None,
    raw_body: bytes,
    *,
    tolerance_seconds: int = SIGNATURE_TOLERANCE_SECONDS,
    now: float | None = None,
) -> bool:
    """Standard Webhooks v1 signature check: constant-time, replay-limited.

    Returns True only when a v1 signature in the header matches the HMAC over
    ``{webhook-id}.{webhook-timestamp}.{raw body}`` keyed with the decoded
    ``whsec_`` secret, and the timestamp is within the tolerance window.
    """
    if not (signing_secret and webhook_id and timestamp and signature_header):
        return False
    if not signing_secret.startswith("whsec_"):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > tolerance_seconds:
        return False
    try:
        key = base64.b64decode(signing_secret[len("whsec_"):], validate=True)
    except (binascii.Error, ValueError):
        return False
    if not key:
        return False
    signed_content = f"{webhook_id}.{timestamp}.".encode() + raw_body
    expected = base64.b64encode(
        hmac.new(key, signed_content, hashlib.sha256).digest()
    ).decode()
    matched = False
    for versioned in signature_header.split(" "):
        version, _, provided = versioned.partition(",")
        if version == "v1" and provided and secrets.compare_digest(provided, expected):
            matched = True
    return matched


def _parse_occurred_at(value: object, fallback: dt.datetime) -> dt.datetime:
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return fallback


STUB_BODY_TEMPLATE = (
    "Granola webhook capture stub — the webhook payload carries no note "
    "content. This stub registers event {event_type} for note {note_id} in "
    "the canonical home; full content fills this file in place when the "
    "Granola API fetch succeeds (see backfill_granola.py if it did not)."
)


def render_granola_event(
    event: dict, *, received_at: dt.datetime | None = None
) -> tuple[str, str]:
    """Render a Granola webhook event into (filename, markdown).

    The filename embeds the event_id, so a Granola retry of the same delivery
    lands on an existing file and the shim's no-overwrite rule makes the
    deposit idempotent. Raises UnsupportedUpdate for events that are not a
    new capture (note.edited carries no new note — it is a summary change).
    """
    received = received_at or dt.datetime.now(dt.timezone.utc)
    event_type = event.get("event_type")
    note_id = event.get("note_id")
    event_id = event.get("event_id")

    if not note_id or not isinstance(note_id, str) or not note_id.startswith("not_"):
        raise UnsupportedUpdate("malformed granola event: missing note_id")
    if not event_id or not isinstance(event_id, str):
        raise UnsupportedUpdate("malformed granola event: missing event_id")
    if event_type == "note.edited":
        raise UnsupportedUpdate("note.edited is a summary change, not a new capture")
    if event_type not in ("note.generated", "note.access_granted"):
        raise UnsupportedUpdate(f"unsupported granola event type: {event_type!r}")

    captured = _parse_occurred_at(event.get("occurred_at"), fallback=received)
    filename = f"granola-{note_id}-{event_id}.md"
    body = STUB_BODY_TEMPLATE.format(event_type=event_type, note_id=note_id)
    markdown = render_transcript(
        "granola",
        captured,
        f"Granola note {note_id}",
        body,
        granola_note_id=note_id,
        granola_event_id=event_id,
        granola_event_type=event_type,
        granola_fetch="stub",
    )
    return filename, markdown


class GranolaFetchError(RuntimeError):
    """The Granola API fetch failed — the stub stays and the backfill retries."""


async def fetch_granola_note(
    note_id: str, api_key: str, *, timeout: float = FETCH_TIMEOUT_SECONDS
) -> dict:
    """GET /v1/notes/{note_id}?include=transcript with the grn_ Bearer key."""
    url = f"{GRANOLA_API_BASE}/notes/{note_id}"
    headers = {"Authorization": f"Bearer {api_key}"}
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
        async with session.get(url, params={"include": "transcript"}, headers=headers) as resp:
            if resp.status != 200:
                text = (await resp.text())[:200]
                raise GranolaFetchError(f"granola api {resp.status} for {note_id}: {text}")
            note = await resp.json()
    if not isinstance(note, dict) or note.get("id") != note_id:
        raise GranolaFetchError(f"granola api returned unexpected shape for {note_id}")
    return note


def _fmt_ts(iso: str | None) -> str:
    """HH:MM:SS timestamp from an ISO instant, for transcript line prefixes."""
    if not isinstance(iso, str):
        return "--:--:--"
    try:
        parsed = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "--:--:--"
    return parsed.strftime("%H:%M:%S")


def _fmt_duration(first: dt.datetime | None, last: dt.datetime | None) -> str | None:
    if first is None or last is None or last <= first:
        return None
    total = int((last - first).total_seconds())
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _parse_instant(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _transcript_lines(segments: list) -> tuple[list[str], dt.datetime | None, dt.datetime | None]:
    """Render transcript segments to markdown lines; return span endpoints."""
    lines: list[str] = []
    first = last = None
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = seg.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        start = _parse_instant(seg.get("start_time"))
        end = _parse_instant(seg.get("end_time"))
        if first is None or (start and start < first):
            first = start if first is None else min(first, start)
        if last is None or (end and end > last):
            last = end if last is None else max(last, end)
        speaker = seg.get("speaker")
        attribution = ""
        if isinstance(speaker, dict):
            attribution = speaker.get("attribution") or ""
            if attribution == "me":
                attribution = ""  # the note owner — no prefix noise
        prefix = f"`{_fmt_ts(seg.get('start_time'))}`"
        line = f"{prefix} {f'**{attribution}**: ' if attribution else ''}{text.strip()}"
        lines.append(line)
    return lines, first, last


def render_granola_note_full(
    note: dict,
    *,
    event_type: str,
    event_id: str,
    captured: dt.datetime,
) -> str:
    """Render a fetched Granola note into the canonical transcript contract.

    Sections: AI summary (summary_markdown), private notes
    (private_notes_markdown), transcript. Everything is optional except
    something must exist — an empty note keeps its stub instead.
    """
    note_id = note["id"]
    title = note.get("title") or f"Granola note {note_id}"

    attendees = [
        a.get("name") or a.get("email") or "unknown"
        for a in (note.get("attendees") or [])
        if isinstance(a, dict)
    ]

    transcript_segs = note.get("transcript") or []
    lines, first, last = _transcript_lines(transcript_segs if isinstance(transcript_segs, list) else [])

    summary = note.get("summary_markdown") or note.get("summary_text")
    private = note.get("private_notes_markdown") or note.get("private_notes_text")

    sections: list[str] = []
    if summary and str(summary).strip():
        sections.append("## AI summary\n\n" + str(summary).strip())
    if private and str(private).strip():
        sections.append("## Private notes\n\n" + str(private).strip())
    if lines:
        sections.append("## Transcript\n\n" + "\n\n".join(lines))
    if not sections:
        raise GranolaFetchError(
            f"note {note_id} fetched but carries no summary, private notes, or transcript"
        )

    extra: dict = {
        "granola_note_id": note_id,
        "granola_event_id": event_id,
        "granola_event_type": event_type,
        "granola_fetch": "api",
        "granola_updated_at": note.get("updated_at"),
    }
    if note.get("web_url"):
        extra["granola_note_url"] = note["web_url"]

    return render_transcript(
        "granola",
        captured,
        title,
        "\n\n".join(sections),
        duration=_fmt_duration(first, last),
        speakers=attendees or None,
        **extra,
    )


def render_granola_pointer(
    stub_meta: dict,
    captured: dt.datetime,
    filled_filename: str,
) -> str:
    """Rewrite an access_granted stub as a pointer to the filled sibling.

    The generated event's file carries the full note content; identical
    content under a second event_id would duplicate it in the knowledge
    base. The pointer keeps the event registered and states where the
    content lives.
    """
    note_id = stub_meta["granola_note_id"]
    return render_transcript(
        "granola",
        captured,
        stub_meta.get("title") or f"Granola note {note_id}",
        (
            f"Access-granted event for Granola note {note_id} — its full "
            f"content is in `{filled_filename}` (the note.generated deposit). "
            "This file registers the event only; filling it would duplicate "
            "the content in the knowledge base."
        ),
        granola_note_id=note_id,
        granola_event_id=stub_meta["granola_event_id"],
        granola_event_type=stub_meta["granola_event_type"],
        granola_fetch="pointer",
        granola_merged_to=filled_filename,
    )


async def fill_granola_deposit(
    watcher, api_key: str, event: dict, captured: dt.datetime, filename: str
) -> None:
    """Background task: fetch the note and overwrite the stub in place.

    Failure is logged, never raised — the webhook already answered, the stub
    remains as the capture record, and the backfill script retries on demand.
    """
    note_id = event.get("note_id", "?")
    path = f"{watcher.root}/{filename}"
    try:
        note = await fetch_granola_note(note_id, api_key)
        markdown = render_granola_note_full(
            note,
            event_type=event.get("event_type", "note.generated"),
            event_id=event.get("event_id", ""),
            captured=captured,
        )
        await asyncio.to_thread(
            watcher.update_file, path, markdown.encode("utf-8")
        )
        log.info("granola note %s filled into %s", note_id, filename)
    except GranolaFetchError as exc:
        log.warning("granola fill left stub %s: %s", filename, exc)
    except Exception:
        log.exception("granola fill failed for %s (stub remains)", filename)


def make_granola_handler(watcher, granola_secret: str, granola_api_key: str | None = None):
    """Build the /granola/webhook handler. Fail-closed: bad/missing
    signatures get 401, malformed JSON 400, non-capture events 200-ignored."""

    async def handle(request: web.Request) -> web.Response:
        raw = await request.read()
        if not verify_signature(
            granola_secret,
            request.headers.get("webhook-id"),
            request.headers.get("webhook-timestamp"),
            request.headers.get("webhook-signature"),
            raw,
        ):
            return web.Response(status=401, text="bad signature")
        try:
            event = json.loads(raw)
        except Exception:
            return web.Response(status=400, text="invalid json")
        if not isinstance(event, dict):
            return web.Response(status=400, text="invalid json")

        try:
            filename, markdown = render_granola_event(event)
        except UnsupportedUpdate as exc:
            # Granola retries non-2xx forever; acknowledge and skip.
            log.info("ignoring granola event: %s", exc)
            return web.Response(status=200, text="ignored")

        try:
            watcher.write_file(f"{watcher.root}/{filename}", markdown.encode("utf-8"))
        except FileExistsError:
            log.info("duplicate granola deposit ignored: %s", filename)
            return web.Response(status=200, text="duplicate")
        except Exception:
            log.exception("granola deposit failed for %s", filename)
            return web.Response(status=500, text="deposit failed")

        log.info("deposited %s", filename)

        # Enrichment: only note.generated carries new note content. The
        # webhook answers immediately; the fill runs in the background and
        # overwrites the stub in place (registrar re-registers the new hash).
        if granola_api_key and event.get("event_type") == "note.generated":
            captured = _parse_occurred_at(
                event.get("occurred_at"), fallback=dt.datetime.now(dt.timezone.utc)
            )
            asyncio.create_task(
                fill_granola_deposit(watcher, granola_api_key, event, captured, filename)
            )

        return web.Response(status=200, text="deposited")

    return handle


def register_granola_route(
    app: web.Application, watcher, granola_secret: str | None, granola_api_key: str | None = None
) -> bool:
    """Register /granola/webhook only when a signing secret is configured.

    The route fails closed from birth: no secret means no route, and the
    Telegram listener is unaffected (the shim serves both sources). The API
    key is optional — without it the shim deposits stubs, as before.
    """
    if not granola_secret:
        return False
    if not granola_api_key:
        log.info("GRANOLA_API_KEY not set — granola captures deposit stubs only")
    app.router.add_post(
        os.environ.get("GRANOLA_WEBHOOK_PATH", "/granola/webhook"),
        make_granola_handler(watcher, granola_secret, granola_api_key),
    )
    return True
