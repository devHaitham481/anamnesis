"""The web UI's access key: required on every API and WebSocket request.

The host check and the missing CORS headers keep other websites out, but not other user
accounts on the same computer, which can reach 127.0.0.1 too. So the server always wants a key:
`ANAMNESIS_AUTH_TOKEN` if set, otherwise a random one kept in the data folder in a file only
this account can read. It stays the same across restarts, so a bookmarked link keeps working.
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

from anamnesis.config import Settings

TOKEN_FILE = "web-token"


def web_token(settings: Settings) -> str:
    """The key the web UI requires: the configured one, or this computer's stored one."""
    if settings.auth_token is not None:
        return settings.auth_token.get_secret_value()
    return _stored_token(settings.data_dir / TOKEN_FILE)


def _stored_token(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_EXCL: of two servers starting at once, exactly one writes the key.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            path.chmod(0o600)  # copied or restored with looser permissions
        token = path.read_text().strip()
        if token:
            return token
        path.unlink()  # empty: a crash between creating and writing it
        return _stored_token(path)
    token = secrets.token_urlsafe(24)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    return token


def browser_url(host: str, port: int, token: str) -> str:
    """The link to open: the key travels once in the query; the page then keeps it."""
    shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    if ":" in shown:
        shown = f"[{shown}]"
    return f"http://{shown}:{port}/?token={token}"
