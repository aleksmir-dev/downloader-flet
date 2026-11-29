"""Обнаружение браузеров и профилей с cookie.

Зачем: yt-dlp умеет читать cookie прямо из профиля браузера
(``--cookies-from-browser``) — это не требует ни файла cookies.txt,
ни расширений. Здесь мы выясняем, какие браузеры установлены, где лежат
их профили и есть ли в профиле cookie с youtube.com.

Порядок приоритета:
  Firefox → Chrome → Edge → Brave → Vivaldi → Opera

Firefox стоит первым, потому что его cookie хранятся в обычной SQLite
и читаются стабильно (нет App-Bound Encryption, как в Chromium 127+).
"""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Имя для yt-dlp (--cookies-from-browser) и человекочитаемое название.
BROWSER_SPECS: list[tuple[str, str]] = [
    ("firefox", "Firefox"),
    ("chrome", "Chrome"),
    ("edge", "Edge"),
    ("brave", "Brave"),
    ("vivaldi", "Vivaldi"),
    ("opera", "Opera"),
]

_YT_COOKIE_NAMES = (
    "__Secure-1PSID",
    "__Secure-3PSID",
    "SID",
    "HSID",
    "SSID",
    "SAPISID",
)


@dataclass
class BrowserProfile:
    """Один профиль браузера."""

    browser: str                 # "firefox" | "chrome" | ...
    label: str                   # "Firefox"
    profile_dir: Path            # каталог профиля
    profile_name: str = "default"
    cookie_db: Path | None = None
    has_login: bool = False      # найдены cookie yt-dlp-шных имён


@dataclass
class BrowserInfo:
    """Результат обнаружения одного браузера."""

    browser: str
    label: str
    exe: Path | None = None
    profiles: list[BrowserProfile] = field(default_factory=list)

    @property
    def installed(self) -> bool:
        return self.exe is not None or bool(self.profiles)

    @property
    def has_login(self) -> bool:
        return any(p.has_login for p in self.profiles)

    def best_profile(self) -> BrowserProfile | None:
        """Профиль с входом (если есть), иначе первый найденный."""
        for p in self.profiles:
            if p.has_login:
                return p
        return self.profiles[0] if self.profiles else None


# --------------------------------------------------------------------------- #
#  Пути
# --------------------------------------------------------------------------- #
def _home() -> Path:
    return Path.home()


def _local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", _home() / "AppData" / "Local"))


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA", _home() / "AppData" / "Roaming"))


def _program_files() -> list[Path]:
    dirs: list[Path] = []
    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(var)
        if value:
            dirs.append(Path(value))
    return dirs


def _looks_like_exe(browser: str) -> list[Path]:
    """Где примерно могут лежать exe браузера (Windows)."""
    if sys.platform != "win32":
        return []
    candidates: list[Path] = []
    names = {
        "firefox": ("Mozilla Firefox", "firefox.exe"),
        "chrome": ("Google\\Chrome\\Application", "chrome.exe"),
        "edge": ("Microsoft\\Edge\\Application", "msedge.exe"),
        "brave": ("BraveSoftware\\Brave-Browser\\Application", "brave.exe"),
        "vivaldi": ("Vivaldi\\Application", "vivaldi.exe"),
        "opera": ("Opera", "opera.exe"),
    }
    sub, exe = names.get(browser, ("", ""))
    if not sub:
        return candidates
    for base in _program_files():
        candidates.append(base / sub / exe)
    if browser in ("chrome", "vivaldi"):
        candidates.append(_local_appdata() / sub / exe)
    return candidates


def _firefox_profiles() -> list[BrowserProfile]:
    """Профили Firefox: %APPDATA%\\Mozilla\\Firefox\\Profiles\\xxx."""
    root = _appdata() / "Mozilla" / "Firefox" / "Profiles"
    out: list[BrowserProfile] = []
    if not root.is_dir():
        return out
    for profile in sorted(root.iterdir()):
        if not profile.is_dir():
            continue
        cookie_db = profile / "cookies.sqlite"
        out.append(BrowserProfile(
            browser="firefox",
            label="Firefox",
            profile_dir=profile,
            profile_name=profile.name,
            cookie_db=cookie_db if cookie_db.is_file() else None,
        ))
    return out


def _chromium_profiles(browser: str, label: str, user_data: Path) -> list[BrowserProfile]:
    """Профили Chromium-браузеров: <User Data>\\Default, Profile 1, ..."""
    out: list[BrowserProfile] = []
    if not user_data.is_dir():
        return out
    for entry in sorted(user_data.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name != "Default" and not entry.name.startswith("Profile"):
            continue
        # Новые версии Chrome: Network\Cookies, старые: Cookies в корне профиля
        for cand in (entry / "Network" / "Cookies", entry / "Cookies"):
            if cand.is_file():
                out.append(BrowserProfile(
                    browser=browser,
                    label=label,
                    profile_dir=entry,
                    profile_name=entry.name,
                    cookie_db=cand,
                ))
                break
        else:
            out.append(BrowserProfile(
                browser=browser,
                label=label,
                profile_dir=entry,
                profile_name=entry.name,
            ))
    return out


def _chromium_user_datas(browser: str) -> list[Path]:
    local = _local_appdata()
    roaming = _appdata()
    table = {
        "chrome": [
            local / "Google" / "Chrome" / "User Data",
            roaming / "Google" / "Chrome" / "User Data",
        ],
        "edge": [local / "Microsoft" / "Edge" / "User Data"],
        "brave": [local / "BraveSoftware" / "Brave-Browser" / "User Data"],
        "vivaldi": [local / "Vivaldi" / "User Data"],
        "opera": [roaming / "Opera Software" / "Opera Stable"],
    }
    return table.get(browser, [])


# --------------------------------------------------------------------------- #
#  Проверка наличия входа
# --------------------------------------------------------------------------- #
def _has_youtube_login(cookie_db: Path | None) -> bool:
    """Открывает SQLite (read-only) и ищет cookie YouTube.

    Файл копируется во временную папку, потому что браузер может держать
    исходную базу заблокированной. Шифрование значение не имеет: имена
    cookie видны в открытом виде и в Chromium-базе.
    """
    if not cookie_db or not cookie_db.is_file():
        return False
    import shutil
    import tempfile

    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as fh:
            tmp = Path(fh.name)
        shutil.copyfile(cookie_db, tmp)
        con = sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True)
        try:
            table = "moz_cookies"
            try:
                con.execute("SELECT 1 FROM moz_cookies LIMIT 1")
            except sqlite3.Error:
                table = "cookies"
            for name in _YT_COOKIE_NAMES:
                row = con.execute(
                    f"SELECT 1 FROM {table} WHERE name = ? LIMIT 1", (name,)
                ).fetchone()
                if row:
                    return True
            return False
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - любая ошибка = «не проверили»
        return False
    finally:
        if tmp:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
#  Публичное API
# --------------------------------------------------------------------------- #
def detect_browsers(check_login: bool = True) -> list[BrowserInfo]:
    """Все известные браузеры в порядке приоритета (только установленные)."""
    result: list[BrowserInfo] = []

    for name, label in BROWSER_SPECS:
        exe = next((p for p in _looks_like_exe(name) if p.is_file()), None)
        if name == "firefox":
            profiles = _firefox_profiles()
        else:
            profiles = []
            for user_data in _chromium_user_datas(name):
                profiles.extend(_chromium_profiles(name, label, user_data))

        info = BrowserInfo(browser=name, label=label, exe=exe, profiles=profiles)
        if not info.installed:
            continue
        if check_login:
            for profile in info.profiles:
                profile.has_login = _has_youtube_login(profile.cookie_db)
        result.append(info)
    return result


def browsers_with_login(browsers: list[BrowserInfo]) -> list[BrowserInfo]:
    """Только те браузеры, где есть cookie YouTube."""
    return [b for b in browsers if b.has_login]


def preferred_browser(browsers: list[BrowserInfo]) -> BrowserInfo | None:
    """Браузер для открытия YouTube: с входом приоритетнее, иначе первый."""
    if not browsers:
        return None
    with_login = browsers_with_login(browsers)
    return with_login[0] if with_login else browsers[0]


def ytdlp_browser_arg(profile: BrowserProfile) -> str:
    """Строка для --cookies-from-browser, с указанием профиля при необходимости."""
    if profile.profile_name and profile.profile_name != "default":
        return f"{profile.browser}:{profile.profile_dir}"
    return profile.browser
