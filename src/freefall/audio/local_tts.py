"""Turkish text to speech on the network: Pokka TTS first, Kahya! after.

Pokka (about 0.1 s) needs a key; Kahya! takes none and answers over the
internet too, so it is the fallback when Pokka is unkeyed, busy or down.
Both speak at ``POST {url}/api/tts``, but the request and the reply differ:
Pokka answers the WAV bytes, Kahya! answers ``{"wav_b64": ...}``.
"""

from __future__ import annotations

import asyncio
import base64
import os
import tempfile
import time
from pathlib import Path

import httpx

from ..config import Config
from .stt import safe_url

BACKEND_ENV = "FREEFALL_TTS_BACKEND"
POKKA_URL_ENV = "FREEFALL_POKKA_URL"
POKKA_BACKUPS_ENV = "FREEFALL_POKKA_BACKUP_URLS"
KAHYA_URL_ENV = "FREEFALL_KAHYA_URL"
KAHYA_FALLBACK_ENV = "FREEFALL_KAHYA_FALLBACK_URL"
# The first name is the one config knows (DEFAULT_KEY_ENVS), so redact() scrubs
# its value out of every error the app logs.
POKKA_KEY_ENVS = ("FREEFALL_POKKA_API_KEY", "POKKA_API_KEY")

DEFAULT_POKKA_URL = "http://192.168.1.231:8099"
DEFAULT_POKKA_BACKUPS = ("http://192.168.1.230:8099", "http://192.168.1.192:8099")
DEFAULT_KAHYA_URL = "http://192.168.1.231:7861"
DEFAULT_KAHYA_FALLBACK_URL = "https://tts.turel.se"
MAX_CHARS = 5000  # the gateways' own limit; more is cut, not refused
# A box on the local network that is up answers at once; one that is off must
# not hold up the next URL in the list.
LAN_CONNECT_S = 1.5
TIMEOUT_S = 60.0  # 5000 Turkish characters take a while to render
BACKENDS = ("auto", "pokka", "kahya", "off")
AFPLAY = "/usr/bin/afplay"


class TTSError(RuntimeError):
    """No configured backend spoke the text."""


class LocalTTS:
    def __init__(
        self,
        backend: str = "auto",
        pokka_urls: list[str] | None = None,
        pokka_key: str | None = None,
        kahya_urls: list[str] | None = None,
        timeout_s: float = TIMEOUT_S,
    ):
        self.backend = backend if backend in BACKENDS else "auto"
        self.pokka_urls = _urls(pokka_urls)
        self.kahya_urls = _urls(kahya_urls)
        self._pokka_key = pokka_key or None
        self.timeout_s = timeout_s
        self.last_backend = ""  # which one spoke (tests, logs)
        self.last_ms = 0.0

    def _client(self, connect_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(self.timeout_s, connect=connect_s)
        )

    async def synthesize(self, text: str) -> bytes:
        """Raw WAV bytes of `text`; b"" for no text or backend "off"."""
        text = (text or "").strip()
        if not text or self.backend == "off":
            return b""
        text = text[:MAX_CHARS]
        t0 = time.perf_counter()
        problems: list[str] = []
        if self.backend in {"auto", "pokka"}:
            if self.pokka_urls and self._pokka_key:
                wav = await self._pokka(text, problems)
                if wav:
                    return self._done("pokka", t0, wav)
            elif self.backend == "pokka":
                raise TTSError(f"Pokka needs a key: set {POKKA_KEY_ENVS[0]}")
            # auto with no key: Pokka is skipped, Kahya! speaks
        if self.backend in {"auto", "kahya"}:
            wav = await self._kahya(text, problems)
            if wav:
                return self._done("kahya", t0, wav)
        raise TTSError("no TTS backend spoke the text: " + ("; ".join(problems) or "no URL configured"))

    def _done(self, backend: str, t0: float, wav: bytes) -> bytes:
        self.last_backend = backend
        self.last_ms = (time.perf_counter() - t0) * 1000
        return wav

    async def _pokka(self, text: str, problems: list[str]) -> bytes:
        payload = {"text": text, "lang": "tr", "voice": "tr", "seed": 470, "temp": 0.25, "stream": False}
        for url in self.pokka_urls:
            try:
                # The short wait for the last box too: Kahya! is still to come.
                async with self._client(LAN_CONNECT_S) as c:
                    resp = await c.post(
                        f"{url}/api/tts", json=payload, headers={"authorization": f"Bearer {self._pokka_key}"}
                    )
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                # The type only: the message can quote the key or part of the URL.
                problems.append(f"Pokka {safe_url(url)}: {type(exc).__name__}")
                continue
            if resp.is_redirect or resp.status_code >= 300:
                # shortcut: a 429 moves to the next Pokka box instead of waiting
                # out Retry-After; wait it out when a fifth of the calls are throttled.
                problems.append(f"Pokka {safe_url(url)}: HTTP {resp.status_code}")
                continue
            if _is_wav(resp.content):
                return resp.content
            problems.append(f"Pokka {safe_url(url)}: not a WAV")  # a JSON error with HTTP 200, or nothing
        return b""

    async def _kahya(self, text: str, problems: list[str]) -> bytes:
        payload = {"text": text, "seed": 42, "cfg_value": 2.0, "inference_timesteps": 10, "normalize": True}
        for i, url in enumerate(self.kahya_urls):
            try:
                async with self._client(self.timeout_s if i == len(self.kahya_urls) - 1 else LAN_CONNECT_S) as c:
                    resp = await c.post(f"{url}/api/tts", json=payload)
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                problems.append(f"Kahya {safe_url(url)}: {type(exc).__name__}")
                continue
            if resp.is_redirect or resp.status_code >= 300:
                problems.append(f"Kahya {safe_url(url)}: HTTP {resp.status_code}")
                continue
            try:
                wav = base64.b64decode(resp.json().get("wav_b64") or "", validate=True)
            except (ValueError, AttributeError, TypeError):
                problems.append(f"Kahya {safe_url(url)}: unreadable answer")
                continue
            if not _is_wav(wav):
                problems.append(f"Kahya {safe_url(url)}: not a WAV")
                continue
            return wav
        return b""

    async def play_macos(self, wav_bytes: bytes) -> None:
        """Play `wav_bytes` through afplay; the temporary file never outlives the call."""
        if not wav_bytes:
            return
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="freefall-tts-")  # 0600
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav_bytes)
            proc = await asyncio.create_subprocess_exec(AFPLAY, path)
            try:
                code = await proc.wait()
            except asyncio.CancelledError:
                proc.kill()  # cancelled speech stops, it does not play to the end
                await proc.wait()
                raise
            if code:
                raise TTSError(f"afplay could not play the audio (exit {code})")
        finally:
            Path(path).unlink(missing_ok=True)


def _is_wav(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _urls(urls: list[str] | None) -> list[str]:
    """The URLs as written, trimmed, without repeats and without empties."""
    out: list[str] = []
    for url in urls or []:
        url = (url or "").strip().rstrip("/")
        if url and url not in out:
            out.append(url)
    return out


def _configured(cfg: Config | None, vendor: str) -> str:
    return cfg.base_url_unchecked(vendor) if cfg is not None else ""


def make_local_tts(cfg: Config | None = None) -> LocalTTS:
    backend = os.environ.get(BACKEND_ENV, "auto").strip().lower() or "auto"
    if backend not in BACKENDS:
        raise TTSError(f"unknown TTS backend {backend!r}: use {', '.join(BACKENDS)}")
    backups = os.environ.get(POKKA_BACKUPS_ENV)
    if backups is None:
        backups = ",".join(DEFAULT_POKKA_BACKUPS)  # $POKKA_BACKUP_URLS empty: none
    pokka = [os.environ.get(POKKA_URL_ENV) or _configured(cfg, "pokka-tts") or DEFAULT_POKKA_URL, *backups.split(",")]
    kahya = [
        os.environ.get(KAHYA_URL_ENV) or _configured(cfg, "kahya-tts") or DEFAULT_KAHYA_URL,
        os.environ.get(KAHYA_FALLBACK_ENV, DEFAULT_KAHYA_FALLBACK_URL),
    ]
    key = next((key for name in POKKA_KEY_ENVS if (key := os.environ.get(name, "").strip())), None)
    return LocalTTS(backend, pokka, key, kahya)
