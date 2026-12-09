# Deposit shim — OD-14 Wave 1 mirror

Mirror of the deposit-shim service deployed on Minas Morgul at
`~/second-brain/deposit-shim/` (run under tmux, env from
`~/second-brain/deposit-shim.env`, registrar importable via
`PYTHONPATH=~/second-brain/registrar`).

## Wave 1 changes (this branch)

- `deposit_shim/capture.py` (new) — bearer-gated `POST /capture` route:
  `thought` → HMAC-sign (hex, `X-Obvious-Signature`, raw body, key
  `OBVIOUS_INTAKE_WEBHOOK_SECRET`) and forward to `OBVIOUS_INTAKE_URL`
  (durable-work intake, art_bX8JTCBA Addendum 3 contract); `transcript` →
  canonical markdown via `registrar.frontmatter.render_transcript`, written to
  the watched root as `{stamp}-{idempotency_key}-{slug}.md`; `audio-fallback` →
  parked at `/data/transcripts-audio-inbox/` on Rivendell (outside the watched
  root, invisible to the registrar by construction). Fail-closed: the route
  registers only when `CAPTURE_BEARER_TOKEN` is set; constant-time
  `secrets.compare_digest`; 401 missing/wrong token; 400 malformed payload;
  200 `{"status":"duplicate"}` on idempotency-key repeat.
- `deposit_shim/service.py` (modified) — registers the capture route additively
  and serves it from a second listener (`CAPTURE_BIND`, default
  `127.0.0.1:9001`) that carries `/capture` only. The public Funnel keeps
  fronting the primary bind (9000), which never registers `/capture`.
- `tests/test_capture.py` (new) + `tests/conftest.py` (new) — the work-order
  unit tests: token compare, 401 paths, payload validation, idempotency dedupe,
  HMAC signer vector, and public/capture bind isolation. `conftest.py` stubs
  the registrar package only when it is not importable, so the suite runs both
  standalone and on the server.

Deployment note: the deployed shim publishes `/capture` on the tailnet IP
(`CAPTURE_BIND=100.124.100.55:9001`) until a root shell can add the
tailnet-only serve entry (`sudo tailscale serve --bg --https=8447
http://127.0.0.1:9001`, then set `CAPTURE_BIND=127.0.0.1:9001` and restart the
session). The default in code is already the serve-entry form.

## Running the tests

```bash
python -m pytest deposit-shim/tests/ -q
# on Minas Morgul, with the real registrar:
cd ~/second-brain/deposit-shim && PYTHONPATH=~/second-brain/registrar \
  ~/second-brain/venv/bin/python -m pytest tests/ -q
```

Known pre-existing failure: `tests/test_render.py::TestTextMessage::
test_filename_is_timestamped_and_slugged` expects the old Telegram filename
format; production filenames embed the update id
(`{stamp}-{update_id}-{slug}.md`), which the live code does. Unrelated to Wave
1 and left untouched.
