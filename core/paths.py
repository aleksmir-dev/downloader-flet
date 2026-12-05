"""Поиск внешних инструментов (ffmpeg, ffprobe, yt-dlp) и папок приложения.

Приложение должно одинаково работать:
  * при локальном запуске ``flet run`` (файлы лежат в ``<проект>/assets``);
  * в собранном приложении (``flet build``), где assets доступны по FLET_ASSETS_DIR,
    а сама папка приложения может быть read-only;
  * если пользователь обновил yt-dlp.exe через кнопку — обновлённая копия лежит
    в пользовательской папке данных и имеет приоритет.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

# Имя папки пользовательских данных: %LOCALAPPDATA%\YouTubeDownloaderFlet.
# НЕ МЕНЯТЬ: в этой папке лежат yt-dlp, архив скачанного (downloaded.txt),
# state.json и настройки. Переименование потеряет историю у пользователей.
APP_NAME = "YouTubeDownloaderFlet"

PROJECT_DIR = Path(__file__).resolve().parent.parent

# Версия берётся из pyproject.toml, чтобы не держать её в двух местах
APP_VERSION_FALLBACK = "1.10.0"


def app_version() -> str:
    """Версия программы из pyproject.toml (в собранном виде — зашитая)."""
    try:
        text = (PROJECT_DIR / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return APP_VERSION_FALLBACK
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("version"):
            _, _, value = line.partition("=")
            value = value.strip().strip('"').strip("'")
            if value:
                return value
    return APP_VERSION_FALLBACK



# --------------------------------------------------------------------------- #
#  Каталоги
# --------------------------------------------------------------------------- #
def assets_dir() -> Path:
    """Абсолютный путь к папке assets (работает и в flet run, и в собранном exe)."""
    env = os.environ.get("FLET_ASSETS_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    return PROJECT_DIR / "assets"


def data_dir() -> Path:
    """Пользовательская папка данных (доступна для записи в собранном приложении)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    p = Path(base) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _find_tool(name: str, extra_dirs: list[Path]) -> Path | None:
    """Ищет исполняемый файл: сначала в extra_dirs, затем в PATH."""
    exe = f"{name}.exe" if sys.platform == "win32" else name
    for d in extra_dirs:
        cand = d / exe
        if cand.is_file():
            return cand
        cand = d / name
        if cand.is_file():
            return cand
    found = shutil.which(name)
    return Path(found) if found else None


def find_ffmpeg() -> Path | None:
    return _find_tool(
        "ffmpeg",
        [
            assets_dir() / "ffmpeg",
            PROJECT_DIR / "ffmpeg",
            Path(sys.executable).parent if getattr(sys, "frozen", False) else PROJECT_DIR,
        ],
    )


def find_ffprobe() -> Path | None:
    return _find_tool(
        "ffprobe",
        [
            assets_dir() / "ffmpeg",
            PROJECT_DIR / "ffmpeg",
            Path(sys.executable).parent if getattr(sys, "frozen", False) else PROJECT_DIR,
        ],
    )


def ytdlp_override() -> Path:
    """Путь к обновлённой копии yt-dlp.exe в папке пользователя."""
    return data_dir() / "yt-dlp" / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")


def reset_ytdlp_override() -> None:
    """Удаляет обновлённую копию (если она повреждена) — вернётся встроенная."""
    try:
        ytdlp_override().unlink(missing_ok=True)
    except OSError:
        pass


def find_ytdlp() -> Path | None:
    """yt-dlp.exe: сначала обновлённая копия в data_dir, затем в assets, затем PATH.

    Битые/заглушечные файлы (не отвечают на --version) пропускаются —
    иначе приложение «молча не работает» после установки на чистой машине.
    """
    candidates = [
        data_dir() / "yt-dlp",
        assets_dir() / "ytdlp",
        PROJECT_DIR,
    ]
    exe_name = "yt-dlp.exe" if sys.platform == "win32" else "yt-dlp"
    for d in candidates:
        for cand in (d / exe_name, d / "yt-dlp"):
            if cand.is_file() and _ytdlp_works(cand):
                return cand
    # Ни один локальный не работает — посмотрим в PATH
    found = shutil.which("yt-dlp")
    if found and _ytdlp_works(Path(found)):
        return Path(found)
    # Совсем ничего рабочего: вернём первый найденный, чтобы UI сказал
    # «нажми Обновить yt-dlp»
    return _find_tool("yt-dlp", candidates)


_YTDLP_OK_CACHE: dict[str, bool] = {}


def _ytdlp_works(exe: Path) -> bool:
    """Проверяет, что бинарник запускается и печатает версию."""
    key = str(exe)
    if key in _YTDLP_OK_CACHE:
        return _YTDLP_OK_CACHE[key]
    ok = False
    try:
        res = subprocess.run(
            [str(exe), "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ok = res.returncode == 0 and bool((res.stdout or "").strip())
    except Exception:  # noqa: BLE001
        ok = False
    _YTDLP_OK_CACHE[key] = ok
    return ok


def ytdlp_update_target() -> Path:
    """Куда скачивать обновление yt-dlp (user-writable всегда)."""
    d = data_dir() / "yt-dlp"
    d.mkdir(parents=True, exist_ok=True)
    return d / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")


def default_downloads_dir() -> Path:
    """Папка загрузок по умолчанию: Downloads, если есть, иначе data_dir/downloads."""
    home = Path.home()
    for cand in (home / "Downloads", home / "Загрузки"):
        if cand.is_dir():
            return cand
    d = data_dir() / "downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d
