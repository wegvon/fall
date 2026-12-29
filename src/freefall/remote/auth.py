"""The iPhone remote's token and its network rule.

The remote port is meant to sit behind `tailscale serve --bg
http://127.0.0.1:8766`, so it binds loopback and every request proves the
token this module owns. Nothing here ever prints or logs the token itself.
"""

from __future__ import annotations

import hmac
import os
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from ..config import _is_loopback

TOKEN_ENV = "FREEFALL_REMOTE_TOKEN"
ALLOW_REMOTE_ENV = "FREEFALL_ALLOW_REMOTE_HTTP"
TOKEN_FILE = "remote.token"
MIN_TOKEN_CHARS = 32

# iOS Safari cannot set Authorization on new WebSocket(): the socket may also
# prove the token in its first message, inside this window.
WS_AUTH_S = 5.0


def token_path() -> Path:
    return Path.home() / ".freefall" / TOKEN_FILE


def valid_token(token) -> bool:
    """32+ printable ASCII characters, no spaces (the MCP server's rule)."""
    return (
        isinstance(token, str)
        and len(token) >= MIN_TOKEN_CHARS
        and token.isascii()
        and token.isprintable()
        and " " not in token
    )


def resolve_token() -> str:
    """FREEFALL_REMOTE_TOKEN, else the generated token kept in ~/.freefall/remote.token."""
    env = os.environ.get(TOKEN_ENV, "")
    if env:
        if not valid_token(env):
            raise ValueError(f"{TOKEN_ENV} must be {MIN_TOKEN_CHARS}+ printable ASCII characters, no spaces")
        return env
    path = token_path()
    try:
        kept = path.read_text(encoding="ascii").strip()
    except (FileNotFoundError, NotADirectoryError, UnicodeDecodeError):
        kept = ""
    if valid_token(kept):
        os.chmod(path, 0o600)  # a file made by hand or restored may be readable by others
        return kept
    token = secrets.token_hex(32)  # 64 hex characters
    _write_private(path, token)
    return token


def _write_private(path: Path, text: str) -> None:
    """Atomically, mode 0600: a half-written token file would be unreadable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".remote-token-")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(text + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def check_host(host: str | None) -> str | None:
    """Refuse to bind the remote outside loopback unless the user opted in
    (FREEFALL_ALLOW_REMOTE_HTTP=1) and set a token in the environment.
    Returns a warning naming the address, or None on loopback."""
    if _is_loopback(host):
        return None
    if os.environ.get(ALLOW_REMOTE_ENV) != "1":
        raise ValueError(
            f"refusing to serve the iPhone remote on {host!r}: it binds 127.0.0.1 by default. "
            f"Reach it with `tailscale serve --bg http://127.0.0.1:8766`, or set {ALLOW_REMOTE_ENV}=1 "
            f"and {TOKEN_ENV} on a network you trust"
        )
    if not valid_token(os.environ.get(TOKEN_ENV)):
        # The generated file token is for loopback; an exposed port needs one
        # the user set on purpose.
        raise ValueError(
            f"refusing to serve the iPhone remote on {host!r} with {ALLOW_REMOTE_ENV}=1: "
            f"set {TOKEN_ENV} to {MIN_TOKEN_CHARS}+ printable ASCII characters, no spaces"
        )
    return f"{ALLOW_REMOTE_ENV}=1: the iPhone remote listens on {host}, not loopback"


def bearer_ok(header: str | None, token: str) -> bool:
    """Exactly one `Authorization: Bearer <token>`, in constant time."""
    if not isinstance(header, str):
        return False
    expected = ("Bearer " + token).encode()
    return hmac.compare_digest(header.encode(), expected)


def token_ok(presented, token: str) -> bool:
    """The token from a WebSocket's first message, in constant time."""
    if not isinstance(presented, str):
        return False
    return hmac.compare_digest(presented.encode(), token.encode())


def origin_ok(origin: str | None) -> bool:
    """Apple Shortcuts and curl send no Origin; a browser on the tailnet or on
    this Mac sends one of these. Anything else is refused."""
    if not origin:
        return True
    try:
        url = urlparse(origin)
    except ValueError:
        return False
    if url.scheme not in ("http", "https"):
        return False
    host = (url.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    return url.scheme == "https" and (host == "ts.net" or host.endswith(".ts.net"))
