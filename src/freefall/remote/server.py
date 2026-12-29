"""The iPhone remote: a Starlette HTTP + WebSocket app over one bridge.

Loopback by default (behind `tailscale serve`), token-guarded everywhere, and
never a second execution path: every command lands in the active Session, so
SafetyGate decides as it does for the Mac app.
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from contextlib import nullcontext, suppress
from pathlib import Path
from time import monotonic

import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect

from ..redact import redact_value
from .auth import WS_AUTH_S, bearer_ok, check_host, origin_ok, resolve_token, token_ok
from .bridge import RemoteBridge

MAX_UPLOAD = 15 << 20  # a push-to-talk recording: never more
MAX_JSON = 64 << 10  # any other body, and one WebSocket message
TTS_ITEMS = 20
TTS_BYTES = 64 << 20
TTS_TTL_S = 300.0
STATIC = Path(__file__).parent / "static"
POLL_S = 0.2  # how long a socket waits for the phone before it pushes again


class TtsCache:
    """Bounded, expiring store of synthesized replies (bytes by random id)."""

    def __init__(self, limit: int = TTS_ITEMS, ttl: float = TTS_TTL_S):
        self.limit = limit
        self.ttl = ttl
        self._items: dict[str, tuple[bytes, float]] = {}

    def put(self, audio: bytes) -> str:
        now = monotonic()
        self._items = {k: v for k, v in self._items.items() if v[1] > now}
        while self._items and (
            len(self._items) >= self.limit or sum(len(v[0]) for v in self._items.values()) + len(audio) > TTS_BYTES
        ):
            self._items.pop(next(iter(self._items)))
        key = uuid.uuid4().hex
        self._items[key] = (audio, now + self.ttl)
        return key

    def get(self, key: str) -> bytes | None:
        item = self._items.get(key)
        if item is None:
            return None
        audio, expires = item
        if expires <= monotonic():
            self._items.pop(key, None)
            return None
        return audio


def _default_asr(cfg):
    """Track A's on-device recognizer, when this build has it."""
    try:
        from ..audio.local_asr import make_local_asr
    except ImportError:
        return None
    try:
        return make_local_asr(cfg)
    except Exception:
        return None


def _default_tts(cfg):
    try:
        from ..audio.local_tts import make_local_tts
    except ImportError:
        return None
    try:
        return make_local_tts(cfg)
    except Exception:
        return None


def _capped(request: Request, limit: int) -> Request:
    """The same request, answered 413 once its body passes `limit`: counted as
    it arrives, so an oversized one is never held in memory or on disk."""
    size = 0

    async def receive():
        nonlocal size
        message = await request.receive()
        size += len(message.get("body", b""))
        if size > limit:
            raise HTTPException(413, "body too large")
        return message

    return Request(request.scope, receive)


def _flag(value) -> bool:
    return value in (True, 1, "1", "true", "True", "on", "yes")


def create_remote_app(bridge: RemoteBridge, token: str, *, asr=None, tts=None, allowed_origins=None) -> Starlette:
    """The remote's routes. `token` is required; `asr`/`tts` default to Track A's
    local engines and stay off (503) when this build has none."""
    cfg = getattr(bridge.hub, "cfg", None)
    if asr is None:
        asr = _default_asr(cfg)
    if tts is None:
        tts = _default_tts(cfg)
    allowed = allowed_origins or origin_ok
    cache = TtsCache()

    def denied(request: Request, *, mutating: bool = False):
        """What to answer instead of running this request, or None."""
        if mutating and not allowed(request.headers.get("origin")):
            return JSONResponse({"error": "origin not allowed"}, status_code=403)
        if not bearer_ok(request.headers.get("authorization"), token):
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return None

    async def health(request: Request):
        return JSONResponse({"ok": True})

    async def index(request: Request):
        # Never framed: another page must not draw over the approve button.
        headers = {"Content-Security-Policy": "frame-ancestors 'none'", "Referrer-Policy": "no-referrer"}
        return FileResponse(STATIC / "index.html", media_type="text/html", headers=headers)

    async def status(request: Request):
        if bad := denied(request):
            return bad
        return JSONResponse(bridge.get_status())

    async def preview(request: Request):
        if bad := denied(request):
            return bad
        return _preview(bridge)

    async def command(request: Request):
        if bad := denied(request, mutating=True):
            return bad
        try:
            text, spoken, wait, wants_tts = await _command_args(request, asr)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        except ValueError as exc:
            return JSONResponse({"error": redact_value(str(exc))}, status_code=400)
        except HTTPException:
            raise
        except Exception as exc:  # the speech service is down or refused the recording
            return JSONResponse({"error": redact_value(f"speech-to-text failed: {exc}")}, status_code=502)
        if not text.strip():
            return JSONResponse({"error": "empty command"}, status_code=400)
        # A voice needs the reply, so asking for one waits for it.
        result = await bridge.submit_command(text, spoken=spoken, wait=wait or wants_tts)
        if spoken:
            result["transcript"] = text
        if wants_tts and tts is not None and result.get("reply"):
            try:
                if voice := await tts.synthesize(result["reply"]):  # b"": the backend is off
                    result["tts_url"] = "/v1/remote/audio/" + cache.put(voice)
            except Exception:
                pass  # no voice this time; the reply text still went out
        return JSONResponse(result)

    async def audio(request: Request):
        if bad := denied(request):
            return bad
        found = cache.get(request.path_params["audio_id"])
        if found is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return Response(found, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    async def confirm(request: Request):
        if bad := denied(request, mutating=True):
            return bad
        try:
            body = await _capped(request, MAX_JSON).json()
            confirm_id, approved = body["confirm_id"], body["approved"]
            if not isinstance(confirm_id, str) or type(approved) is not bool:
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError):
            return JSONResponse({"error": "confirm_id and approved are required"}, status_code=400)
        return JSONResponse(await bridge.reply_confirm(confirm_id, approved))

    async def stop(request: Request):
        if bad := denied(request, mutating=True):
            return bad
        return JSONResponse(await bridge.emergency_stop())

    async def ws_authed(websocket) -> bool:
        """A Bearer header, or the token in the first message (iOS Safari
        cannot send the header on a WebSocket). Anything else: no."""
        if bearer_ok(websocket.headers.get("authorization"), token):
            return True
        try:
            async with asyncio.timeout(WS_AUTH_S):
                message = json.loads(await websocket.receive_text())
            return isinstance(message, dict) and message.get("type") == "auth" and token_ok(message.get("token"), token)
        except (TimeoutError, ValueError, KeyError, RecursionError):  # KeyError: a binary frame
            return False

    async def ws_endpoint(websocket):
        if not allowed(websocket.headers.get("origin")):
            await websocket.close(code=4403)
            return
        await websocket.accept()
        try:
            if not await ws_authed(websocket):
                await websocket.close(code=4401)
                return
        except WebSocketDisconnect:
            return
        queue = bridge.subscribe()
        try:
            session = bridge.session()
            await websocket.send_json({"type": "status", **bridge.get_status()})
            while True:
                try:
                    async with asyncio.timeout(POLL_S):
                        message = await websocket.receive_text()
                except TimeoutError:
                    message = None
                except KeyError:
                    message = ""  # a binary frame: answered as an invalid message
                if bridge.session() is not session:
                    # The app reconnected: follow it now, or its next card
                    # would reach no phone until someone sent something.
                    session = bridge.session()
                    await websocket.send_json({"type": "status", **bridge.get_status()})
                if message is not None and await _ws_handle(websocket, bridge, message):
                    bridge.publish_status()
                # What the session pushed while handling it (a reply, a card).
                while not queue.empty():
                    await websocket.send_json(queue.get_nowait())
        except WebSocketDisconnect:
            pass
        finally:
            bridge.unsubscribe(queue)

    return Starlette(
        routes=[
            Route("/", index),
            Mount("/static", StaticFiles(directory=STATIC)),
            Route("/v1/remote/health", health),
            Route("/v1/remote/status", status),
            Route("/v1/remote/preview.jpg", preview),
            Route("/v1/remote/command", command, methods=["POST"]),
            Route("/v1/remote/audio/{audio_id}", audio),
            Route("/v1/remote/confirm", confirm, methods=["POST"]),
            Route("/v1/remote/stop", stop, methods=["POST"]),
            WebSocketRoute("/v1/remote/ws", ws_endpoint),
        ]
    )


def _preview(bridge: RemoteBridge) -> Response:
    jpeg = bridge.get_preview_jpeg()
    if jpeg is None:
        return JSONResponse({"error": "no frame"}, status_code=404)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def _command_args(request: Request, asr):
    """(text, spoken, wait, tts) from JSON, or a recording to transcribe."""
    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        if asr is None:
            raise LookupError("speech-to-text unavailable")
        async with _capped(request, MAX_UPLOAD).form(max_files=1, max_fields=8) as form:
            upload = form.get("audio")
            if upload is None or isinstance(upload, str):
                raise ValueError("audio file required")
            text = await asr.transcribe_audio_bytes(
                await upload.read(),
                filename=upload.filename or "recording.m4a",
                content_type=upload.content_type or "application/octet-stream",
            )
            return text or "", True, _flag(form.get("wait")), _flag(form.get("tts"))
    try:
        body = await _capped(request, MAX_JSON).json()
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON") from None
    if not isinstance(body, dict):
        raise ValueError("invalid command")
    text = body.get("text", "")
    if not isinstance(text, str):
        raise ValueError("invalid command")
    return text, _flag(body.get("spoken")), _flag(body.get("wait")), _flag(body.get("tts"))


async def _ws_handle(websocket, bridge: RemoteBridge, raw: str) -> bool:
    """One message from the phone: a command, a card's answer, a stop.
    True when the session changed, so the phone gets a fresh status."""
    try:
        message = json.loads(raw)
        kind = message.get("type")
    except (ValueError, AttributeError, RecursionError):
        await websocket.send_json({"type": "error", "message": "invalid message"})
        return False
    if kind == "command":
        text = message.get("text", "")
        if not isinstance(text, str) or not text.strip():
            await websocket.send_json({"type": "error", "message": "invalid command"})
            return False
        # Never waits: the reply is pushed, and a stop sent next must be read now.
        result = await bridge.submit_command(text, spoken=_flag(message.get("spoken")))
        if not result["ok"]:
            await websocket.send_json({"type": "error", "message": result["error"] or "no Mac app is connected"})
    elif kind == "confirm.reply":
        confirm_id, approved = message.get("confirm_id"), message.get("approved")
        if not isinstance(confirm_id, str) or type(approved) is not bool:
            await websocket.send_json({"type": "error", "message": "invalid confirm reply"})
            return False
        if not (await bridge.reply_confirm(confirm_id, approved)).get("ok"):
            await websocket.send_json({"type": "error", "message": "no such confirmation"})
    elif kind == "stop":
        await bridge.emergency_stop()
    elif kind == "ping":
        await websocket.send_json({"type": "pong"})
        return False
    else:
        await websocket.send_json({"type": "error", "message": "unknown message"})
        return False
    return True


class _QuietServer(uvicorn.Server):
    """uvicorn without its signal handlers: the brain owns SIGTERM and SIGINT,
    and its shutdown already runs this server's stop in serve()'s finally."""

    capture_signals = nullcontext


class RemoteServer:
    def __init__(self, server: uvicorn.Server, task: asyncio.Task, bridge: RemoteBridge):
        self.server = server
        self.task = task
        self.bridge = bridge

    async def stop(self) -> None:
        self.server.should_exit = True
        with suppress(Exception):
            async with asyncio.timeout(1.5):
                await asyncio.shield(self.task)
        if not self.task.done():
            self.task.cancel()
            with suppress(BaseException):
                await self.task


async def start_remote(hub, host: str, port: int, token: str | None = None) -> RemoteServer:
    """Serve the remote on (host, port) in this loop; refused off loopback
    without FREEFALL_ALLOW_REMOTE_HTTP=1 and a token."""
    check_host(host)
    token = token or resolve_token()
    bridge = RemoteBridge(hub)
    app = create_remote_app(bridge, token)
    name = host.strip("[]")
    try:
        # Bound here: uvicorn answers a port in use with sys.exit, which would
        # take the whole brain down from inside its task.
        sock = socket.create_server((name, port), family=socket.AF_INET6 if ":" in name else socket.AF_INET)
    except OSError as exc:
        raise ValueError(f"the iPhone remote could not listen on {host}:{port}: {exc.strerror or exc}") from None
    config = uvicorn.Config(
        app,
        log_level="warning",
        access_log=False,
        lifespan="off",
        ws_max_size=MAX_JSON,
        timeout_graceful_shutdown=1,  # a phone waiting for a reply never holds the brain's exit
    )
    server = _QuietServer(config)
    task = asyncio.create_task(server.serve(sockets=[sock]), name="freefall-remote")
    while not server.started and not task.done():
        await asyncio.sleep(0.01)
    if task.done():
        await task  # raises what stopped it
    return RemoteServer(server, task, bridge)
