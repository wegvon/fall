"""Track C: the iPhone remote's routes, its token, and its one execution path.

No TCP to the outside and no real OS input: the app runs in-process through
Starlette's TestClient, and the sessions it drives are either stand-ins (route
and WebSocket plumbing) or the brain's own Session (the SafetyGate card).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from brain_host import as_brain_host

from freefall.commands import parse_line
from freefall.config import Config
from freefall.remote import auth
from freefall.remote.bridge import RemoteBridge
from freefall.remote.server import create_remote_app, start_remote
from freefall.safety.gate import Verdict
from freefall.server import Hub
from freefall.server.dispatch import WireGate
from freefall.server.session import Session

TOKEN = "a" * 40  # a fake token: no secret in the repo
AUTH = {"Authorization": "Bearer " + TOKEN}
DELETE = "press cmd+delete"  # a Mac line the gate always asks about


class FakeTask:
    title = "ekranı özetle"


class FakeSession:
    """Just enough session for the routes: no brain, no provider, no gate."""

    def __init__(self):
        self.mode = "dry-run"
        self.current = 1
        self.status = "Listening"
        self.pending_confirm = None
        self.observers: list = []
        self.typed: list[str] = []
        self.spoken: list[str] = []
        self.stops = 0
        self.resolved: list[tuple] = []

    def add_observer(self, cb):
        if cb not in self.observers:
            self.observers.append(cb)

    def remove_observer(self, cb):
        if cb in self.observers:
            self.observers.remove(cb)

    # What Session.observe does with an event.
    def emit(self, kind, data):
        if kind == "confirm.request":
            self.pending_confirm = dict(data)
        for cb in list(self.observers):
            cb(kind, data)

    def resolve(self, key, value):
        self.resolved.append((key, value))
        if self.pending_confirm and self.pending_confirm.get("confirm_id") == key:
            self.pending_confirm = None
            self.emit("confirm.resolved", {"confirm_id": key, "approved": value is True})

    async def start(self, text, **_kw):
        self.typed.append(text)
        self.emit("say", {"text": "tamam: " + text})

    async def heard(self, text):
        self.spoken.append(text)
        self.emit("say", {"text": "duydum: " + text})

    async def stop(self, **_kw):
        self.stops += 1


class FakeRing:
    newest = lambda self: None  # noqa: E731 - one attribute, like FrameRing's


def fake_session():
    session = FakeSession()
    session.tasks = type("Tasks", (), {"get": lambda self, task_id: FakeTask()})()
    session.ring = FakeRing()
    return session


class FakeHub:
    def __init__(self, session):
        self.session = session
        self.sessions = {session} if session is not None else set()

    def active_session(self):
        return next(iter(self.sessions), None)


def app_for(session=None, **kwargs):
    bridge = RemoteBridge(FakeHub(session if session is not None else fake_session()))
    return create_remote_app(bridge, TOKEN, **kwargs), bridge


# -- the token and the network rule


def test_token_file_is_generated_private_and_reused(monkeypatch, tmp_path):
    monkeypatch.delenv(auth.TOKEN_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    token = auth.resolve_token()
    path = tmp_path / ".freefall" / auth.TOKEN_FILE
    assert len(token) == 64 and token.isalnum() and path.read_text().strip() == token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert auth.resolve_token() == token  # kept, not regenerated


def test_env_token_must_be_long_enough(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(auth.TOKEN_ENV, "short")
    with pytest.raises(ValueError):
        auth.resolve_token()
    monkeypatch.setenv(auth.TOKEN_ENV, TOKEN)
    assert auth.resolve_token() == TOKEN


def test_off_loopback_needs_the_opt_in_and_a_token(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(auth.ALLOW_REMOTE_ENV, raising=False)
    monkeypatch.delenv(auth.TOKEN_ENV, raising=False)
    assert auth.check_host("127.0.0.1") is None and auth.check_host("localhost") is None
    with pytest.raises(ValueError):
        auth.check_host("0.0.0.0")
    monkeypatch.setenv(auth.ALLOW_REMOTE_ENV, "1")
    with pytest.raises(ValueError):
        auth.check_host("0.0.0.0")  # the opt-in alone is not enough
    monkeypatch.setenv(auth.TOKEN_ENV, "short")
    with pytest.raises(ValueError):
        auth.check_host("192.168.1.20")
    monkeypatch.setenv(auth.TOKEN_ENV, TOKEN)
    assert auth.check_host("192.168.1.20")  # warned, not refused


def test_origins_are_loopback_and_the_tailnet_only():
    assert auth.origin_ok(None) and auth.origin_ok("")
    for ok in (
        "http://127.0.0.1:8766",
        "https://localhost",
        "http://[::1]:8766",
        "https://mac.tail1234.ts.net",
    ):
        assert auth.origin_ok(ok), ok
    for bad in ("https://evil.example", "http://mac.tail1234.ts.net", "file:///etc/passwd", "null"):
        assert not auth.origin_ok(bad), bad


def test_bearer_header_is_exact():
    assert auth.bearer_ok("Bearer " + TOKEN, TOKEN)
    assert not auth.bearer_ok(None, TOKEN)
    assert not auth.bearer_ok("Bearer " + TOKEN + "x", TOKEN)
    assert not auth.bearer_ok(TOKEN, TOKEN)


# -- HTTP routes


def test_status_needs_the_bearer_token_and_never_takes_it_from_the_url():
    app, _ = app_for()
    with TestClient(app) as client:
        assert client.get("/v1/remote/status").status_code == 401
        assert client.get("/v1/remote/status", params={"token": TOKEN}).status_code == 401
        assert client.get("/v1/remote/status", headers={"Authorization": "Bearer nope"}).status_code == 401
        answer = client.get("/v1/remote/status", headers=AUTH)
        assert answer.status_code == 200
        assert answer.json()["online"] is True and answer.json()["state"] == "listening"


def test_health_is_open_and_the_pwa_is_served():
    app, _ = app_for()
    with TestClient(app) as client:
        assert client.get("/v1/remote/health").json() == {"ok": True}
        assert client.get("/").status_code == 200
        assert "Bas-Konuş" in client.get("/").text
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/manifest.json").json()["display"] == "standalone"
        # Nothing outside the static folder is ever served.
        assert client.get("/static/../../auth.py").status_code == 404


def test_a_foreign_origin_cannot_command_the_mac():
    app, _ = app_for()
    with TestClient(app) as client:
        bad = client.post(
            "/v1/remote/command",
            json={"text": "Safari'yi aç"},
            headers={**AUTH, "Origin": "https://evil.example"},
        )
        assert bad.status_code == 403
        good = client.post(
            "/v1/remote/command",
            json={"text": "Safari'yi aç"},
            headers={**AUTH, "Origin": "https://mac.tail1234.ts.net"},
        )
        assert good.status_code == 200 and good.json()["ok"] is True


def test_a_typed_command_goes_through_the_session():
    app, bridge = app_for()
    session = bridge.hub.active_session()
    with TestClient(app) as client:
        answer = client.post("/v1/remote/command", json={"text": "Safari'yi aç", "wait": True}, headers=AUTH)
        assert answer.status_code == 200
        assert answer.json()["reply"] == "tamam: Safari'yi aç"
        assert session.typed == ["Safari'yi aç"] and session.spoken == []
        assert client.post("/v1/remote/command", json={"text": "  "}, headers=AUTH).status_code == 400


class FakeAsr:
    async def transcribe_audio_bytes(self, raw, *, filename, content_type):
        assert raw and filename and content_type
        return "ekranı özetle"


class FakeTts:
    async def synthesize(self, text):
        return b"RIFF" + text.encode()


def test_a_recording_is_transcribed_and_read_back():
    app, bridge = app_for(asr=FakeAsr(), tts=FakeTts())
    session = bridge.hub.active_session()
    with TestClient(app) as client:
        answer = client.post(
            "/v1/remote/command",
            files={"audio": ("kayit.m4a", b"audio", "audio/mp4")},
            data={"tts": "1"},
            headers=AUTH,
        )
        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert session.spoken == ["ekranı özetle"]
        audio = client.get(body["tts_url"], headers=AUTH)
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
        assert audio.content.startswith(b"RIFF")
        assert client.get("/v1/remote/audio/deadbeef", headers=AUTH).status_code == 404


def test_a_recording_without_speech_to_text_is_a_503():
    app, _ = app_for(asr=None, tts=None)
    with TestClient(app) as client:
        answer = client.post("/v1/remote/command", files={"audio": ("k", b"x", "audio/mp4")}, headers=AUTH)
        assert answer.status_code == 503


def test_preview_is_a_jpeg_of_the_newest_frame():
    app, bridge = app_for()
    with TestClient(app) as client:
        assert client.get("/v1/remote/preview.jpg", headers=AUTH).status_code == 404

    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (2000, 1200), "white").save(buffer, "JPEG")

    class Frame:
        jpeg = buffer.getvalue()

    bridge.hub.active_session().ring = type("Ring", (), {"newest": lambda self: Frame()})()
    with TestClient(app) as client:
        answer = client.get("/v1/remote/preview.jpg", headers=AUTH)
        assert answer.status_code == 200 and answer.headers["content-type"] == "image/jpeg"
        assert Image.open(BytesIO(answer.content)).width == 720  # the long edge, as the phone gets it


# -- confirmations and stop


def test_a_confirmation_is_answered_by_its_own_id_only():
    app, bridge = app_for()
    session = bridge.hub.active_session()
    session.emit("confirm.request", {"confirm_id": "c-1", "summary": "press cmd+delete (button Delete)"})
    with TestClient(app) as client:
        wrong = client.post("/v1/remote/confirm", json={"confirm_id": "c-2", "approved": True}, headers=AUTH)
        assert wrong.status_code == 200 and wrong.json()["ok"] is False
        assert session.resolved == []
        right = client.post("/v1/remote/confirm", json={"confirm_id": "c-1", "approved": False}, headers=AUTH)
        assert right.json()["ok"] is True and right.json()["approved"] is False
        assert session.resolved == [("c-1", False)]
        assert client.post("/v1/remote/confirm", json={"confirm_id": "c-1"}, headers=AUTH).status_code == 400


def test_stop_ends_the_task_at_once():
    app, bridge = app_for()
    session = bridge.hub.active_session()
    with TestClient(app) as client:
        answer = client.post("/v1/remote/stop", headers=AUTH)
        assert answer.status_code == 200 and answer.json()["ok"] is True
        assert session.stops == 1


def test_the_gate_card_is_approved_or_refused_through_the_session(monkeypatch):
    """The real SafetyGate: the remote only hands back the verdict, the gate decides."""
    as_brain_host(monkeypatch, "macos")

    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:search")
        session = Session(cfg)
        session.cmd_id = "c-1"
        hub = FakeHub(session)
        bridge = RemoteBridge(hub)
        gate = WireGate(session, None)
        command = parse_line(DELETE)

        refused = asyncio.create_task(gate.ask(command, Verdict(action="confirm")))
        while session.pending_confirm is None:
            await asyncio.sleep(0.01)
        assert await bridge.reply_confirm(session.pending_confirm["confirm_id"], False) is not None
        assert await refused is False
        assert session.pending_confirm is None

        approved = asyncio.create_task(gate.ask(command, Verdict(action="confirm")))
        while session.pending_confirm is None:
            await asyncio.sleep(0.01)
        assert (await bridge.reply_confirm(session.pending_confirm["confirm_id"], True))["ok"] is True
        assert await approved is True

        await session.close()

    asyncio.run(run())


def test_the_emergency_stop_goes_to_the_real_session():
    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:search")
        session = Session(cfg)
        bridge = RemoteBridge(FakeHub(session))
        answer = await bridge.emergency_stop()
        assert answer["ok"] is True and answer["online"] is True
        await session.close()

    asyncio.run(run())


# -- the WebSocket


def test_a_socket_without_the_token_is_closed_4401(monkeypatch):
    monkeypatch.setattr("freefall.remote.server.WS_AUTH_S", 0.05)
    app, _ = app_for()
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/v1/remote/ws") as socket:
                socket.receive_json()
        assert closed.value.code == 4401
        with pytest.raises(WebSocketDisconnect) as wrong:
            with client.websocket_connect("/v1/remote/ws") as socket:
                socket.send_json({"type": "auth", "token": "not-the-token"})
                socket.receive_json()
        assert wrong.value.code == 4401


def test_a_socket_from_a_foreign_origin_is_refused_before_the_token():
    app, _ = app_for()
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/v1/remote/ws", headers={"Origin": "https://evil.example"}) as socket:
                socket.receive_json()
        assert closed.value.code == 4403


def test_a_socket_may_prove_the_token_in_its_first_message():
    """iOS Safari cannot set Authorization on new WebSocket(): the token comes first."""
    app, bridge = app_for()
    session = bridge.hub.active_session()
    with TestClient(app) as client:
        with client.websocket_connect("/v1/remote/ws") as socket:
            socket.send_json({"type": "auth", "token": TOKEN})
            status = socket.receive_json()
            assert status["type"] == "status" and status["online"] is True
            socket.send_json({"type": "command", "text": "Safari'yi aç"})
            assert socket.receive_json() == {"type": "reply", "text": "tamam: Safari'yi aç", "state": "done"}
            assert socket.receive_json()["type"] == "status"
            # A card that is not open cannot be answered over the wire either.
            socket.send_json({"type": "confirm.reply", "confirm_id": "c-9", "approved": True})
            assert socket.receive_json()["type"] == "error"
            assert socket.receive_json()["type"] == "status"
            socket.send_json({"type": "ping"})
            assert socket.receive_json()["type"] == "pong"
            socket.send_json({"type": "stop"})
            assert socket.receive_json()["type"] == "status"
        assert session.typed == ["Safari'yi aç"] and session.stops == 1


def test_the_header_token_opens_the_socket_and_events_stream():
    app, bridge = app_for()
    session = bridge.hub.active_session()
    with TestClient(app) as client:
        with client.websocket_connect("/v1/remote/ws", headers=AUTH) as socket:
            assert socket.receive_json()["type"] == "status"
            session.emit("confirm.request", {"confirm_id": "c-7", "summary": "sil"})
            assert socket.receive_json() == {"type": "confirm_required", "confirm_id": "c-7", "summary": "sil"}
            session.resolve("c-7", True)
            assert socket.receive_json()["type"] == "confirm_resolved"


# -- the server


def test_the_remote_refuses_a_non_loopback_bind(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(auth.ALLOW_REMOTE_ENV, raising=False)

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
        with pytest.raises(ValueError):
            await start_remote(hub, "0.0.0.0", 0, token=TOKEN)
        assert hub.active_session() is None

    asyncio.run(run())


def test_the_remote_serves_and_stops_with_the_brain():
    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
        remote = await start_remote(hub, "127.0.0.1", 0, token=TOKEN)
        port = remote.server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            assert (await client.get("/v1/remote/health")).json() == {"ok": True}
            assert (await client.get("/v1/remote/status")).status_code == 401
            assert (await client.get("/v1/remote/status", headers=AUTH)).json()["online"] is False
        await remote.stop()
        assert remote.task.done()

    asyncio.run(run())


def test_the_pwa_never_puts_the_token_in_a_url():
    here = Path(__file__).resolve().parents[1] / "src" / "freefall" / "remote" / "static"
    script = (here / "app.js").read_text(encoding="utf-8")
    assert "?token=" not in script
    assert "#token=" in script or "token=([^&]+)" in script
    assert json.loads((here / "manifest.json").read_text(encoding="utf-8"))["scope"] == "/"
    assert (here / "icon.svg").read_text(encoding="utf-8").startswith("<svg")
    assert os.path.exists(here / "styles.css")
