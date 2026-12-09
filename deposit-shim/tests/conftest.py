"""Test bootstrap for the deposit-shim suite.

The shim imports ``registrar.frontmatter`` (canonical markdown rendering) and
``registrar.ssh_watcher`` (the SSH deposit path). The registrar package is
deployed at ~/second-brain/registrar on Minas Morgul — outside this repo — so
when it is not importable we install a faithful stub (same render_transcript
algorithm) purely to satisfy imports. Tests inject their own fakes for the
watcher; they never exercise the SSH path.
"""

from __future__ import annotations

import datetime as dt
import sys
import types

try:
    import registrar.frontmatter  # noqa: F401
    import registrar.ssh_watcher  # noqa: F401
except ImportError:  # repo mirror: the registrar package is not vendored here
    import yaml

    registrar = types.ModuleType("registrar")
    frontmatter = types.ModuleType("registrar.frontmatter")
    ssh_watcher = types.ModuleType("registrar.ssh_watcher")

    class FrontMatterError(ValueError):
        pass

    class SSHWatcher:  # import-time placeholder; tests fake the watcher
        def __init__(self, host, user, root, port=22):
            self.root = root

    def render_transcript(
        source: str,
        captured_at: dt.datetime,
        title: str,
        body: str,
        duration: str | None = None,
        speakers: list[str] | None = None,
        **extra,
    ) -> str:
        if captured_at.tzinfo is None:
            raise FrontMatterError("captured_at must carry a timezone offset")
        meta: dict = {
            "source": source,
            "captured_at": captured_at.isoformat(),
            "title": title,
        }
        if duration is not None:
            meta["duration"] = duration
        if speakers:
            meta["speakers"] = list(speakers)
        meta.update(extra)
        front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
        return f"---\n{front}\n---\n\n{body.rstrip()}\n"

    frontmatter.FrontMatterError = FrontMatterError
    frontmatter.render_transcript = render_transcript
    ssh_watcher.SSHWatcher = SSHWatcher

    registrar.frontmatter = frontmatter
    registrar.ssh_watcher = ssh_watcher
    sys.modules.setdefault("registrar", registrar)
    sys.modules["registrar.frontmatter"] = frontmatter
    sys.modules["registrar.ssh_watcher"] = ssh_watcher
