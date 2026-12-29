"""Turkish instant commands: matched locally, exactly like the English ones.

`match_tr` returns an `instant.Intent`, so a match runs through the same
safety gate, mode and execution as a line a model wrote. A phrase that reads
like a multi-step task ("Chrome'da GitHub'ı aç, son PR'a bak") returns None
and goes to the planner as before. No model, network or key is needed for a
match.
"""

from __future__ import annotations

import re
import unicodedata

from .commands import MAX_TYPE_CHARS
from .instant import (
    DEFAULT_NOTCHES,
    MAX_NOTCHES,
    MAX_PAGES,
    NOTCH_PX,
    REPEAT_WINDOW_S,
    Intent,
    is_browser,
)
from .open_links import planner_link
from .platforms import resolve_platform


def tr_lower(text: str) -> str:
    """Turkish lower case: İ -> i and I -> ı, then lower and NFC.

    Python alone lowers "İ" to "i" plus a combining dot (which no phrase
    below matches) and "I" to "i" instead of "ı".
    """
    return unicodedata.normalize("NFC", text.replace("İ", "i").replace("I", "ı").lower())


# "lütfen aşağı kaydır", "hey fall, yenile": a vocative or a courtesy, not part
# of the command. Stripped without a space so "fallback" stays a name.
_POLITE_LEAD = re.compile(r"^(?:lütfen|bir zahmet|hey freefall|hey fall|hey|freefall|fall)(?:[\s,]+|$)")
# One key chord each: (macOS, everywhere else). Nothing is typed.
_CHORDS = {
    "new_tab": (("cmd", "t"), ("control", "t")),
    "close_tab": (("cmd", "w"), ("control", "w")),
    "reload": (("cmd", "r"), ("control", "r")),
    "find": (("cmd", "f"), ("control", "f")),
    "back": (("cmd", "["), ("alt", "left")),
    "forward": (("cmd", "]"), ("alt", "right")),
    "undo": (("cmd", "z"), ("control", "z")),
    "zoom_in": (("cmd", "="), ("control", "=")),
    "zoom_out": (("cmd", "-"), ("control", "-")),
    "screenshot": (("cmd", "shift", "3"), None),  # no global capture chord elsewhere
}
# In every other app these keys do something else (cmd+w closes a document,
# cmd+f finds in the source): those phrases are only right in a browser.
_BROWSER_ONLY = frozenset({"new_tab", "close_tab", "reload", "back", "forward", "find"})
# Not "küçült" and "büyüt": the Turkish Window menus use them for Minimize and
# Zoom. Not "sonraki sayfaya git": it asks for the next page of results.
_PHRASES = {
    "yeni sekme": "new_tab",
    "yeni sekme aç": "new_tab",
    "sekmeyi kapat": "close_tab",
    "sekme kapat": "close_tab",
    "bu sekmeyi kapat": "close_tab",
    "yenile": "reload",
    "sayfayı yenile": "reload",
    "geri git": "back",
    "önceki sayfaya git": "back",
    "ileri git": "forward",
    "sayfada bul": "find",
    "sayfada ara": "find",
    "geri al": "undo",
    "bunu geri al": "undo",
    "yakınlaştır": "zoom_in",
    "uzaklaştır": "zoom_out",
    "ekran görüntüsü": "screenshot",
    "ekran görüntüsü al": "screenshot",
}
_TABS = {
    "sonraki sekme": ("control", "tab"),
    "sonraki sekmeye geç": ("control", "tab"),
    "önceki sekme": ("control", "shift", "tab"),
    "önceki sekmeye geç": ("control", "shift", "tab"),
}
_CLICKS = {
    "tıkla": Intent("click"),
    "buraya tıkla": Intent("click"),
    "çift tıkla": Intent("click", count=2),
    "sağ tıkla": Intent("click", button="right"),
}
_REPEATS = {
    "tekrarla": 1.0,
    "bir daha": 1.0,
    "tekrar": 1.0,
    "devam et": 1.0,
    "daha kaydır": 1.0,
    "biraz daha": 0.5,
    "az daha": 0.5,
    "birazcık daha": 0.5,
}
_PAGE_KEYS = {"sonraki sayfa": 1.0, "önceki sayfa": -1.0}
_SCROLL = re.compile(r"^(?:(biraz|çok)\s+)?(aşağı|aşağıya|yukarı|yukarıya)(?:\s+(biraz|çok))?\s+kaydır$")
_SCROLL_LINES = re.compile(r"^(?P<n>\d{1,3})\s+satır\s+(?P<d>aşağı|yukarı)\s+kaydır$")
_SCROLL_COUNT = re.compile(r"^(?P<d>aşağı|yukarı)\s+(?P<n>\d{1,3})\s+kaydır$")
_PAGE_FIRST = re.compile(r"^(?P<n>\d{1,2}|bir|yarım|yarim)\s+sayfa\s+(?P<d>aşağı|yukarı)$")
_PAGE_LAST = re.compile(r"^(?P<d>aşağı|yukarı)\s+(?:(?P<n>\d{1,2}|bir|yarım|yarim)\s+)?sayfa$")
_PAGE_MORE = "bir sayfa daha"
_OPEN_AFTER = re.compile(r"^(?P<t>.+?)\s+aç$")
_OPEN_BEFORE = re.compile(r"^aç\s+(?P<t>.+)$")
# Only the accusative after an apostrophe: "Safari'yi aç" is the app, while
# "Chrome'da aç" ("open it in Chrome") is a task.
_ACCUSATIVE = re.compile(r"(?:y|n)?[ıiuü]")
# "aç" is also "turn on", "play" and "turn up" ("sesi aç", "Wi-Fi'yi aç"), so
# only a name listed here is an app; any other goes to the planner. The client
# matches names in any case and "Chrome" to Google Chrome.
_APPS = {
    name.lower(): name
    for name in (
        "Safari|Chrome|Google Chrome|Firefox|Edge|Microsoft Edge|Brave|Arc|Opera|Vivaldi"
        "|Finder|Terminal|iTerm|Ghostty|Warp|Mail|Spotlight|TextEdit|Xcode|Photoshop|Illustrator"
        "|Visual Studio Code|VS Code|VSCode|Cursor|Zed|IntelliJ IDEA|PyCharm|WebStorm|Android Studio|Docker|Postman"
        "|Slack|Discord|Telegram|WhatsApp|Signal|Zoom|Microsoft Teams|Teams|Skype|FaceTime"
        "|Spotify|VLC|Steam|Notion|Obsidian|Linear|Figma|Canva|Trello|Todoist"
        "|Word|Microsoft Word|Excel|Microsoft Excel|PowerPoint|Microsoft PowerPoint|Outlook|Microsoft Outlook"
        "|Keynote|ChatGPT|Claude|1Password"
        "|YouTube|GitHub|Gmail|Google Drive|Google Docs|Google Maps|Wikipedia|Reddit|LinkedIn"
    ).split("|")
}
# Turkish names of the apps and folders the clients resolve themselves.
_ALIASES = {
    "hesap makinesi": "Calculator",
    "notlar": "Notes",
    "takvim": "Calendar",
    "ayarlar": "System Settings",
    "sistem ayarları": "System Settings",
    "tarayıcı": "Safari",
    "indirilenler": "Downloads",
    "masaüstü": "Desktop",
    "belgeler": "Documents",
    "uygulamalar": "Applications",
}
# No app of this name elsewhere: the planner finds what the computer has.
_MAC_ONLY = frozenset({"Notes", "Calendar", "System Settings", "Safari"})
# Suffixes that ride on an alias: "hesap makine(sini)", "tarayıcı(yı)".
_SUFFIXES = frozenset(
    "i ı u ü yi yı yu yü ni nı nu nü si sı su sü ini ını unu ünü sini sını sunu sünü a e ya ye na ne".split()
)


def _alias(target: str) -> str | None:
    """The app or folder `target` names in Turkish, or None."""
    t = re.sub(r"\s+klasör\w*$", "", target).strip()
    if t in _ALIASES:
        return _ALIASES[t]
    for alias, app in _ALIASES.items():
        if t.startswith(alias) and t[len(alias) :].strip() in _SUFFIXES:
            return app
    return None


def _open_intent(target: str, platform: str | None, app: str | None) -> Intent | None:
    """`Intent("open")` for the app, folder or address in the target."""
    name, apostrophe, suffix = target.partition("'")
    if apostrophe and not _ACCUSATIVE.fullmatch(tr_lower(suffix)):
        return None
    low = tr_lower(name)
    # English names have no ı: "LinkedIn" and "LİNKEDİN" are both linkedin.
    known = _alias(low) or _APPS.get(low.replace("ı", "i"))
    if known:
        return None if known in _MAC_ONLY and resolve_platform(platform) != "macos" else Intent("open", text=known)
    # The planner's rule, not instant_link: "main.py" is a file, not a site.
    link = name if re.match(r"https?://\S+$", name, re.I) else planner_link(name, app)
    return Intent("open", text=link) if link else None


def _pages(word: str | None) -> float | None:
    """A page count from "bir", "yarım" or a number, or None past the limit."""
    if word is None or word == "bir":
        return 1.0
    if word in {"yarım", "yarim"}:
        return 0.5
    n = int(word)
    return float(n) if 1 <= n <= MAX_PAGES else None


def match_tr(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    platform: str | None = None,
    app: str | None = None,
    home: object = None,
) -> Intent | None:
    """The Turkish instant command `text` asks for, or None (send it to the model).

    Same arguments as `instant.match`: `last_scroll` (time, dx, dy) bounds
    "tekrarla" to 15 s, `platform` picks the chords, `app` is the app input
    goes to (a browser-only phrase needs a browser), `home` is unused: the
    Turkish folder names resolve in the clients.
    """
    if not isinstance(text, str):
        return None
    raw = unicodedata.normalize("NFC", text).strip()
    if not raw or "\n" in raw or len(raw) > MAX_TYPE_CHARS + 16:
        return None
    # `raw` keeps its spelling for an address (a path has upper case); the
    # phrases match its Turkish lower case `s`, letter for letter.
    raw = " ".join(re.sub("[’ʼ]", "'", raw).split())
    while m := _POLITE_LEAD.match(tr_lower(raw)):
        raw = raw[m.end() :]
    # Quoted words are text to act on, never a shortcut. The apostrophe is
    # left out: Turkish writes app cases with it ("Safari'yi").
    if any(q in raw for q in '"“”«»'):
        return None
    raw = raw.rstrip("!?, ")
    if "://" not in raw or raw.lower().endswith("ç."):  # a dictated stop, not the address's own dots
        raw = raw.rstrip(" .")
    s = tr_lower(raw)
    if not s:
        return None

    if s in _CLICKS:
        return _CLICKS[s]
    if s in _TABS:
        return Intent("press", keys=_TABS[s])
    if s in _PAGE_KEYS:
        return Intent("scroll", pages=_PAGE_KEYS[s])
    if s == _PAGE_MORE:
        if last_scroll is not None and now is not None:
            t, dx, dy = last_scroll
            if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
                return Intent("repeat", dx=dx, dy=dy)
        return Intent("scroll", pages=1.0)
    if s in _REPEATS:
        if last_scroll is not None and now is not None:
            t, dx, dy = last_scroll
            if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
                return Intent("repeat", dx=dx, dy=dy, scale=_REPEATS[s])
        return None
    if (chord := _PHRASES.get(s)) is not None:
        if chord in _BROWSER_ONLY and not is_browser(app):
            # Not here, and not as anything else either: "yeni sekme aç" is
            # not the name of an app.
            return None
        keys = _CHORDS[chord][0 if resolve_platform(platform) == "macos" else 1]
        return Intent("press", keys=keys) if keys else None

    if m := _SCROLL.match(s):
        sign = 1 if m.group(2).startswith("aşağı") else -1
        word = m.group(1) or m.group(3)
        notches = 8 if word == "çok" else 1 if word == "biraz" else DEFAULT_NOTCHES
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    for rx in (_SCROLL_LINES, _SCROLL_COUNT):
        if m := rx.match(s):
            notches = int(m.group("n"))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
            return Intent("scroll", dy=(1 if m.group("d") == "aşağı" else -1) * notches * NOTCH_PX)

    for rx in (_PAGE_FIRST, _PAGE_LAST):
        if m := rx.match(s):
            pages = _pages(m.group("n"))
            if pages is None:
                return None
            return Intent("scroll", pages=pages if m.group("d") == "aşağı" else -pages)

    if m := _OPEN_AFTER.match(s) or _OPEN_BEFORE.match(s):
        return _open_intent(raw[m.start("t") : m.end("t")], platform, app)
    return None
