"""Track C: the iPhone remote's routes, its token, and its one execution path.

No TCP to the outside and no real OS input: the app runs in-process through
Starlette's TestClient, and the sessions it drives are either stand-ins (route
and WebSocket plumbing) or the brain's own Session (the SafetyGate card).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import tomllib
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from brain_host import as_brain_host
from ws_test_server import socket_dir, ws_connection

from freefall.commands import parse_line
from freefall.config import Config
from freefall.remote import auth
from freefall.remote.bridge import RemoteBridge
from freefall.remote.server import MAX_JSON, MAX_UPLOAD, TtsCache, create_remote_app, start_remote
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
        self.current = None  # no task runs
        self.user_tasks: set[int] = set()
        self.drive_open = self.frames_held = self.request_pointer = None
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

    async def live_stop(self):
        self.live_stops = getattr(self, "live_stops", 0) + 1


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


@pytest.fixture(autouse=True)
def no_network_speech(monkeypatch):
    """asr=None and tts=None mean none here, also once Track A's engines are in this build."""
    monkeypatch.setattr("freefall.remote.server._default_asr", lambda cfg: None)
    monkeypatch.setattr("freefall.remote.server._default_tts", lambda cfg: None)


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
    for bad in (
        "https://evil.example",
        "http://mac.tail1234.ts.net",
        "file:///etc/passwd",
        "null",
        "https://evil.ts.net.attacker.com",
        "https://evilts.net",
        "http://127.0.0.1.evil.com",
        "http://localhost.evil.com",
        "http://127.0.0.1@evil.com",
        "https://evil.com#.ts.net",
        "http://[::1",
    ):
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
        # Encoded, so the client does not resolve the dots before it asks.
        for path in ("%2e%2e%2fauth.py", "..%2f..%2fcli.py", "%2fetc%2fpasswd", "%00"):
            assert client.get("/static/" + path).status_code == 404, path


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


def test_a_port_in_use_is_an_error_not_the_end_of_the_brain():
    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
        with socket.create_server(("127.0.0.1", 0)) as taken:
            # uvicorn alone answers this with SystemExit through the brain's loop.
            with pytest.raises(ValueError, match="could not listen"):
                await start_remote(hub, "127.0.0.1", taken.getsockname()[1], token=TOKEN)

    asyncio.run(run())


def test_the_pwa_ships_in_the_package():
    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]
    assert "remote/static/*" in data["freefall"]


# -- what an untrusted or broken client can send


def test_an_oversized_body_is_cut_off_while_it_arrives():
    app, bridge = app_for(asr=FakeAsr())
    read = 0

    def endless(boundary):
        nonlocal read
        yield (
            f'--{boundary}\r\nContent-Disposition: form-data; name="audio"; filename="a.m4a"\r\n'
            "Content-Type: audio/mp4\r\n\r\n"
        ).encode()
        for _ in range(200):
            read += 1 << 20
            yield b"x" * (1 << 20)

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:

            async def body():
                for chunk in endless("b"):
                    yield chunk

            headers = {**AUTH, "Content-Type": "multipart/form-data; boundary=b"}
            big = await client.post("/v1/remote/command", content=body(), headers=headers)
            assert big.status_code == 413
            assert read <= MAX_UPLOAD + (2 << 20)  # not the 200 MB on offer
            for path in ("command", "confirm"):
                text = b'{"text": "' + b"a" * MAX_JSON + b'"}'
                assert (await client.post("/v1/remote/" + path, content=text, headers=AUTH)).status_code == 413

    asyncio.run(run())
    assert bridge.hub.active_session().spoken == []


@pytest.mark.parametrize("approved", ["true", "false", 1, 0, None, [], {}])
def test_only_a_boolean_answers_a_card(approved):
    app, bridge = app_for()
    session = bridge.hub.active_session()
    session.emit("confirm.request", {"confirm_id": "c-1", "summary": "sil"})
    with TestClient(app) as client:
        body = {"confirm_id": "c-1", "approved": approved}
        assert client.post("/v1/remote/confirm", json=body, headers=AUTH).status_code == 400
        with client.websocket_connect("/v1/remote/ws", headers=AUTH) as ws:
            assert ws.receive_json()["type"] == "status"
            ws.send_json({"type": "confirm.reply", **body})
            assert ws.receive_json()["type"] == "error"
    assert session.resolved == [] and session.pending_confirm is not None


def test_mutating_routes_refuse_a_foreign_origin():
    app, bridge = app_for()
    with TestClient(app) as client:
        for path in ("command", "confirm", "stop"):
            for origin in ("https://evil.ts.net.attacker.com", "http://127.0.0.1.evil.com"):
                answer = client.post("/v1/remote/" + path, json={}, headers={**AUTH, "Origin": origin})
                assert answer.status_code == 403, (path, origin)
    assert bridge.hub.active_session().stops == 0


@pytest.mark.parametrize("junk", [b"\x00", "[" * 60_000, "[]", '{"type": "auth", "token": "\\ud800"}'])
def test_junk_before_the_token_is_a_4401_and_after_it_an_error(junk):
    app, bridge = app_for()

    def send(ws):
        ws.send_bytes(junk) if isinstance(junk, bytes) else ws.send_text(junk)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/remote/ws") as ws:
            send(ws)
            assert ws.receive() == {"type": "websocket.close", "code": 4401, "reason": ""}
        with client.websocket_connect("/v1/remote/ws", headers=AUTH) as ws:
            assert ws.receive_json()["type"] == "status"
            send(ws)
            assert ws.receive_json()["type"] == "error"
            ws.send_json({"type": "command", "text": "  "})
            assert ws.receive_json()["type"] == "error"
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"  # still open
    assert not bridge._queues  # and every phone that left is forgotten


def test_the_voice_cache_is_bounded_in_bytes(monkeypatch):
    monkeypatch.setattr("freefall.remote.server.TTS_BYTES", 10)
    cache = TtsCache()
    first, second = cache.put(b"x" * 6), cache.put(b"y" * 6)
    assert cache.get(first) is None and cache.get(second) == b"y" * 6


def test_a_speech_service_that_is_down_is_a_502_and_an_empty_voice_is_no_url():
    class Down:
        async def transcribe_audio_bytes(self, raw, *, filename, content_type):
            raise RuntimeError("no ASR answered: Authorization: Bearer abcdef123456")

    class Off:
        async def synthesize(self, text):
            return b""

    app, _ = app_for(asr=Down(), tts=Off())
    with TestClient(app) as client:
        answer = client.post("/v1/remote/command", files={"audio": ("k", b"x", "audio/mp4")}, headers=AUTH)
        assert answer.status_code == 502 and "abcdef123456" not in answer.text
        spoken = client.post("/v1/remote/command", json={"text": "selam", "tts": True}, headers=AUTH).json()
        assert spoken["reply"] and "tts_url" not in spoken


# -- the bridge follows the session


def test_nothing_reaches_the_phone_unredacted(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "zq7-secret-value-1234")
    app, bridge = app_for()
    session = bridge.hub.active_session()
    with TestClient(app) as client:
        with client.websocket_connect("/v1/remote/ws", headers=AUTH) as ws:
            seen = [ws.receive_text()]
            session.emit("error", {"message": "401 for zq7-secret-value-1234"})
            session.emit("say", {"text": "key zq7-secret-value-1234"})
            session.emit("confirm.request", {"confirm_id": "c-1", "summary": "type zq7-secret-value-1234"})
            seen += [ws.receive_text() for _ in range(3)]
        seen.append(client.get("/v1/remote/status", headers=AUTH).text)
    assert "zq7" not in "".join(seen) and "[redacted]" in seen[-1]
    assert session.pending_confirm["summary"] == "type zq7-secret-value-1234"  # the session's own is untouched


def test_a_spoken_yes_from_the_phone_never_grants_drive():
    app, bridge = app_for(asr=type("Yes", (FakeAsr,), {"transcribe_audio_bytes": _yes})())
    session = bridge.hub.active_session()
    session.drive_open = "d_0001"
    with TestClient(app) as client:
        for answer in (
            client.post("/v1/remote/command", json={"text": "Yes.", "spoken": True}, headers=AUTH),
            client.post("/v1/remote/command", files={"audio": ("k", b"x", "audio/mp4")}, headers=AUTH),
        ):
            assert answer.json()["ok"] is False and "Drive" in answer.json()["error"]
    assert session.spoken == []


async def _yes(self, raw, *, filename, content_type):
    return "yes"


def test_a_phone_follows_the_app_when_it_reconnects():
    app, bridge = app_for()
    old = bridge.hub.active_session()
    with TestClient(app) as client:
        with client.websocket_connect("/v1/remote/ws", headers=AUTH) as ws:
            assert ws.receive_json()["online"] is True
            old.emit("say", {"text": "eski"})
            assert ws.receive_json()["type"] == "reply"
            new = fake_session()
            bridge.hub.sessions = {new}
            status = ws.receive_json()  # with nothing sent from the phone
            assert status["type"] == "status" and status["reply"] == ""
            assert old.observers == [] and len(new.observers) == 1
            new.emit("confirm.request", {"confirm_id": "c-2", "summary": "sil"})
            assert ws.receive_json()["confirm_id"] == "c-2"


def test_a_phone_that_stops_reading_keeps_the_newest_events():
    _, bridge = app_for()
    session = bridge.session()
    queue = bridge.subscribe()
    for i in range(100):
        session.emit("say", {"text": str(i)})
    session.emit("confirm.request", {"confirm_id": "c-1", "summary": "sil"})
    events = [queue.get_nowait() for _ in range(queue.qsize())]
    assert len(events) == 64 and events[-1]["confirm_id"] == "c-1"


def test_the_newest_session_is_driven_and_a_stop_reaches_all():
    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:search")
        hub = Hub(cfg)
        sessions = [Session(cfg) for _ in range(5)]
        for i, session in enumerate(sessions):
            session.clock.t0_mono = float(i)
        hub.sessions.update(sessions)
        assert hub.active_session() is sessions[-1]
        jobs = []
        for session in sessions:
            session.job = asyncio.create_task(asyncio.sleep(60))
            jobs.append(session.job)
        assert (await RemoteBridge(hub).emergency_stop())["ok"] is True
        assert all(job.cancelled() for job in jobs)
        for session in sessions:
            await session.close()

    asyncio.run(run())


def test_a_stop_that_cannot_tell_the_app_still_ends_live():
    app, bridge = app_for()
    session = bridge.hub.active_session()

    async def stop(**_kw):
        raise ConnectionError("the app is gone")

    session.stop = stop
    with TestClient(app) as client:
        assert client.post("/v1/remote/stop", headers=AUTH).json()["ok"] is False  # never a false "stopped"
    assert session.live_stops == 1


def test_waiting_commands_each_get_their_own_task(monkeypatch):
    """Two phones at once, through a real Session and a real port: the second
    command is queued, and neither answer is the other's or an older one."""
    monkeypatch.setenv("FREEFALL_FAKE_CHUNK_MS", "2")

    async def run():
        hub = Hub(Config(provider="fake:demo", decider="local"))
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                create = {"mode": "dry-run", "modes": ["dry-run"]}
                await ws.send(json.dumps({"type": "session.create", "data": create}))
                await ws.send(_frame())
                async with asyncio.timeout(5):
                    while (session := hub.active_session()) is None:
                        await asyncio.sleep(0.01)
                app = asyncio.create_task(_ack(ws))
                remote = await start_remote(hub, "127.0.0.1", 0, token=TOKEN)
                port = remote.server.servers[0].sockets[0].getsockname()[1]
                url = f"http://127.0.0.1:{port}/v1/remote/command"
                remote.bridge._reply = "an older reply"
                async with httpx.AsyncClient(headers=AUTH, timeout=10) as client:

                    async def ask(text):
                        answer = (await client.post(url, json={"text": text, "wait": True})).json()
                        return answer, [t.title for t in session.tasks.list() if t.status == "done"]

                    (one, done_one), (two, done_two) = await asyncio.gather(ask("show one"), ask("show two"))
                    assert one["ok"] and two["ok"]
                    assert one["reply"].startswith("This is a dry run") and one["reply"] == two["reply"]
                    assert sorted((len(done_one), len(done_two))) == [1, 2]
                    now = (await client.post(url, json={"text": "show three"})).json()
                    assert now["ok"] and now["reply"] == ""  # not the last command's
                assert not remote.bridge._waiters
                await remote.stop()
                app.cancel()

    asyncio.run(run())


async def _ack(ws):
    """The Mac app's half: every command it is sent worked."""
    async for raw in ws:
        event = json.loads(raw)
        if event["type"] == "computer.commands":
            results = [{"cmd_id": c["cmd_id"], "at": 1, "ok": True} for c in event["data"]["cmds"]]
            await ws.send(json.dumps({"type": "computer.command.results", "data": {"results": results}}))


def _frame():
    from io import BytesIO

    from PIL import Image

    from freefall.server.session import HEADER

    buffer = BytesIO()
    Image.new("RGB", (1280, 800), "white").save(buffer, "JPEG")
    return HEADER.pack(1, 0.5, 1) + buffer.getvalue()


def test_a_waiting_phone_does_not_hold_the_brains_exit():
    async def run():
        session = fake_session()

        async def start(text, **_kw):
            session.user_tasks.add(1)  # a task that never ends

        session.start = start
        remote = await start_remote(FakeHub(session), "127.0.0.1", 0, token=TOKEN)
        port = remote.server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(headers=AUTH, timeout=20) as client:
            body = {"text": "bekle", "wait": True}
            waiting = asyncio.create_task(client.post(f"http://127.0.0.1:{port}/v1/remote/command", json=body))
            async with asyncio.timeout(5):
                while not remote.bridge._waiters:
                    await asyncio.sleep(0.01)
            async with asyncio.timeout(3):
                await remote.stop()
            assert remote.task.done() and not remote.bridge._waiters
            await asyncio.gather(waiting, return_exceptions=True)

    asyncio.run(run())


def test_written_answer_cards_stream_to_the_phone_and_trigger_tts():
    session = fake_session()

    async def start(text, **_kw):
        session.user_tasks.add(1)
        session.current = 1

        async def finish():
            await asyncio.sleep(0.01)
            session.emit(
                "computer.commands",
                {"cmds": [{"cmd_id": "c_1", "line": 'answer "Ekranda Antigravity açık.\\n- İki sekme var."'}]},
            )
            session.current = None
            session.emit("task.updated", {"task_id": 1, "state": "done", "notes": ["Özetlendi."]})

        asyncio.create_task(finish())

    session.start = start
    app, _ = app_for(session, tts=FakeTts())
    with TestClient(app) as client:
        with client.websocket_connect("/v1/remote/ws", headers=AUTH) as ws:
            assert ws.receive_json()["type"] == "status"
            reply = client.post("/v1/remote/command", headers=AUTH, json={"text": "Ekranda ne var?", "tts": True})
            assert reply.status_code == 200
            body = reply.json()
            assert body["reply"] == "Ekranda Antigravity açık.\n- İki sekme var."
            assert body["tts_url"].startswith("/v1/remote/audio/")
            pushed = ws.receive_json()
            assert pushed["type"] == "reply" and "Antigravity açık." in pushed["text"]
            assert ws.receive_json()["type"] == "status"  # done note not duplicated after answer card


def test_done_summary_reaches_the_phone_when_no_say_or_answer_was_emitted():
    session = fake_session()

    async def start(text, **_kw):
        session.user_tasks.add(2)
        session.current = 2

        async def finish():
            await asyncio.sleep(0.01)
            session.current = None
            session.emit("task.updated", {"task_id": 2, "state": "done", "notes": ["Safari açıldı."]})

        asyncio.create_task(finish())

    session.start = start
    app, _ = app_for(session)
    with TestClient(app) as client:
        body = client.post("/v1/remote/command", headers=AUTH, json={"text": "Safari'yi aç", "wait": True}).json()
        assert body["reply"] == "Safari açıldı."


def test_remote_task_confirms_only_on_the_connected_phone_and_not_mac_countdown():
    async def run():
        emitted_to_mac: list[str] = []

        class RecordingWs:
            async def send(self, raw):
                emitted_to_mac.append(json.loads(raw)["type"])

        session = Session(Config(provider="fake:demo", decider="local"), ws=RecordingWs())
        hub = FakeHub(session)
        bridge = RemoteBridge(hub)
        queue = bridge.subscribe()
        try:
            session.user_tasks.add(7)
            session.current = 7
            bridge.session()
            bridge._remote_tasks.add(7)

            ask = asyncio.create_task(session.request("cid-1", "confirm.request", 60, confirm_id="cid-1", summary="Sil"))
            card = await queue.get()
            assert card["type"] == "confirm_required" and card["confirm_id"] == "cid-1"
            # Mac app was NOT sent the 5-10 s auto-expiring confirm pill
            assert "confirm.request" not in emitted_to_mac

            res = await bridge.reply_confirm("cid-1", True)
            assert res["ok"] is True
            assert await ask is True
        finally:
            bridge.unsubscribe(queue)
            await session.close()

    asyncio.run(run())


def test_voice_command_returns_transcript():
    app, _ = app_for(asr=FakeAsr())
    with TestClient(app) as client:
        reply = client.post(
            "/v1/remote/command",
            headers=AUTH,
            files={"audio": ("kayit.m4a", b"audio", "audio/mp4")},
        )
        assert reply.status_code == 200
        assert reply.json()["transcript"] == "ekranı özetle"
