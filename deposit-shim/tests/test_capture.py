"""OD-14 Wave 1 unit tests: the /capture route.

Covers the work-order test list: bearer token compare, 401 paths, payload
validation, idempotency dedupe, and the HMAC signer vector.

The shim's registrar dependency (``registrar.frontmatter``/``registrar.ssh_watcher``)
lives outside this repo (deployed at ~/second-brain/registrar on Minas Morgul);
conftest stubs it when it is not importable so the suite runs standalone.
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from deposit_shim.capture import (
    sign_intake_body,
    validate_capture_body,
)
from deposit_shim.service import make_app

TOKEN = "od14-capture-test-token"
INTAKE_SECRET = "od14-test-signing-secret"
# Fixed vector: hex HMAC-SHA256 of b'{"source":"siri-capture","type":"thought"}'
# keyed with INTAKE_SECRET — pins the signer against accidental algorithm drift.
HMAC_VECTOR = (
    "615db94419355a9458fd2419682f9002210b69ded33f49b9ec9139e9d20eaacd"
)


class FakeWatcher:
    """write_file-compatible stand-in for SSHWatcher (records deposits)."""

    def __init__(self, root: str = "/data/transcripts") -> None:
        self.root = root
        self.written: list[tuple[str, bytes]] = []

    def write_file(self, path: str, data: bytes) -> None:
        if any(existing == path for existing, _ in self.written):
            raise FileExistsError(f"refusing to overwrite existing file {path}")
        self.written.append((path, data))


def capture_app(watcher: FakeWatcher, **kwargs) -> web.Application:
    from deposit_shim.service import make_capture_app

    return make_capture_app(
        watcher,
        TOKEN,
        capture_intake_url=kwargs.get("intake_url"),
        capture_intake_secret=kwargs.get("intake_secret"),
    )


def run(coro):
    return asyncio.run(coro)


def post(client: TestClient, payload, auth=None):
    headers = {"Authorization": auth} if auth is not None else {}
    if isinstance(payload, (dict, list)):
        return client.post("/capture", json=payload, headers=headers)
    return client.post("/capture", data=payload, headers=headers)


def thought(key="key-thought-1", text="remember the thing"):
    return {
        "type": "thought",
        "idempotency_key": key,
        "text": text,
    }


# --- bearer token: 401 paths -------------------------------------------------


def test_missing_token_401():
    async def case():
        client = TestClient(TestServer(capture_app(FakeWatcher())))
        await client.start_server()
        try:
            resp = await post(client, thought())
            assert resp.status == 401
            resp = await post(client, thought(), auth="")
            assert resp.status == 401
        finally:
            await client.close()

    run(case())


def test_wrong_token_401():
    async def case():
        client = TestClient(TestServer(capture_app(FakeWatcher())))
        await client.start_server()
        try:
            resp = await post(client, thought(), auth="Bearer wrong-token")
            assert resp.status == 401
            # A non-Bearer Authorization header is also a missing token.
            resp = await post(client, thought(), auth="Basic dXNlcjpwYXNz")
            assert resp.status == 401
        finally:
            await client.close()

    run(case())


def test_correct_token_passes_auth():
    """The constant-time compare accepts the exact configured token."""
    async def case():
        watcher = FakeWatcher()
        client = TestClient(TestServer(capture_app(watcher)))
        await client.start_server()
        try:
            resp = await post(
                client, thought(), auth=f"Bearer {TOKEN}"
            )
            # No intake configured: auth passes, thought forwarding refuses.
            assert resp.status == 503
        finally:
            await client.close()

    run(case())


# --- payload validation: 400 paths -------------------------------------------


def test_invalid_json_400():
    async def case():
        client = TestClient(TestServer(capture_app(FakeWatcher())))
        await client.start_server()
        try:
            resp = await post(client, b"not json at all", auth=f"Bearer {TOKEN}")
            assert resp.status == 400
            resp = await post(client, b'["a","list"]', auth=f"Bearer {TOKEN}")
            assert resp.status == 400
        finally:
            await client.close()

    run(case())


def test_payload_validation_400():
    watcher = FakeWatcher()
    bad = [
        {"type": "post", "idempotency_key": "k"},        # unknown type
        {"type": "thought"},                             # missing idempotency_key
        {"type": "thought", "idempotency_key": " "},     # blank idempotency_key
        {"type": "thought", "idempotency_key": "k"},     # missing text
        {"type": "transcript", "idempotency_key": "k"},  # missing text
        {"type": "transcript", "idempotency_key": "k",
         "text": "x", "source": "mystery"},              # unsupported source
        {"type": "audio-fallback", "idempotency_key": "k"},  # missing audio
    ]

    async def case():
        client = TestClient(TestServer(capture_app(watcher)))
        await client.start_server()
        try:
            for payload in bad:
                resp = await post(client, payload, auth=f"Bearer {TOKEN}")
                assert resp.status == 400, payload
            assert not watcher.written
        finally:
            await client.close()

    run(case())


def test_validate_capture_body_accepts_all_types():
    assert validate_capture_body(thought()) is None
    assert validate_capture_body(
        {"type": "transcript", "idempotency_key": "k", "text": "body"}
    ) is None
    assert validate_capture_body(
        {"type": "transcript", "idempotency_key": "k", "text": "body",
         "source": "siri-voice-memo"}
    ) is None
    assert validate_capture_body(
        {"type": "audio-fallback", "idempotency_key": "k", "audio_base64": "aGk="}
    ) is None


# --- idempotency dedupe -------------------------------------------------------


def test_thought_idempotency_key_repeat_200_duplicate():
    async def case():
        forwarded = []

        async def intake(request):
            forwarded.append(await request.read())
            return web.json_response({"success": True})

        intake_app = web.Application()
        intake_app.router.add_post("/hook", intake)
        intake_server = TestServer(intake_app)
        await intake_server.start_server()

        watcher = FakeWatcher()
        client = TestClient(TestServer(capture_app(
            watcher, intake_url=f"http://127.0.0.1:{intake_server.port}/hook",
            intake_secret=INTAKE_SECRET)))
        await client.start_server()
        try:
            first = await post(client, thought(key="dup-1"), auth=f"Bearer {TOKEN}")
            assert first.status == 200
            assert (await first.json())["status"] == "forwarded"
            second = await post(client, thought(key="dup-1"), auth=f"Bearer {TOKEN}")
            assert second.status == 200
            assert (await second.json())["status"] == "duplicate"
            assert len(forwarded) == 1
        finally:
            await client.close()
            await intake_server.close()

    run(case())


def test_transcript_duplicate_deposit_200_duplicate():
    """The no-overwrite boundary: the same idempotency_key produces the same
    filename, the watcher refuses the rewrite, and the route answers 200
    duplicate (also survives handler restarts via the filename, not memory)."""

    async def case():
        watcher = FakeWatcher()
        client = TestClient(TestServer(capture_app(watcher)))
        await client.start_server()
        try:
            payload = {
                "type": "transcript",
                "idempotency_key": "dup-2",
                "text": "memo body",
                "captured_at": "2026-12-09T10:00:00+00:00",
            }
            first = await post(client, payload, auth=f"Bearer {TOKEN}")
            assert first.status == 200
            assert (await first.json())["status"] == "deposited"
            second = await post(client, payload, auth=f"Bearer {TOKEN}")
            assert second.status == 200
            assert (await second.json())["status"] == "duplicate"
            assert len(watcher.written) == 1
        finally:
            await client.close()

    run(case())


# --- transcript deposit -------------------------------------------------------


def test_transcript_deposit_filename_and_frontmatter():
    async def case():
        watcher = FakeWatcher()
        client = TestClient(TestServer(capture_app(watcher)))
        await client.start_server()
        try:
            resp = await post(
                client,
                {
                    "type": "transcript",
                    "idempotency_key": "abc123",
                    "text": "First line of the memo\nsecond line",
                    "captured_at": "2026-12-09T10:00:00+00:00",
                    "source": "siri-voice-memo",
                },
                auth=f"Bearer {TOKEN}",
            )
            assert resp.status == 200
            (path, data), = watcher.written
            assert path.startswith("/data/transcripts/")
            assert "20261209-100000-abc123-" in path
            assert path.endswith(".md")
            markdown = data.decode("utf-8")
            assert "source: siri-voice-memo" in markdown
            assert "captured_at:" in markdown
            assert "title:" in markdown
            assert "First line of the memo" in markdown
        finally:
            await client.close()

    run(case())


# --- audio-fallback parking ---------------------------------------------------


def test_audio_fallback_parks_outside_watched_root():
    async def case():
        watcher = FakeWatcher()
        client = TestClient(TestServer(capture_app(watcher)))
        await client.start_server()
        try:
            audio = base64.b64encode(b"OD14-fake-audio-bytes").decode()
            resp = await post(
                client,
                {"type": "audio-fallback", "idempotency_key": "aud1",
                 "audio_base64": audio, "filename": "memo.m4a"},
                auth=f"Bearer {TOKEN}",
            )
            assert resp.status == 200
            (path, data), = watcher.written
            assert path.startswith("/data/transcripts-audio-inbox/")
            assert path.endswith("-aud1-audio.m4a")
            assert data == b"OD14-fake-audio-bytes"
        finally:
            await client.close()

    run(case())


def test_audio_fallback_bad_base64_400():
    async def case():
        watcher = FakeWatcher()
        client = TestClient(TestServer(capture_app(watcher)))
        await client.start_server()
        try:
            resp = await post(
                client,
                {"type": "audio-fallback", "idempotency_key": "aud2",
                 "audio_base64": "!!!not-base64!!!"},
                auth=f"Bearer {TOKEN}",
            )
            assert resp.status == 400
            assert not watcher.written
        finally:
            await client.close()

    run(case())


# --- thought forwarding: signature and payload contract -----------------------


def test_thought_forward_signs_raw_body():
    """The forwarder HMACs the exact bytes it POSTs, with the contract header,
    and wraps the thought in the art_bX8JTCBA payload schema."""

    async def case():
        seen = {}

        async def intake(request):
            seen["sig"] = request.headers.get("X-Obvious-Signature")
            seen["body"] = await request.read()
            return web.json_response({"success": True})

        intake_app = web.Application()
        intake_app.router.add_post("/hook", intake)
        intake_server = TestServer(intake_app)
        await intake_server.start_server()

        client = TestClient(TestServer(capture_app(
            FakeWatcher(),
            intake_url=f"http://127.0.0.1:{intake_server.port}/hook",
            intake_secret=INTAKE_SECRET)))
        await client.start_server()
        try:
            resp = await post(client, thought(), auth=f"Bearer {TOKEN}")
            assert resp.status == 200
            assert (await resp.json())["status"] == "forwarded"
            expected = sign_intake_body(INTAKE_SECRET, seen["body"])
            assert seen["sig"] == expected
            forwarded = json.loads(seen["body"])
            assert forwarded["source"] == "siri-capture"
            assert forwarded["type"] == "thought"
            assert forwarded["idempotency_key"] == "key-thought-1"
            assert "created_at" in forwarded
            assert forwarded["payload"]["text"] == "remember the thing"
            assert "Authorization" not in json.dumps(forwarded)
        finally:
            await client.close()
            await intake_server.close()

    run(case())


def test_thought_intake_rejection_502():
    async def case():
        async def intake(request):
            return web.Response(status=404, text="nope")

        intake_app = web.Application()
        intake_app.router.add_post("/hook", intake)
        intake_server = TestServer(intake_app)
        await intake_server.start_server()

        client = TestClient(TestServer(capture_app(
            FakeWatcher(),
            intake_url=f"http://127.0.0.1:{intake_server.port}/hook",
            intake_secret=INTAKE_SECRET)))
        await client.start_server()
        try:
            resp = await post(client, thought(), auth=f"Bearer {TOKEN}")
            assert resp.status == 502
        finally:
            await client.close()
            await intake_server.close()

    run(case())


# --- HMAC signer vector -------------------------------------------------------


def test_hmac_signer_vector():
    assert (
        sign_intake_body(
            INTAKE_SECRET, b'{"source":"siri-capture","type":"thought"}'
        )
        == HMAC_VECTOR
    )


# --- fail-closed registration and bind isolation ------------------------------


def test_register_capture_route_fails_closed_without_token():
    from deposit_shim.capture import register_capture_route

    app = web.Application()
    assert register_capture_route(app, FakeWatcher(), None) is False
    assert register_capture_route(app, FakeWatcher(), "") is False
    assert not any(route.resource is not None for route in app.router.routes())


def test_public_bind_serves_no_capture_route():
    """make_app built without a capture token (the public Funnel bind) must
    not answer /capture; the capture-only bind does."""

    async def case():
        public_app = make_app(FakeWatcher(), secret_token="tg-secret")
        public_server = TestServer(public_app)
        await public_server.start_server()
        public_client = TestClient(public_server)
        try:
            resp = await public_client.post("/capture", json=thought())
            assert resp.status == 404  # route never registered publicly
        finally:
            await public_client.close()
            await public_server.close()

        capture_server = TestServer(capture_app(FakeWatcher()))
        await capture_server.start_server()
        capture_client = TestClient(capture_server)
        try:
            resp = await capture_client.post("/capture", json=thought())
            assert resp.status != 404  # route exists there (503: no intake)
        finally:
            await capture_client.close()
            await capture_server.close()

    run(case())
