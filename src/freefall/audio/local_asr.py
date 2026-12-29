"""The local Whisper ASR gateway: the LAN box first, its public fallback after.

Neither endpoint is OpenAI ``/v1/audio`` compatible. Both take one multipart
``file`` field at ``/api/transcribe-prompt`` and answer ``{"text": "..."}``.
No ``language`` field is sent: Whisper detects Turkish at 0.98+.

The LAN address is a plain http:// host on the local network, so the URL is
never checked by config.check_base_url (that rule is for providers that carry
keys and screenshots), and no proxy from the environment is used: a proxy
would carry the recording off the network.
"""

from __future__ import annotations

import os
import time

import httpx

from ..config import Config
from .sources import resample
from .stt import LOCAL_RATE, pcm_to_wav, safe_url

URL_ENV = "FREEFALL_LOCAL_ASR_URL"
FALLBACK_ENV = "FREEFALL_LOCAL_ASR_FALLBACK_URL"
KEY_ENV = "FREEFALL_LOCAL_ASR_API_KEY"
DEFAULT_URL = "http://192.168.1.231:8092"
DEFAULT_FALLBACK_URL = "https://asr.turel.se"
# How long the LAN box gets to accept the connection before the public gateway
# is tried; a box that is up answers well inside this, and a box that is off
# would otherwise hold up every utterance.
LAN_CONNECT_S = 1.5
TIMEOUT_S = 20.0


class ASRError(RuntimeError):
    """The transcription service refused the audio or answered unreadably."""


class TurelWhisperSTT:
    """Whisper large-v3-turbo behind http://192.168.1.231:8092 (or its fallback)."""

    name = "local-asr:whisper"
    key_missing = False  # the LAN box and asr.turel.se take no key

    def __init__(self, url: str, fallback_url: str = "", api_key: str | None = None, timeout_s: float = TIMEOUT_S):
        self.url = url.rstrip("/")
        fallback = (fallback_url or "").rstrip("/")
        self.fallback_url = "" if fallback == self.url else fallback
        self._key = api_key or None
        self.timeout_s = timeout_s
        self.last_ms = 0.0
        self.last_url = ""  # which one answered (tests, logs); never holds the key

    def _client(self, connect_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            trust_env=False,  # the box is one hop away; no proxy in between
            follow_redirects=False,
            timeout=httpx.Timeout(self.timeout_s, connect=connect_s),
        )

    def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self._key}"} if self._key else {}

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        pcm = pcm[: len(pcm) & ~1]  # half a sample at the end would make resample raise
        if not pcm:
            return ""
        return await self.transcribe_audio_bytes(
            pcm_to_wav(resample(pcm, rate, LOCAL_RATE), LOCAL_RATE), "audio.wav", "audio/wav"
        )

    async def transcribe_audio_bytes(
        self, data: bytes, filename: str = "audio.wav", content_type: str = "audio/wav"
    ) -> str:
        """Transcribe an upload as it is (WAV, M4A, WebM, Opus, OGG, MP3)."""
        urls = [url for url in (self.url, self.fallback_url) if url]
        if not urls:
            raise ASRError("no local ASR URL: set FREEFALL_LOCAL_ASR_URL")
        t0 = time.perf_counter()
        problems: list[str] = []
        for i, url in enumerate(urls):
            try:
                async with self._client(self.timeout_s if i == len(urls) - 1 else LAN_CONNECT_S) as c:
                    resp = await c.post(
                        f"{url}/api/transcribe-prompt",
                        headers=self._headers(),
                        files={"file": (filename, data, content_type)},
                    )
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                # The type only: the message can quote the key or part of the URL.
                problems.append(f"{safe_url(url)}: {type(exc).__name__}")
                continue  # the LAN box being off is why the fallback exists
            self.last_ms = (time.perf_counter() - t0) * 1000
            self.last_url = url
            if resp.is_redirect or 300 <= resp.status_code < 400:
                raise ASRError(f"ASR at {safe_url(url)} redirected (HTTP {resp.status_code}); not followed")
            if resp.status_code == 429 or resp.status_code >= 500:
                problems.append(f"{safe_url(url)}: HTTP {resp.status_code}")
                continue  # up but busy or broken: the next one may still answer
            if resp.status_code >= 400:
                # The body may echo the audio or the transcript: status only.
                raise ASRError(f"ASR at {safe_url(url)} answered HTTP {resp.status_code}")
            try:
                return (resp.json()["text"] or "").strip()
            except (ValueError, AttributeError, KeyError, TypeError):  # {"error": ...} is not silence
                raise ASRError(f"ASR at {safe_url(url)} returned an unreadable answer") from None
        self.last_ms = (time.perf_counter() - t0) * 1000
        raise ASRError("no ASR answered: " + "; ".join(problems))


def make_local_asr(cfg: Config | None = None) -> TurelWhisperSTT:
    url = os.environ.get(URL_ENV, "").strip()
    if not url and cfg is not None:
        url = cfg.base_url_unchecked("local-asr")
    fallback = os.environ.get(FALLBACK_ENV, DEFAULT_FALLBACK_URL).strip()
    return TurelWhisperSTT(url or DEFAULT_URL, fallback, os.environ.get(KEY_ENV, "").strip() or None)
