"""The iPhone remote (Track C): a token-guarded HTTP/WebSocket front for the
brain's active session, meant to sit behind `tailscale serve`.

Nothing here runs a command on its own: the bridge hands every line to the
session, so SafetyGate, redaction and the mode checks are the same as the
Mac app's.
"""

from __future__ import annotations

__all__ = ["auth", "bridge", "server"]
