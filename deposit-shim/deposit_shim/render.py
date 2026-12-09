"""Telegram update → canonical markdown rendering.

Handles the message shapes @glausky_bot actually receives (art_9ID9EXoG):
text messages, voice notes, and documents. Voice notes are the deferred-engine
case — the shim deposits a placeholder transcript, it never transcribes.
"""

from __future__ import annotations

import datetime as dt
import html
import re

from registrar.frontmatter import render_transcript

# Telegram voice-note mime types we accept (opus inside an ogg container).
VOICE_MIME_PREFIXES = ("audio/ogg", "audio/opus")


class UnsupportedUpdate(ValueError):
    """The update is not a capture we can deposit."""


def _slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "untitled"


def render_update(update: dict, *, received_at: dt.datetime | None = None) -> tuple[str, str]:
    """Render a Telegram update dict into (filename, markdown).

    Returns the deposit filename (timestamped, slugged) and the full canonical
    transcript file. Raises UnsupportedUpdate for anything that is not a
    text/voice/document capture.
    """
    received = received_at or dt.datetime.now(dt.timezone.utc)
    message = update.get("message") or update.get("edited_message")
    if message is None:
        raise UnsupportedUpdate("no message in update")

    msg_date = _parse_tg_date(message.get("date"), fallback=received)
    chat_id = message.get("chat", {}).get("id")
    from_user = message.get("from", {})
    sender = from_user.get("first_name") or from_user.get("username") or "unknown"

    text = message.get("text") or message.get("caption")
    voice = message.get("voice")
    document = message.get("document")

    extra: dict = {"telegram_chat_id": chat_id, "telegram_user_id": from_user.get("id")}

    if text:
        title = _first_line(text)
        body = text
        duration = None
    elif voice:
        mime = voice.get("mime_type", "")
        if not mime.startswith(VOICE_MIME_PREFIXES):
            raise UnsupportedUpdate(f"unsupported voice mime type: {mime!r}")
        # Deferred-engine case: deposit the placeholder, never transcribe here.
        title = "Voice note (pending transcription)"
        body = (
            "*Voice note deposited as placeholder — transcription engine is "
            "deferred (art_9sEl232w).*\n\n"
            f"- audio duration: {voice.get('duration', '?')}s\n"
            f"- mime type: {mime}\n\n"
            "The deferred faster-whisper engine fills this body when triggered."
        )
        duration = _fmt_duration(voice.get("duration"))
        extra["transcription"] = "pending"
        extra["telegram_file_id"] = voice["file_id"]
        extra["telegram_mime_type"] = mime
    elif document and (document.get("mime_type", "").startswith("text/")
                       or document.get("mime_type", "").endswith("markdown")):
        title = document.get("file_name", "Document capture")
        body = (
            f"*Document deposited: {document.get('file_name', 'unknown')}*\n\n"
            "Body text is not extracted by the shim; the file_id below retrieves "
            "the original via the Bot API if needed."
        )
        extra["transcription"] = "document"
        extra["telegram_file_id"] = document["file_id"]
        extra["telegram_mime_type"] = document.get("mime_type")
    else:
        raise UnsupportedUpdate("message has no text, voice, or text-document payload")

    markdown = render_transcript(
        source="telegram",
        captured_at=msg_date,
        title=title,
        body=body,
        duration=duration,
        speakers=[sender],
        **extra,
    )

    # Identity-bearing filename: the stamp comes from the message date (part
    # of the update, stable across Telegram retries) and the update_id makes
    # the name unique per update — a retried delivery lands on the existing
    # file and SSHWatcher's no-overwrite rule absorbs it.
    update_id = update.get("update_id")
    ident = f"-{update_id}" if update_id is not None else ""
    stamp = msg_date.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}{ident}-{_slugify(title)}.md", markdown


def _first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else "Capture"
    return html.unescape(line[:80])


def _fmt_duration(seconds) -> str | None:
    if not isinstance(seconds, int) or seconds < 0:
        return None
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _parse_tg_date(epoch, *, fallback: dt.datetime) -> dt.datetime:
    if isinstance(epoch, int):
        return dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc)
    return fallback
