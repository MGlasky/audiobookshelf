"""Deposit shim tests: message → markdown rendering, voice-note edge cases."""

from __future__ import annotations

import datetime as dt

import pytest
import yaml

from deposit_shim.render import UnsupportedUpdate, render_update

RECEIVED = dt.datetime(2026, 12, 6, 15, 30, 0, tzinfo=dt.timezone.utc)


def text_update(text="Remember to check the pricing", **overrides):
    message = {
        "message_id": 1,
        "date": 1796571000,  # 2026-12-06 ~14:10 UTC
        "chat": {"id": 4242},
        "from": {"id": 7, "first_name": "Mike", "username": "mkglasky"},
    }
    if text is not None:
        message["text"] = text
    message.update(overrides)
    return {"update_id": 100, "message": message}


def voice_update(mime="audio/ogg", duration=65, **overrides):
    message = {
        "message_id": 2,
        "date": 1796571000,
        "chat": {"id": 4242},
        "from": {"id": 7, "first_name": "Mike"},
        "voice": {"file_id": "tgfile123", "duration": duration, "mime_type": mime},
    }
    message.update(overrides)
    return {"update_id": 101, "message": message}


def parse(md: str) -> dict:
    parts = md.split("---", 2)
    assert len(parts) == 3, "must have front matter block"
    return yaml.safe_load(parts[1])


class TestTextMessage:
    def test_renders_canonical_contract(self):
        filename, md = render_update(text_update(), received_at=RECEIVED)
        meta = parse(md)
        assert meta["source"] == "telegram"
        # render_transcript emits an ISO string; the registrar's parser reads
        # it back as a datetime — assert the string form here.
        assert str(meta["captured_at"]).startswith("2026-12-06T")
        assert "+00:00" in str(meta["captured_at"])
        assert meta["title"] == "Remember to check the pricing"
        assert meta["speakers"] == ["Mike"]
        assert "pricing" in md.split("---", 2)[2]

    def test_filename_is_timestamped_and_slugged(self):
        filename, _ = render_update(text_update(), received_at=RECEIVED)
        assert filename == "20261206-153000-remember-to-check-the-pricing.md"

    def test_multiline_message_titles_from_first_line(self):
        filename, md = render_update(
            text_update("First line is the title\nsecond line detail"),
            received_at=RECEIVED)
        assert parse(md)["title"] == "First line is the title"
        assert "second line detail" in md

    def test_caption_on_media_message(self):
        update = text_update(text=None, caption="caption text", photo=[{"file_id": "p"}])
        _, md = render_update(update, received_at=RECEIVED)
        assert parse(md)["title"] == "caption text"


class TestVoiceNotes:
    def test_voice_note_deposits_placeholder_not_transcription(self):
        # Deferred-engine case: the shim must NOT transcribe (art_9sEl232w).
        filename, md = render_update(voice_update(), received_at=RECEIVED)
        meta = parse(md)
        assert meta["source"] == "telegram"
        assert meta["transcription"] == "pending"
        assert meta["telegram_file_id"] == "tgfile123"
        assert meta["duration"] == "00:01:05"
        assert "pending" in md.lower()

    def test_voice_note_opus_mime(self):
        _, md = render_update(voice_update(mime="audio/opus"), received_at=RECEIVED)
        assert parse(md)["transcription"] == "pending"

    def test_voice_note_zero_duration(self):
        _, md = render_update(voice_update(duration=0), received_at=RECEIVED)
        assert parse(md)["duration"] == "00:00:00"

    def test_voice_note_missing_duration(self):
        update = voice_update()
        del update["message"]["voice"]["duration"]
        _, md = render_update(update, received_at=RECEIVED)
        assert "duration" not in parse(md)

    def test_unsupported_voice_mime_rejected(self):
        with pytest.raises(UnsupportedUpdate, match="mime"):
            render_update(voice_update(mime="audio/mpeg"), received_at=RECEIVED)


class TestUnsupported:
    def test_sticker_rejected(self):
        update = text_update(text=None, sticker={"file_id": "s", "emoji": "🎉"})
        with pytest.raises(UnsupportedUpdate):
            render_update(update, received_at=RECEIVED)

    def test_no_message_rejected(self):
        with pytest.raises(UnsupportedUpdate, match="no message"):
            render_update({"update_id": 102}, received_at=RECEIVED)

    def test_edited_message_accepted(self):
        update = text_update()
        update["edited_message"] = update.pop("message")
        _, md = render_update(update, received_at=RECEIVED)
        assert parse(md)["source"] == "telegram"


class TestContractRoundtrip:
    def test_output_parses_with_registrar(self):
        # The shim's output must satisfy the registrar's parser — one contract,
        # both ends (V4 → V3 flow).
        from registrar.frontmatter import parse_transcript

        _, md = render_update(voice_update(), received_at=RECEIVED)
        t = parse_transcript(md)
        assert t.source == "telegram"
        assert t.metadata["transcription"] == "pending"
