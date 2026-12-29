"""The iPhone remote's view of the brain's active session.

The bridge never runs a command itself: everything goes through the session,
so SafetyGate, redact.py and the mode checks apply exactly as they do to the
Mac app. It only translates session events into small states an iPhone can
draw, and hands confirmations back by id.
"""

from __future__ import annotations

import asyncio
import io
from contextlib import suppress

from PIL import Image

from ..redact import redact, redact_value

# The label a session keeps (Session.label) as the state the phone shows.
_LABELS = {
    "Listening": "listening",
    "Paused": "listening",
    "Thinking": "thinking",
    "Working": "acting",
    "Waiting for you": "confirm_required",
}
_EVENTS = {
    "confirm.request",
    "confirm.resolved",
    "say",
    "computer.commands",
    "computer.label.updated",
    "task.updated",
    "error",
}
_GENERIC_NOTES = {"done", "asked", "stopped"}


class _Waiter:
    """One `wait` command: the task it started, and what that task said."""

    def __init__(self):
        self.ended = asyncio.Event()
        self.reply = ""
        self.error = ""


class RemoteBridge:
    def __init__(self, hub):
        self.hub = hub
        self._session = None
        self._state = "offline"
        self._reply = ""
        self._error = ""
        self._waiters: dict[int, _Waiter] = {}  # by task id
        self._remote_tasks: set[int] = set()
        self._submitting = asyncio.Lock()
        self._queues: set[asyncio.Queue] = set()

    # -- the session this remote drives

    def _handles_confirm_remotely(self) -> bool:
        """True when a connected phone started the active task, so the phone
        answers SafetyGate cards inside the 60 s window instead of the Mac
        app's 5-10 s pill timing out and denying them first."""
        return bool(self._queues) and (
            self._session is not None and getattr(self._session, "current", None) in self._remote_tasks
        )

    def session(self):
        """Follow the Hub: the app may reconnect, which makes a new session."""
        s = self.hub.active_session()
        if s is not self._session:
            if self._session is not None:
                self._session.remove_observer(self._observe)
                if getattr(self._session, "remote_confirm_only", None) == self._handles_confirm_remotely:
                    self._session.remote_confirm_only = None
            self._session = s
            # Nothing the old session said belongs to the new one.
            self._reply = self._error = ""
            self._remote_tasks.clear()
            for waiter in self._waiters.values():
                waiter.ended.set()
            if s is not None:
                s.add_observer(self._observe)
                s.remote_confirm_only = self._handles_confirm_remotely
                self._state = _LABELS.get(s.status, "listening") if s.status else "listening"
            else:
                self._state = "offline"
        return s

    # -- session events (called in the brain's loop, never awaited)

    def _observe(self, kind, data) -> None:
        if kind not in _EVENTS:
            return
        data = redact_value(data)  # the session hands observers its raw events
        current = self._session.current
        waiter = self._waiters.get(current)
        if kind == "confirm.request":
            self._state = "confirm_required"
            if waiter:
                waiter.ended.set()  # the caller has to answer the card first
            self._publish({"type": "confirm_required", **{k: data[k] for k in ("confirm_id", "summary") if k in data}})
        elif kind == "confirm.resolved":
            self._publish(
                {
                    "type": "confirm_resolved",
                    "confirm_id": data.get("confirm_id"),
                    "approved": data.get("approved") is True,
                }
            )
            self.publish_status()
        elif kind == "say":
            self._emit_reply(str(data.get("text", "")), waiter, done=current is None)
        elif kind == "computer.commands":
            for item in data.get("cmds") or ():
                if isinstance(item, dict) and (text := _answer_text(item.get("line"))):
                    self._emit_reply(text, waiter, done=current is None)
        elif kind == "computer.label.updated":
            state = _LABELS.get(data.get("label"))
            if state and state != self._state:
                self._state = state
                self.publish_status()
        elif kind == "task.updated":
            if data.get("state") in ("done", "stopped"):
                tid = data.get("task_id")
                if tid is not None:
                    self._remote_tasks.discard(tid)
                ended = self._waiters.get(tid)
                if data.get("state") == "done" and not self._reply and (ended is None or not ended.reply):
                    if summary := _done_summary(data.get("notes")):
                        self._emit_reply(summary, ended or waiter, done=current is None)
                if ended:
                    ended.ended.set()
                if current is None:  # else an earlier task's record, re-sent
                    self._state = "done"
                    self.publish_status()
        elif kind == "error":
            self._error = str(data.get("message", ""))
            if waiter:
                waiter.error = self._error
            self._state = "error"
            self._publish({"type": "error", "message": self._error, "state": self._state})

    # -- what the phone asks for

    def get_status(self) -> dict:
        s = self.session()
        if s is None:
            return {
                "online": False,
                "state": "offline",
                "mode": "",
                "task": "",
                "pending_confirm": None,
                "reply": "",
                "error": "",
            }
        return {
            "online": True,
            "state": self._state,
            "mode": s.mode,
            "task": self._task(s),
            "pending_confirm": redact_value(s.pending_confirm),
            "reply": self._reply,
            "error": self._error,
        }

    @staticmethod
    def _task(s) -> str:
        task = s.tasks.get(s.current) if getattr(s, "current", None) is not None else None
        return redact_value(task.title) if task is not None else ""

    async def submit_command(self, text: str, *, spoken: bool = False, wait: bool = False, timeout_s: float = 45.0):
        s = self.session()
        if s is None:
            return {**self.get_status(), "ok": False}
        text = (text or "").strip()
        if not text:
            raise ValueError("empty command")
        async with self._submitting:  # so the task that appears below is this command's
            if spoken and s.drive_open is not None and _says_yes(text):
                # heard() would grant Drive on it, and the phone never showed that card.
                return {**self.get_status(), "ok": False, "error": "answer the Drive question on the Mac"}
            self._reply = self._error = ""  # an earlier answer is not this command's
            s.request_pointer = None  # nor is the pointer of the Mac's last request
            before = set(s.user_tasks)
            try:
                # The app's own paths: a spoken line is heard, a typed one is planned.
                if spoken:
                    await s.heard(text)
                else:
                    await s.start(text, user=True, typed=True)
            except Exception as exc:
                return {**self.get_status(), "ok": False, "error": redact(str(exc)) or exc.__class__.__name__}
            task_id = max(s.user_tasks - before, default=None)
            if task_id is not None:
                self._remote_tasks.add(task_id)
            if not wait or task_id is None:  # None: a stop word, or nothing was heard
                return {**self.get_status(), "ok": True}
            waiter = self._waiters[task_id] = _Waiter()
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(timeout_s):
                    await waiter.ended.wait()
        finally:
            del self._waiters[task_id]
        return {**self.get_status(), "ok": True, "reply": waiter.reply, "error": waiter.error}

    async def reply_confirm(self, confirm_id: str, approved: bool) -> dict:
        s = self.session()
        if s is None:
            return {**self.get_status(), "ok": False}
        pending = s.pending_confirm
        # Only the card that is open can be answered, and only by its id.
        if not pending or pending.get("confirm_id") != confirm_id:
            return {**self.get_status(), "ok": False, "error": "no such confirmation"}
        s.resolve(confirm_id, bool(approved))
        return {**self.get_status(), "ok": True, "approved": bool(approved)}

    async def emergency_stop(self) -> dict:
        s = self.session()
        if s is None:
            return {**self.get_status(), "ok": False}
        # Every app connected to this brain, and Live with it, as Esc twice does.
        ended = await asyncio.gather(*(_stop(each) for each in list(self.hub.sessions)), return_exceptions=True)
        return {**self.get_status(), "ok": not any(isinstance(e, Exception) for e in ended)}

    def get_preview_jpeg(self, max_edge: int = 720, quality: int = 55) -> bytes | None:
        s = self.session()
        # Frames held (a password field it cannot hide): the newest is stale, as for MCP observe.
        frame = s.ring.newest() if s is not None and s.frames_held is None else None
        if frame is None or not frame.jpeg:
            return None
        try:
            image = Image.open(io.BytesIO(frame.jpeg))
            image.thumbnail((max_edge, max_edge))
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=quality)
        except OSError:
            return None
        return out.getvalue()

    # -- push to the connected phones

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._queues.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._queues.discard(queue)

    def _publish(self, message: dict) -> None:
        for queue in list(self._queues):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # A phone that stopped reading loses its oldest events, never
                # the open card or the last status, and never blocks the brain.
                queue.get_nowait()
                queue.put_nowait(message)

    def _emit_reply(self, text: str, waiter: _Waiter | None, *, done: bool) -> None:
        text = text.strip()
        if not text:
            return
        self._reply = text
        if waiter is not None:
            waiter.reply = text
        if done:
            self._state = "done"
        self._publish({"type": "reply", "text": text, "state": self._state})

    def publish_status(self) -> None:
        self._publish({"type": "status", **self.get_status()})


def _answer_text(line) -> str:
    """The written answer card's text from a `computer.commands` line, or ''."""
    if not isinstance(line, str):
        return ""
    stripped = line.lstrip()
    if not stripped.startswith("answer"):
        return ""
    from ..commands import parse_line

    try:
        cmd = parse_line(stripped)
    except Exception:
        return ""
    if cmd is None or cmd.verb not in ("answer", "el_answer"):
        return ""
    return str(cmd.args.get("text") or "").strip()


def _done_summary(notes) -> str:
    """The last non-generic task summary note on `done`, or ''."""
    if not isinstance(notes, list):
        return ""
    for item in reversed(notes):
        if isinstance(item, str):
            text = item.strip()
            if text and text.lower() not in _GENERIC_NOTES:
                return text
    return ""


def _says_yes(text: str) -> bool:
    from ..server.dispatch import drive_answer  # late, as session.py loads it

    return drive_answer(text) is True


async def _stop(session) -> None:
    try:
        await session.stop(reason="Remote emergency stop")
    finally:
        await session.live_stop()  # also when the app is gone and stop could not tell it
