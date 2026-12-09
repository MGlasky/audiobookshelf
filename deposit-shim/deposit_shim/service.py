"""Deposit shim service: aiohttp webhook → render → SSH deposit.

Receives Telegram webhook updates, renders them to the canonical contract,
and writes each capture into the watched root over SSH. Binds localhost by
default; if Telegram's webhook must reach it across the tailnet, bind the
tailnet address (DEPOSIT_SHIM_BIND) — never a public interface.

OD-14 Wave 1: a bearer-gated /capture route serves Apple captures (thought /
transcript / audio-fallback). It runs on a second, tailnet-only listener
(CAPTURE_BIND, default 127.0.0.1:9001) — the public bind never registers it,
because the public Funnel fronts the primary bind and /capture must not be
publicly reachable.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import secrets

from aiohttp import web

from registrar.ssh_watcher import SSHWatcher

from .capture import register_capture_route
from .granola import register_granola_route
from .render import UnsupportedUpdate, render_update

log = logging.getLogger("deposit-shim")


def make_app(
    watcher: SSHWatcher,
    secret_token: str | None = None,
    granola_secret: str | None = None,
    granola_api_key: str | None = None,
    capture_token: str | None = None,
    capture_intake_url: str | None = None,
    capture_intake_secret: str | None = None,
) -> web.Application:
    # Fail closed: a listener without a configured secret must not serve.
    if not secret_token:
        raise RuntimeError(
            "TELEGRAM_WEBHOOK_SECRET is not set — refusing to start an "
            "unauthenticated webhook listener")

    async def handle(request: web.Request) -> web.Response:
        # Telegram sets this header on every webhook delivery when a
        # secret_token is registered. Constant-time compare: the shim sits
        # behind a public Funnel endpoint, so timing is observable.
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if supplied is None or not secrets.compare_digest(supplied, secret_token):
            return web.Response(status=401, text="bad secret token")
        try:
            update = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")

        try:
            filename, markdown = render_update(update)
        except UnsupportedUpdate as exc:
            # Not a capture — Telegram requires a 200 anyway or it retries
            # forever; log and acknowledge.
            log.info("ignoring update: %s", exc)
            return web.Response(status=200, text="ignored")

        # Idempotency at the deposit boundary: the timestamped filename makes
        # a Telegram retry of the same update land on an existing file, and
        # SSHWatcher.write_file refuses to overwrite.
        try:
            watcher.write_file(f"{watcher.root}/{filename}", markdown.encode("utf-8"))
        except FileExistsError:
            log.info("duplicate deposit ignored: %s", filename)
            return web.Response(status=200, text="duplicate")
        except Exception:
            log.exception("deposit failed for %s", filename)
            return web.Response(status=500, text="deposit failed")

        log.info("deposited %s", filename)
        return web.Response(status=200, text="deposited")

    app = web.Application()
    app.router.add_post(
        os.environ.get("TELEGRAM_WEBHOOK_PATH", "/telegram/webhook"), handle)
    # Granola route is additive: it registers only when its signing secret is
    # configured, and never affects the Telegram listener.
    register_granola_route(app, watcher, granola_secret, granola_api_key)
    # Capture route is additive the same way — but the caller decides which
    # bind gets it: pass capture_token only for the tailnet-only listener.
    if capture_token:
        register_capture_route(
            app, watcher, capture_token,
            intake_url=capture_intake_url, intake_secret=capture_intake_secret,
        )
    return app


def make_capture_app(
    watcher: SSHWatcher,
    capture_token: str | None,
    capture_intake_url: str | None = None,
    capture_intake_secret: str | None = None,
) -> web.Application:
    """The tailnet-only /capture listener — serves the capture route only."""
    app = web.Application()
    register_capture_route(
        app, watcher, capture_token,
        intake_url=capture_intake_url, intake_secret=capture_intake_secret,
    )
    return app


def capture_bind_from_env() -> tuple[str, int]:
    bind = os.environ.get("CAPTURE_BIND", "127.0.0.1:9001")
    host, port = bind.rsplit(":", 1)
    return host, int(port)


async def run() -> None:
    watcher = SSHWatcher(
        host=os.environ.get("DEPOSIT_SHIM_SSH_HOST", "rivendell"),
        user=os.environ.get("DEPOSIT_SHIM_SSH_USER", "michael"),
        root=os.environ["TRANSCRIPTS_ROOT"],
        port=int(os.environ.get("DEPOSIT_SHIM_SSH_PORT", "22")),
    )
    bind = os.environ.get("DEPOSIT_SHIM_BIND", "127.0.0.1:9000")
    host, port = bind.rsplit(":", 1)
    public_app = make_app(
        watcher,
        secret_token=os.environ.get("TELEGRAM_WEBHOOK_SECRET"),
        granola_secret=os.environ.get("GRANOLA_WEBHOOK_SECRET"),
        granola_api_key=os.environ.get("GRANOLA_API_KEY"),
        # No capture_token here: the public Funnel fronts this bind, and
        # /capture must never be publicly reachable (OD-14 guard).
    )
    runners: list[web.AppRunner] = []

    async def serve(app: web.Application, bind_host: str, bind_port: int) -> None:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, bind_host, bind_port)
        await site.start()
        runners.append(runner)
        log.info("listening on %s:%s", bind_host, bind_port)

    await serve(public_app, host, int(port))

    capture_token = os.environ.get("CAPTURE_BEARER_TOKEN")
    if capture_token:
        # Fail-closed: without CAPTURE_BEARER_TOKEN the second listener never
        # starts and the tailnet has no /capture route at all.
        capture_host, capture_port = capture_bind_from_env()
        capture_app = make_capture_app(
            watcher,
            capture_token,
            capture_intake_url=os.environ.get("OBVIOUS_INTAKE_URL"),
            capture_intake_secret=os.environ.get("OBVIOUS_INTAKE_WEBHOOK_SECRET"),
        )
        await serve(capture_app, capture_host, capture_port)
    else:
        log.info("CAPTURE_BEARER_TOKEN not set — /capture listener not started")

    await asyncio.Event().wait()


def main() -> None:
    logging.basicConfig(level=os.environ.get("DEPOSIT_SHIM_LOG_LEVEL", "INFO"))
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
