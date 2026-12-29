"""The Whisper ASR gateway and the Turkish TTS backends.

audio/local_asr.py speaks to http://192.168.1.231:8092 (asr.turel.se after
it) and audio/local_tts.py to Pokka TTS then Kahya!. Neither is OpenAI
/v1/audio compatible, so each test answers the real request shapes through an
httpx mock transport: no box on the network is reached.
"""

import asyncio
import base64
import json
import os

import httpx
import pytest

from freefall import cli
from freefall.audio import local_tts
from freefall.audio.local_asr import ASRError, DEFAULT_FALLBACK_URL, TurelWhisperSTT, make_local_asr
from freefall.audio.local_tts import LocalTTS, TTSError, make_local_tts
from freefall.audio.stt import make_stt
from freefall.config import DEFAULT_BASE_URLS, DEFAULT_KEY_ENVS, Config

LAN_ASR = "http://192.168.1.231:8092"
PUBLIC_ASR = "https://asr.turel.se"
LAN_POKKA = "http://192.168.1.231:8099"
SPARE_POKKA = "http://192.168.1.230:8099"
LAN_KAHYA = "http://192.168.1.231:7861"
PUBLIC_KAHYA = "https://tts.turel.se"
# A WAV header as far as anything here looks at it: RIFF, WAVE, 16 kHz mono.
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(16) + b"\x80\x3e\x00\x00" + bytes(8)


def patch_client(monkeypatch, cls, handler):
    """Answer every request of `cls` from `handler`, as httpx.MockTransport does."""

    def client(self, connect_s):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

    monkeypatch.setattr(cls, "_client", client)


def asr(handler, monkeypatch, key=None):
    stt = TurelWhisperSTT(LAN_ASR, PUBLIC_ASR, key)
    patch_client(monkeypatch, TurelWhisperSTT, handler)
    return stt


# ------------------------------------------------------------- the ASR gateway
def test_pcm_goes_up_as_a_16k_wav_without_a_language_field(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = request.content
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"text": "  Merhaba dünya.  "})

    stt = asr(handler, monkeypatch)
    # 0.2 s of 24 kHz PCM: the gateway takes 16 kHz and resamples nothing itself.
    text = asyncio.run(stt.transcribe(b"\x00\x00" * 4800, 24000))

    assert text == "Merhaba dünya."
    assert seen["url"] == f"{LAN_ASR}/api/transcribe-prompt"
    assert seen["auth"] == "" and stt.key_missing is False
    assert b'name="file"' in seen["body"] and b'filename="audio.wav"' in seen["body"]
    assert b'name="language"' not in seen["body"]  # Whisper detects Turkish
    start = seen["body"].index(b"RIFF")
    assert int.from_bytes(seen["body"][start + 24 : start + 28], "little") == 16000
    assert stt.last_url == LAN_ASR and stt.last_ms > 0


def test_audio_bytes_go_up_unchanged_for_an_iphone_upload(monkeypatch):
    seen = {}

    def handler(request):
        seen["body"] = request.content
        return httpx.Response(200, json={"text": "tamam"})

    stt = asr(handler, monkeypatch)
    m4a = b"\x00\x00\x00\x18ftypM4A " + bytes(64)
    assert asyncio.run(stt.transcribe_audio_bytes(m4a, "note.m4a", "audio/m4a")) == "tamam"
    assert m4a in seen["body"] and b'filename="note.m4a"' in seen["body"]


def test_the_public_gateway_speaks_when_the_lan_box_is_off(monkeypatch):
    tried = []

    def handler(request):
        tried.append(str(request.url))
        if str(request.url).startswith(LAN_ASR):
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"text": "aç"})

    stt = asr(handler, monkeypatch)

    assert asyncio.run(stt.transcribe(b"\x00\x00" * 160, 16000)) == "aç"
    assert tried == [f"{LAN_ASR}/api/transcribe-prompt", f"{PUBLIC_ASR}/api/transcribe-prompt"]
    assert stt.last_url == PUBLIC_ASR


def test_no_gateway_raises_with_the_hosts_and_never_the_key(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    stt = asr(handler, monkeypatch, key="s3cret-asr-value")
    with pytest.raises(ASRError) as exc:
        asyncio.run(stt.transcribe(b"\x00\x00" * 160, 16000))

    assert "192.168.1.231:8092" in str(exc.value) and "asr.turel.se" in str(exc.value)
    assert "s3cret-asr-value" not in str(exc.value)
    assert stt.last_ms > 0


def test_a_configured_key_goes_up_as_a_bearer(monkeypatch):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"text": ""})

    asyncio.run(asr(handler, monkeypatch, key="core-key").transcribe(b"\x00\x00" * 160, 16000))
    assert seen["auth"] == "Bearer core-key"


@pytest.mark.parametrize("status", [302, 500])
def test_a_redirect_or_an_error_says_the_status_and_nothing_else(monkeypatch, status):
    def handler(request):
        return httpx.Response(status, text="the transcript and the key")

    stt = asr(handler, monkeypatch, key="s3cret-asr-value")
    with pytest.raises(ASRError) as exc:
        asyncio.run(stt.transcribe(b"\x00\x00" * 160, 16000))

    assert str(status) in str(exc.value)
    assert "transcript" not in str(exc.value) and "s3cret-asr-value" not in str(exc.value)


def test_an_unreadable_answer_raises(monkeypatch):
    def handler(request):
        return httpx.Response(200, text="<html>hello</html>")

    with pytest.raises(ASRError, match="unreadable"):
        asyncio.run(asr(handler, monkeypatch).transcribe(b"\x00\x00" * 160, 16000))


def test_make_local_asr_reads_the_environment(monkeypatch):
    monkeypatch.setenv("FREEFALL_LOCAL_ASR_URL", "http://10.0.0.9:9000/")
    monkeypatch.setenv("FREEFALL_LOCAL_ASR_FALLBACK_URL", "https://asr.example")
    monkeypatch.setenv("FREEFALL_LOCAL_ASR_API_KEY", "core-key")
    stt = make_local_asr(Config())

    assert stt.url == "http://10.0.0.9:9000"
    assert stt.fallback_url == "https://asr.example"
    assert stt._headers() == {"authorization": "Bearer core-key"}
    assert stt.name == "local-asr:whisper" and stt.last_ms == 0.0


def test_make_local_asr_defaults_to_the_lan_box_and_its_public_gateway(monkeypatch):
    for name in ("FREEFALL_LOCAL_ASR_URL", "FREEFALL_LOCAL_ASR_FALLBACK_URL", "FREEFALL_LOCAL_ASR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    stt = make_local_asr(Config())

    assert stt.url == LAN_ASR == DEFAULT_BASE_URLS["local-asr"]
    assert stt.fallback_url == DEFAULT_FALLBACK_URL
    assert stt._headers() == {} and stt.key_missing is False


def test_config_lists_the_gateway_and_the_pokka_key():
    assert DEFAULT_BASE_URLS["local-asr"] == LAN_ASR
    assert DEFAULT_KEY_ENVS["local-asr"] == ["FREEFALL_LOCAL_ASR_API_KEY"]
    assert DEFAULT_KEY_ENVS["pokka-tts"] == ["FREEFALL_POKKA_API_KEY", "POKKA_API_KEY"]


@pytest.mark.parametrize("spec", ["local-asr:whisper", "turel-whisper:large-v3-turbo"])
def test_make_stt_builds_the_gateway(spec):
    assert isinstance(make_stt(spec, Config()), TurelWhisperSTT)


# ---------------------------------------------------------------- the TTS pair
def pokka_tts(handler, monkeypatch, key="pokka-key"):
    tts = LocalTTS("auto", [LAN_POKKA, SPARE_POKKA], key, [LAN_KAHYA, PUBLIC_KAHYA])
    patch_client(monkeypatch, LocalTTS, handler)
    return tts


def test_pokka_speaks_first_with_its_own_settings(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["json"] = json.loads(request.content)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, content=WAV, headers={"content-type": "audio/wav"})

    tts = pokka_tts(handler, monkeypatch)
    wav = asyncio.run(tts.synthesize("  Merhaba, nasılsın?  "))

    assert wav == WAV and tts.last_backend == "pokka" and tts.last_ms > 0
    assert seen["url"] == f"{LAN_POKKA}/api/tts"
    assert seen["json"] == {
        "text": "Merhaba, nasılsın?",
        "lang": "tr",
        "voice": "tr",
        "seed": 470,
        "temp": 0.25,
        "stream": False,
    }
    assert seen["auth"] == "Bearer pokka-key"


def test_a_throttled_pokka_moves_to_the_next_box(monkeypatch):
    tried = []

    def handler(request):
        tried.append(str(request.url))
        if str(request.url).startswith(LAN_POKKA):
            return httpx.Response(429, headers={"retry-after": "2"})
        return httpx.Response(200, content=WAV)

    wav = asyncio.run(pokka_tts(handler, monkeypatch).synthesize("Merhaba"))

    assert wav == WAV
    assert tried == [f"{LAN_POKKA}/api/tts", f"{SPARE_POKKA}/api/tts"]


def test_kahya_speaks_without_a_pokka_key(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["json"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"wav_b64": base64.b64encode(WAV).decode(), "sample_rate": 48000})

    tts = pokka_tts(handler, monkeypatch, key=None)
    wav = asyncio.run(tts.synthesize("Merhaba"))

    assert wav == WAV and tts.last_backend == "kahya"
    assert seen["url"] == f"{LAN_KAHYA}/api/tts" and seen["auth"] is None
    assert seen["json"] == {
        "text": "Merhaba",
        "seed": 42,
        "cfg_value": 2.0,
        "inference_timesteps": 10,
        "normalize": True,
    }


def test_kahya_reaches_the_internet_when_the_lan_box_is_off(monkeypatch):
    tried = []

    def handler(request):
        tried.append(str(request.url))
        if str(request.url).startswith(LAN_KAHYA):
            raise httpx.ConnectTimeout("no answer", request=request)
        return httpx.Response(200, json={"wav_b64": base64.b64encode(WAV).decode()})

    wav = asyncio.run(pokka_tts(handler, monkeypatch, key=None).synthesize("Merhaba"))

    assert wav == WAV
    assert tried == [f"{LAN_KAHYA}/api/tts", f"{PUBLIC_KAHYA}/api/tts"]


def test_an_answer_that_is_not_a_wav_is_refused(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={"wav_b64": base64.b64encode(b"an mp3, maybe").decode()})

    with pytest.raises(TTSError, match="not a WAV"):
        asyncio.run(pokka_tts(handler, monkeypatch, key=None).synthesize("Merhaba"))


def test_pokka_only_asks_for_a_key_and_reports_every_box(monkeypatch):
    def handler(request):
        return httpx.Response(503)

    tts = LocalTTS("pokka", [LAN_POKKA, SPARE_POKKA], None, [LAN_KAHYA])
    with pytest.raises(TTSError, match="FREEFALL_POKKA_API_KEY"):
        asyncio.run(tts.synthesize("Merhaba"))

    tts = pokka_tts(handler, monkeypatch)
    tts.backend = "pokka"
    with pytest.raises(TTSError) as exc:
        asyncio.run(tts.synthesize("Merhaba"))
    assert "192.168.1.231:8099" in str(exc.value) and "192.168.1.230:8099" in str(exc.value)
    assert "pokka-key" not in str(exc.value)
    assert tts.last_backend == ""


def test_off_and_empty_text_answer_nothing_and_send_nothing(monkeypatch):
    def handler(request):  # noqa: ARG001 - any call is a failure
        raise AssertionError("no backend may be called")

    tts = pokka_tts(handler, monkeypatch)
    assert asyncio.run(tts.synthesize("   ")) == b""
    tts.backend = "off"
    assert asyncio.run(tts.synthesize("Merhaba")) == b""
    assert tts.last_backend == ""


def test_text_is_cut_at_the_gateway_limit(monkeypatch):
    seen = {}

    def handler(request):
        seen["json"] = json.loads(request.content)
        return httpx.Response(200, content=WAV)

    asyncio.run(pokka_tts(handler, monkeypatch).synthesize("a" * 6000))
    assert len(seen["json"]["text"]) == local_tts.MAX_CHARS == 5000


def test_play_writes_a_private_file_and_removes_it(monkeypatch):
    seen = {}

    class Proc:
        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        path = args[1]
        seen["program"] = args[0]
        seen["mode"] = os.stat(path).st_mode & 0o777
        seen["data"] = open(path, "rb").read()
        seen["path"] = path
        return Proc()

    monkeypatch.setattr(local_tts.asyncio, "create_subprocess_exec", fake_exec)
    asyncio.run(LocalTTS().play_macos(WAV))

    assert seen["program"] == "/usr/bin/afplay"
    assert seen["mode"] == 0o600 and seen["data"] == WAV
    assert not os.path.exists(seen["path"])


def test_make_local_tts_reads_the_environment(monkeypatch):
    monkeypatch.setenv("FREEFALL_TTS_BACKEND", "KAHYA")
    monkeypatch.setenv("FREEFALL_POKKA_URL", "http://10.0.0.4:8099/")
    monkeypatch.setenv("FREEFALL_POKKA_BACKUP_URLS", "http://10.0.0.5:8099, ,http://10.0.0.6:8099")
    monkeypatch.setenv("POKKA_API_KEY", "second-name-key")
    monkeypatch.delenv("FREEFALL_POKKA_API_KEY", raising=False)
    for name in ("FREEFALL_KAHYA_URL", "FREEFALL_KAHYA_FALLBACK_URL"):
        monkeypatch.delenv(name, raising=False)

    tts = make_local_tts(Config())

    assert tts.backend == "kahya"
    assert tts.pokka_urls == ["http://10.0.0.4:8099", "http://10.0.0.5:8099", "http://10.0.0.6:8099"]
    assert tts.kahya_urls == [LAN_KAHYA, PUBLIC_KAHYA]
    assert tts._pokka_key == "second-name-key"


def test_an_unknown_tts_backend_is_refused(monkeypatch):
    monkeypatch.setenv("FREEFALL_TTS_BACKEND", "zonos")
    with pytest.raises(TTSError, match="unknown TTS backend"):
        make_local_tts()


# ------------------------------------------------------------ review regressions
@pytest.mark.parametrize("status", [429, 503])
def test_a_busy_or_broken_lan_gateway_moves_to_the_public_one(monkeypatch, status):
    def handler(request):
        if str(request.url).startswith(LAN_ASR):
            return httpx.Response(status)
        return httpx.Response(200, json={"text": "tamam"})

    stt = asr(handler, monkeypatch)
    assert asyncio.run(stt.transcribe(b"\x00\x00" * 160, 16000)) == "tamam"
    assert stt.last_url == PUBLIC_ASR


@pytest.mark.parametrize("answer", [{"error": "out of memory"}, ["text"], {"text": 5}])
def test_an_asr_error_with_http_200_is_not_silence(monkeypatch, answer):
    with pytest.raises(ASRError, match="unreadable"):
        asyncio.run(asr(lambda _: httpx.Response(200, json=answer), monkeypatch).transcribe(b"\x00\x00" * 160, 16000))


def test_half_a_sample_is_dropped_and_no_audio_is_not_sent(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"text": "tamam"})

    stt = asr(handler, monkeypatch)
    assert asyncio.run(stt.transcribe(b"\x00" * 961, 24000)) == "tamam"
    assert asyncio.run(stt.transcribe(b"", 24000)) == asyncio.run(stt.transcribe(b"\x00", 24000)) == ""
    assert len(calls) == 1


def test_a_bad_url_is_skipped_and_its_password_is_not_shown():
    bad = "http://user:hunter2/x@box"  # httpx: Invalid port: 'hunter2'
    with pytest.raises(ASRError) as asr_error:
        asyncio.run(TurelWhisperSTT(bad).transcribe(b"\x00\x00" * 160, 16000))
    with pytest.raises(TTSError) as tts_error:
        asyncio.run(LocalTTS("auto", [bad], "pokka-key", [bad]).synthesize("Merhaba"))
    assert "hunter2" not in str(asr_error.value) + str(tts_error.value)


@pytest.mark.parametrize("body", [b'{"error": "model loading"}', b"", b"RIFF"])
def test_a_pokka_answer_that_is_not_a_wav_moves_to_kahya(monkeypatch, body):
    def handler(request):
        if ":8099" in str(request.url):
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={"wav_b64": base64.b64encode(WAV).decode()})

    tts = pokka_tts(handler, monkeypatch)
    assert asyncio.run(tts.synthesize("Merhaba")) == WAV and tts.last_backend == "kahya"


def test_a_kahya_answer_of_the_wrong_type_is_unreadable(monkeypatch):
    with pytest.raises(TTSError, match="unreadable"):
        asyncio.run(
            pokka_tts(lambda _: httpx.Response(200, json={"wav_b64": 5}), monkeypatch, key=None).synthesize("Merhaba")
        )


def test_every_pokka_box_gets_the_short_connect_wait(monkeypatch):
    waits = []

    def client(self, connect_s):
        waits.append(connect_s)
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503)))

    monkeypatch.setattr(LocalTTS, "_client", client)
    with pytest.raises(TTSError):
        asyncio.run(LocalTTS("auto", [LAN_POKKA, SPARE_POKKA], "pokka-key", [LAN_KAHYA, PUBLIC_KAHYA]).synthesize("a"))
    assert waits == [1.5, 1.5, 1.5, local_tts.TIMEOUT_S]  # only the last URL of all waits long


def test_a_pasted_key_loses_its_newline(monkeypatch):
    monkeypatch.setenv("FREEFALL_LOCAL_ASR_API_KEY", " core-key\n")
    monkeypatch.setenv("FREEFALL_POKKA_API_KEY", " \n")
    monkeypatch.setenv("POKKA_API_KEY", "pokka-key\n")
    assert make_local_asr(Config())._headers() == {"authorization": "Bearer core-key"}
    assert make_local_tts(Config())._pokka_key == "pokka-key"


def fake_player(monkeypatch, wait):
    seen = {"killed": False}

    class Proc:
        def kill(self):
            seen["killed"] = True

        async def wait(self):
            return -9 if seen["killed"] else await wait()

    async def fake_exec(*args):
        seen["path"] = args[1]
        return Proc()

    monkeypatch.setattr(local_tts.asyncio, "create_subprocess_exec", fake_exec)
    return seen


def test_cancelled_speech_stops_the_player_and_removes_the_file(monkeypatch):
    seen = fake_player(monkeypatch, lambda: asyncio.sleep(30))

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(LocalTTS().play_macos(WAV), 0.05)

    asyncio.run(go())
    assert seen["killed"] and not os.path.exists(seen["path"])


def test_a_failed_player_is_reported(monkeypatch):
    seen = fake_player(monkeypatch, lambda: asyncio.sleep(0, 1))
    with pytest.raises(TTSError, match="exit 1"):
        asyncio.run(LocalTTS().play_macos(WAV))
    assert not os.path.exists(seen["path"])


@pytest.mark.parametrize("spec", ["local-asr:whisper", "turel-whisper:large-v3-turbo"])
def test_doctor_names_both_gateways_and_asks_for_nothing(monkeypatch, spec):
    for name in ("FREEFALL_LOCAL_ASR_URL", "FREEFALL_LOCAL_ASR_BASE_URL", "FREEFALL_LOCAL_ASR_FALLBACK_URL"):
        monkeypatch.delenv(name, raising=False)
    line, fix = cli.voice_check(Config(stt=spec))
    assert fix is None and f"{LAN_ASR}, then {PUBLIC_ASR}" in line


@pytest.mark.parametrize("spec", ["local-asr", "local-asr:whisper", "turel-whisper"])
def test_serve_notes_treats_local_asr_as_keyless(monkeypatch, spec):
    monkeypatch.delenv("FREEFALL_LOCAL_ASR_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    assert cli._key_vendor(spec) is None
    notes = cli.serve_notes(Config(provider="deepseek:deepseek-flash", decider="local", stt=spec))
    assert not any("has no key" in n and spec in n for n in notes)
    assert not any("deepseek:asr" in n for n in notes)
