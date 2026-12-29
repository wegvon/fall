"""Turkish instant commands (tr_commands.py): one local match, no model, and
the same `instant.Intent` the English phrases produce, so the safety gate and
mode decide them like any line. Anything that reads like a multi-step task
stays with the planner. Also the Turkish stop words and the prompt hint."""

import asyncio
import unicodedata

import pytest
from brain_host import as_brain_host

from freefall import instant, tr_commands
from freefall.audio.utterance import is_stop, is_stop_tail
from freefall.brain.prompt import TURKISH_MIX_PROMPT, system_prompt
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.instant import DEFAULT_NOTCHES, NOTCH_PX, Intent
from freefall.safety.gate import CLOSE_REASON, SafetyGate

NOW = 1000.0
RECENT_SCROLL = (NOW - 2.0, 0, 360)  # (time, dx, dy) of the last scroll


# ------------------------------------------------------------------ the letters
@pytest.mark.parametrize(
    "text, want",
    [
        ("İNDİRİLENLER", "indirilenler"),  # İ is not a lower-case ASCII i
        ("IPTAL", "ıptal"),  # I is the dotless ı, not an i
        ("İstanbul", "istanbul"),
        ("AŞAĞI KAYDIR", "aşağı kaydır"),
    ],
)
def test_tr_lower_folds_the_turkish_i(text, want):
    assert tr_commands.tr_lower(text) == want


def test_an_nfd_dotted_capital_i_still_matches():
    """Dictation and some keyboards send decomposed accents (a + combining
    mark): "İ" arrives as I + U+0307 and must still read as a phrase."""
    decomposed = unicodedata.normalize("NFD", "İndirilenler klasörünü aç")
    assert decomposed != unicodedata.normalize("NFC", decomposed)
    got = tr_commands.match_tr(decomposed)
    assert got == Intent("open", text="Downloads")


# ---------------------------------------------------------------------- scroll
@pytest.mark.parametrize(
    "text, notches",
    [
        ("aşağı kaydır", DEFAULT_NOTCHES),
        ("aşağıya kaydır", DEFAULT_NOTCHES),
        ("yukarı kaydır", -DEFAULT_NOTCHES),
        ("yukarıya kaydır", -DEFAULT_NOTCHES),
        ("Aşağı kaydır!", DEFAULT_NOTCHES),
        ("lütfen aşağı kaydır", DEFAULT_NOTCHES),
        ("biraz aşağı kaydır", 1),
        ("aşağı biraz kaydır", 1),
        ("çok aşağı kaydır", 8),
        ("yukarı çok kaydır", -8),
        ("5 satır aşağı kaydır", 5),
        ("aşağı 5 kaydır", 5),
        ("30 satır yukarı kaydır", -30),
    ],
)
def test_a_scroll_becomes_notches_of_the_frame(text, notches):
    got = tr_commands.match_tr(text)
    assert got is not None and got.kind == "scroll" and got.pages == 0.0, text
    assert got.dy == notches * NOTCH_PX, text


@pytest.mark.parametrize("text", ["0 satır aşağı kaydır", "31 satır aşağı kaydır", "aşağı kaydırma", "kaydır aşağı"])
def test_a_scroll_outside_the_limits_goes_to_the_model(text):
    assert tr_commands.match_tr(text) is None


@pytest.mark.parametrize(
    "text, pages",
    [
        ("bir sayfa aşağı", 1.0),
        ("bir sayfa yukarı", -1.0),
        ("aşağı bir sayfa", 1.0),
        ("yukarı bir sayfa", -1.0),
        ("2 sayfa aşağı", 2.0),
        ("yarım sayfa aşağı", 0.5),
        ("yarım sayfa yukarı", -0.5),
        ("sonraki sayfa", 1.0),
        ("önceki sayfa", -1.0),
    ],
)
def test_a_page_is_a_share_of_the_frame(text, pages):
    got = tr_commands.match_tr(text)
    assert got is not None and got.kind == "scroll" and got.dy == 0, text
    assert got.pages == pages, text


def test_a_page_past_the_limit_goes_to_the_model():
    assert tr_commands.match_tr("11 sayfa aşağı") is None


# ---------------------------------------------------------------------- repeat
def test_repeat_and_a_little_more_need_a_scroll_just_before():
    assert tr_commands.match_tr("tekrarla", last_scroll=RECENT_SCROLL, now=NOW) == Intent("repeat", dx=0, dy=360)
    assert tr_commands.match_tr("biraz daha", last_scroll=RECENT_SCROLL, now=NOW) == Intent(
        "repeat", dx=0, dy=360, scale=0.5
    )


@pytest.mark.parametrize("text", ["tekrarla", "bir daha", "tekrar", "devam et", "daha kaydır", "biraz daha"])
def test_a_repeat_without_a_recent_scroll_is_not_a_command(text):
    assert tr_commands.match_tr(text, last_scroll=(NOW - 20.0, 0, 360), now=NOW) is None
    assert tr_commands.match_tr(text) is None


def test_one_more_page_repeats_a_recent_scroll_and_is_a_page_otherwise():
    assert tr_commands.match_tr("bir sayfa daha", last_scroll=RECENT_SCROLL, now=NOW) == Intent("repeat", dx=0, dy=360)
    assert tr_commands.match_tr("bir sayfa daha") == Intent("scroll", pages=1.0)


# ------------------------------------------------------------------ shortcuts
MAC = {
    "yeni sekme": ("cmd", "t"),
    "sekmeyi kapat": ("cmd", "w"),
    "yenile": ("cmd", "r"),
    "sayfada bul": ("cmd", "f"),
    "geri git": ("cmd", "["),
    "ileri git": ("cmd", "]"),
    "geri al": ("cmd", "z"),
    "yakınlaştır": ("cmd", "="),
    "uzaklaştır": ("cmd", "-"),
}
OTHER = {
    "yeni sekme": ("control", "t"),
    "sekmeyi kapat": ("control", "w"),
    "yenile": ("control", "r"),
    "sayfada bul": ("control", "f"),
    "geri git": ("alt", "left"),
    "ileri git": ("alt", "right"),
    "geri al": ("control", "z"),
    "yakınlaştır": ("control", "="),
    "uzaklaştır": ("control", "-"),
}
PHRASES = [
    ("yeni sekme", "yeni sekme"),
    ("yeni sekme aç", "yeni sekme"),
    ("sekmeyi kapat", "sekmeyi kapat"),
    ("sekme kapat", "sekmeyi kapat"),
    ("bu sekmeyi kapat", "sekmeyi kapat"),
    ("yenile", "yenile"),
    ("sayfayı yenile", "yenile"),
    ("sayfada bul", "sayfada bul"),
    ("sayfada ara", "sayfada bul"),
    ("geri git", "geri git"),
    ("önceki sayfaya git", "geri git"),
    ("ileri git", "ileri git"),
    ("geri al", "geri al"),
    ("bunu geri al", "geri al"),
    ("yakınlaştır", "yakınlaştır"),
    ("uzaklaştır", "uzaklaştır"),
]


@pytest.mark.parametrize("text, name", PHRASES)
def test_a_shortcut_is_one_chord_on_each_platform(text, name):
    mac = tr_commands.match_tr(text, platform="macos", app="Safari")
    win = tr_commands.match_tr(text, platform="windows", app="chrome.exe")
    assert mac is not None and mac.kind == "press" and mac.keys == MAC[name], text
    assert win is not None and win.kind == "press" and win.keys == OTHER[name], text


@pytest.mark.parametrize(
    "text",
    ["yeni sekme", "yeni sekme aç", "sekmeyi kapat", "yenile", "sayfada bul", "sayfada ara", "geri git", "ileri git"],
)
def test_a_browser_chord_is_not_one_elsewhere(text):
    """cmd+w closes a document in other apps: those phrases go to the model,
    and "yeni sekme aç" is not the name of an app either."""
    assert tr_commands.match_tr(text, platform="macos", app="Notes") is None
    assert tr_commands.match_tr(text, platform="macos", app=None) is None


@pytest.mark.parametrize("app", [None, "com.apple.Safari", "com.apple.TextEdit"])
def test_the_close_tab_chord_still_asks_at_the_gate(monkeypatch, app):
    """The app in front can change after the match: cmd+w is confirmed anyway."""
    as_brain_host(monkeypatch, "macos")
    cmd = parse_line(instant.plan(tr_commands.match_tr("sekmeyi kapat", platform="macos", app="Safari"), 100, 100)[0])
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos", confirmations=False)

    async def verdict():
        v = await gate.assess(cmd, None, "Task: sekmeyi kapat\nRecent: ", app=app, held=())
        return await gate.finalize(cmd, v)

    v = asyncio.run(verdict())
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON)


def test_tab_zoom_undo_and_screenshot():
    assert tr_commands.match_tr("sonraki sekme") == Intent("press", keys=("control", "tab"))
    assert tr_commands.match_tr("sonraki sekmeye geç") == Intent("press", keys=("control", "tab"))
    assert tr_commands.match_tr("önceki sekme") == Intent("press", keys=("control", "shift", "tab"))
    assert tr_commands.match_tr("önceki sekmeye geç") == Intent("press", keys=("control", "shift", "tab"))
    assert tr_commands.match_tr("ekran görüntüsü", platform="macos") == Intent("press", keys=("cmd", "shift", "3"))
    assert tr_commands.match_tr("ekran görüntüsü al", platform="windows") is None


# ---------------------------------------------------------------------- clicks
def test_clicks():
    assert tr_commands.match_tr("tıkla") == Intent("click")
    assert tr_commands.match_tr("buraya tıkla") == Intent("click")
    assert tr_commands.match_tr("çift tıkla") == Intent("click", count=2)
    assert tr_commands.match_tr("sağ tıkla") == Intent("click", button="right")


# ------------------------------------------------------------------------ open
@pytest.mark.parametrize(
    "text, want",
    [
        ("Safari aç", "Safari"),
        ("aç Safari", "Safari"),
        ("Safari'yi aç", "Safari"),  # apostrophe + accusative
        ("Chrome'u aç", "Chrome"),
        ("Slack'i aç", "Slack"),
        ("Spotify'ı aç", "Spotify"),
        ("Terminal aç", "Terminal"),
        ("Hesap makinesini aç", "Calculator"),
        ("Notları aç", "Notes"),
        ("Takvimi aç", "Calendar"),
        ("Ayarları aç", "System Settings"),
        ("Sistem ayarlarını aç", "System Settings"),
        ("Tarayıcıyı aç", "Safari"),
        ("İndirilenler klasörünü aç", "Downloads"),
        ("İndirilenler aç", "Downloads"),
        ("Masaüstünü aç", "Desktop"),
        ("Belgeleri aç", "Documents"),
        ("Uygulamaları aç", "Applications"),
        ("github.com aç", "https://github.com"),
        ("https://github.com aç", "https://github.com"),
        ("github.com aç.", "https://github.com"),
        ("https://github.com aç.", "https://github.com"),
        ("github.com/Foo/Bar aç", "https://github.com/Foo/Bar"),  # a path keeps its case
        ("GITHUB.COM aç", "https://GITHUB.COM"),
        # ’ as macOS types it, and a capital I that is not a Turkish ı
        ("Safari’yi aç", "Safari"),
        ("LİNKEDİN’İ AÇ", "LinkedIn"),
        ("LinkedIn'i aç", "LinkedIn"),
        ("IntelliJ IDEA'yı aç", "IntelliJ IDEA"),
        ("SPOTIFY'I AÇ", "Spotify"),
    ],
)
def test_open_maps_turkish_names_suffixes_and_addresses(text, want):
    assert tr_commands.match_tr(text, platform="macos") == Intent("open", text=want)
    nfd = unicodedata.normalize("NFD", text)
    assert tr_commands.match_tr(nfd, platform="macos") == Intent("open", text=want)


def test_a_mac_app_is_not_opened_on_another_platform():
    for text in ("Tarayıcıyı aç", "Ayarları aç", "Notları aç", "Safari'yi aç"):
        assert tr_commands.match_tr(text, platform="windows") is None, text
    assert tr_commands.match_tr("Hesap makinesini aç", platform="windows") == Intent("open", text="Calculator")


@pytest.mark.parametrize(
    "text",
    [
        # a second clause or verb, a locative or two nouns: a task, not a command
        "Chrome'da GitHub'ı aç, son PR'a bak",
        "Mail'i aç ve son mesajı oku",
        "Chrome'da GitHub'ı aç",
        "Chrome'da aç",
        "önce GitHub'ı aç sonra PR'a bak",
        "aşağı kaydır ve tıkla",
        "Spotify'da şarkı ara",
        "notes'a yaz",
        "dosyayı sil",
        # quoted words are text to act on, never a command
        "'tıkla'",
        '"yenile"',
        # not a name an app has
        "yeni pencere aç",
        "bir şey aç",
        "zamanlayıcıyı durdur",
        "Safari'de ayarlara git",
        "Chrome’da GitHub’ı aç",
        "Safari'yi kapat Chrome'u aç",
        "safari kapat chrome aç",
        # "aç" as turn on, play, turn up
        "sesi aç",
        "müzik aç",
        "ışığı aç",
        "Wi-Fi'yi aç",
        "Bluetooth'u aç",
        "karanlık modu aç",
        # something on the screen, not an app
        "ilk sonucu aç",
        "son PR'ı aç",
        "link'i aç",
        "yeni not aç",
        "yeni sekmede GitHub'ı aç",
        "safaride github aç",
        "main.py aç",
        "todo: rapor aç",
        # minimize and zoom in the Window menu; the next page of results
        "küçült",
        "büyüt",
        "sonraki sayfaya git",
    ],
)
def test_a_task_stays_with_the_planner(text):
    assert tr_commands.match_tr(text, platform="macos", app="Safari") is None
    assert instant.match(text, platform="macos", app="Safari") is None


# ------------------------------------------------------------------ the hook
def test_instant_match_falls_through_to_turkish():
    assert instant.match("aşağı kaydır") == Intent("scroll", dy=DEFAULT_NOTCHES * NOTCH_PX)
    assert instant.match("yeni sekme", platform="macos", app="Safari") == Intent("press", keys=("cmd", "t"))


def test_english_still_matches_first_and_keeps_its_spelling():
    assert instant.match("scroll down") == Intent("scroll", dy=DEFAULT_NOTCHES * NOTCH_PX)
    assert instant.match("open Safari") == Intent("open", text="Safari")


# ------------------------------------------------------- stop words, prompt
@pytest.mark.parametrize(
    "text",
    [
        "Dur.",
        "Durdur!",
        "Dur artık",
        "DUR ARTIK",
        "İptal",
        "IPTAL",
        "İptal et",
        "Vazgeç",
        "Bırak",
        "BIRAK",
        "Kes",
        "Yeter",
        "Bekle",
        "lütfen dur",
        "dur lütfen",
        "hey fall, dur",
    ],
)
def test_a_turkish_stop_is_a_stop(text):
    assert is_stop(text)


@pytest.mark.parametrize(
    "text",
    [
        "bekleme odası",
        "dur tahmin et",
        "fall asleep",
        "kes sesini aç",
        "Yeterince iyi",
        "5 saniye bekle",
        "zamanlayıcıyı durdur",
        "siparişi iptal et",
        "yeter ki aç",
    ],
)
def test_a_turkish_sentence_about_stopping_is_not_a_stop(text):
    assert not is_stop(text)


@pytest.mark.parametrize(
    "text, last, stop",
    [
        ("zamanlayıcıyı durdur", " durdur", False),
        ("5 saniye bekle.", " bekle.", False),
        ("bir dakika, dur", " dur", True),
        ("durdur", "durdur", True),
        ("wait stop", " stop", True),
    ],
)
def test_the_last_live_piece_is_a_stop_unless_it_ends_a_turkish_request(text, last, stop):
    assert is_stop_tail(text, last) is stop


def test_the_turkish_prompt_explains_the_mixed_language():
    tr = system_prompt(language="tr")
    assert "the user speaks Turkish" in tr
    assert "mixes Turkish with English tech and UI terms" in tr
    assert "Command words stay in English" in tr
    assert "short, natural Turkish" in tr
    assert tr.endswith(TURKISH_MIX_PROMPT)  # fixed tail: the shared prefix stays cached
    for other in ("es", "en"):
        assert "mixes Turkish with English" not in system_prompt(language=other)
