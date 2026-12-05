"""Выполнение задач скачивания: скачивание, fallback, склейка ffmpeg.

Алгоритм повторяет ``youtube.py``:
  1. выбираем лучшее видео и аудио;
  2. качаем их отдельно (с запасными format_id при ошибке);
  3. склеиваем в mp4 (``-c:v copy -c:a aac -map 0:v:0 -map 1:a:0 -shortest``);
  4. если аудио не нашлось, проверяем ffprobe: есть ли звук в видео;
  5. временную папку удаляем, а при неудаче — оставляем для ручного разбора.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import browsers, media, paths, ytdlp_runner as ytdlp
from .ytdlp_runner import DownloadProgress, human_size

ProgressCb = Callable[[DownloadProgress], None]
LogCb = Callable[[str], None]
StageCb = Callable[[str], None]


# --------------------------------------------------------------------------- #
#  Выбор источника cookie
# --------------------------------------------------------------------------- #
@dataclass
class CookieSource:
    """Источник cookie для yt-dlp.

    Поддерживается только чтение из профиля браузера
    (``--cookies-from-browser``). Файл cookies.txt сознательно не
    используется: это фактически доступ к Google-аккаунту пользователя,
    и его легко случайно слить.
    """

    browser: str = ""            # аргумент для --cookies-from-browser
    label: str = ""


def build_cookie_sources(log: LogCb | None = None) -> list[CookieSource]:
    """Список источников cookie в порядке приоритета.

    Сначала браузеры с найденным входом (Firefox → Chrome → …), затем
    остальные установленные браузеры.
    """
    log = log or (lambda _m: None)
    found = browsers.detect_browsers(check_login=True)
    sources: list[CookieSource] = []

    with_login = browsers.browsers_with_login(found)
    without_login = [b for b in found if not b.has_login]

    for info in with_login:
        profile = info.best_profile()
        if profile:
            sources.append(CookieSource(
                browser=browsers.ytdlp_browser_arg(profile),
                label=f"{info.label} (вход найден)",
            ))

    for info in without_login:
        profile = info.best_profile()
        if profile:
            sources.append(CookieSource(
                browser=browsers.ytdlp_browser_arg(profile),
                label=f"{info.label} (вход не найден)",
            ))

    for src in sources:
        log(f"Источник cookie: {src.label}")
    if not sources:
        log("Источники cookie не найдены")
    return sources


class Cancelled(RuntimeError):
    pass


@dataclass
class JobResult:
    ok: bool
    url: str
    title: str = ""
    output: Path | None = None
    error: str = ""
    skipped: bool = False


# --------------------------------------------------------------------------- #
#  Утилиты
# --------------------------------------------------------------------------- #
_YT_ID_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/|embed/|live/))([\w-]{11})"
)


def _youtube_id(url: str) -> str:
    """Достаёт 11-символьный id видео из ссылки YouTube ('' если не YouTube)."""
    m = _YT_ID_RE.search(url or "")
    return m.group(1) if m else ""


# --- OK (Одноклассники) ------------------------------------------------ #
_OK_ID_RE = re.compile(
    r"(?:ok\.ru|odnoklassniki\.ru)/(?:video|live|webcam)/.*?(\d{6,})"
)
_OK_EXT_ID_RE = re.compile(r"(?:ok\.ru|odnoklassniki\.ru)/videoext/[^/]*?(\d{6,})")


def _ok_id(url: str) -> str:
    """Достаёт числовой id видео ok.ru ('' если ссылка не с ok.ru)."""
    text = url or ""
    m = _OK_ID_RE.search(text) or _OK_EXT_ID_RE.search(text)
    return m.group(1) if m else ""


# --- VK (ВКонтакте) ---------------------------------------------------- #
_VK_ID_RE = re.compile(
    r"(?:vk\.com|vkvideo\.ru|vk\.ru)/"
    r"[^/?#]*?(?:(?:video|clip|wall|video_ext)\.php\?.*?)?-?(\d+_\d+)"
)
_VK_EXT_RE = re.compile(r"(?:vk\.com|vkvideo\.ru|vk\.ru)/video_ext\.php\?(.+)")
_VK_OID_RE = re.compile(r"oid=-?(\d+)")
_VK_VID_RE = re.compile(r"(?:^|&)id=(\d+)")


def _vk_id(url: str) -> str:
    """Достаёт id видео VK вида '123456789_456239017' ('' если не VK)."""
    text = url or ""
    m = _VK_ID_RE.search(text)
    if m:
        return m.group(1)
    # video_ext.php?oid=-123&id=456  →  "123_456"
    ext = _VK_EXT_RE.search(text)
    if ext:
        oid = _VK_OID_RE.search(ext.group(1))
        vid = _VK_VID_RE.search(ext.group(1))
        if oid and vid:
            return f"{oid.group(1)}_{vid.group(1)}"
    return ""


# --- RuTube ------------------------------------------------------------ #
_RUTUBE_ID_RE = re.compile(r"rutube\.ru/(?:video|play/embed)/(?:private/)?([0-9a-f]{32})")


def _rutube_id(url: str) -> str:
    """32-символьный hex-id видео RuTube ('' если ссылка не с RuTube)."""
    m = _RUTUBE_ID_RE.search(url or "")
    return m.group(1) if m else ""


# --- mail.ru (Видео@Mail.Ru) ------------------------------------------- #
# Работают только «старые» формы ссылок:
#   my.mail.ru/mail/<ник>/video/_myvideo/502.html
#   my.mail.ru/corp/<ник>/video/<название>/1263.html
#   my.mail.ru/video/top#video=/mail/<ник>/75/76
_MAILRU_ID_RE = re.compile(
    r"my\.mail\.ru/(?:m/)?[^\s#?]+/(?:video/)?[^\s#?]*?/(\d+)(?:\.html)?(?:[#?]|$)"
)
_MAILRU_HASH_RE = re.compile(r"my\.mail\.ru/video/.*#video=/?(?:[^/]+/){3}(\d+)")


def _mailru_id(url: str) -> str:
    """id видео mail.ru ('' если ссылка не с my.mail.ru)."""
    text = url or ""
    m = _MAILRU_HASH_RE.search(text)
    if m:
        return m.group(1)
    m = _MAILRU_ID_RE.search(text)
    return m.group(1) if m else ""


def _video_key(url: str) -> str:
    """Универсальный ключ видео для архива: YouTube, OK, VK, RuTube, mail.ru.

    Для YouTube возвращает ровно то же, что и раньше (_youtube_id),
    поэтому существующее поведение не меняется.
    """
    for extract in (_youtube_id, _ok_id, _vk_id, _rutube_id, _mailru_id):
        key = extract(url)
        if key:
            return key
    return ""


def _is_youtube(url: str) -> bool:
    low = (url or "").lower()
    return "youtube.com" in low or "youtu.be" in low


def _is_ok(url: str) -> bool:
    low = (url or "").lower()
    return "ok.ru" in low or "odnoklassniki.ru" in low


def _is_vk(url: str) -> bool:
    low = (url or "").lower()
    return "vk.com" in low or "vkvideo.ru" in low or "vk.ru" in low


def _is_rutube(url: str) -> bool:
    return "rutube.ru" in (url or "").lower()


def _is_mailru(url: str) -> bool:
    return "my.mail.ru" in (url or "").lower()


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "video")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:150] or "video"


def has_audio_stream(path: Path) -> bool:
    ffprobe = paths.find_ffprobe()
    if not ffprobe:
        return False
    try:
        res = subprocess.run(
            [
                str(ffprobe), "-v", "error",
                "-select_streams", "a", "-show_entries", "stream=codec_type",
                "-of", "csv=p=0", str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            startupinfo=ytdlp._no_window(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "audio" in (res.stdout or "").lower()
    except Exception:  # noqa: BLE001
        return False


def remux_to_mp4(src: Path, output: Path) -> bool:
    """Перепаковка контейнера в mp4 без перекодирования (``-c copy``)."""
    ffmpeg = paths.find_ffmpeg()
    if not ffmpeg or not src.is_file():
        return False
    output.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-loglevel", "error",
         "-i", str(src), "-c", "copy", "-y", str(output)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        startupinfo=ytdlp._no_window(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.returncode == 0 and output.exists()


def merge_with_ffmpeg(video: Path, audio: Path, output: Path, log: LogCb | None = None) -> tuple[bool, str]:
    ffmpeg = paths.find_ffmpeg()
    if not ffmpeg:
        return False, "ffmpeg.exe не найден"
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(ffmpeg),
        "-hide_banner", "-loglevel", "error",
        "-i", str(video),
        "-i", str(audio),
        "-c:v", "copy",
        "-c:a", "aac",
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-shortest",
        "-y",
        str(output),
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            startupinfo=ytdlp._no_window(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:  # noqa: BLE001
        return False, f"не удалось запустить ffmpeg: {e}"
    if res.returncode != 0 or not output.exists():
        tail = (res.stderr or "").strip().splitlines()
        return False, (tail[-1] if tail else "ошибка ffmpeg")
    if log:
        log(f"Склейка завершена: {output.name} ({human_size(output.stat().st_size)})")
    return True, ""


# --------------------------------------------------------------------------- #
#  Одна задача
# --------------------------------------------------------------------------- #
class Downloader:
    """Скачивает один URL с выбором форматов и склейкой."""

    def __init__(
        self,
        out_dir: Path,
        preferred_quality: str = "best",   # "best" | "1080" | "720" | "480" | "360"
        on_log: LogCb | None = None,
        on_stage: StageCb | None = None,
        on_progress: ProgressCb | None = None,
        archive: Path | None = None,
        browser: str | None = None,        # --cookies-from-browser
    ) -> None:
        self.out_dir = out_dir
        self.preferred_quality = preferred_quality
        self.on_log = on_log or (lambda _m: None)
        self.on_stage = on_stage or (lambda _s: None)
        self.on_progress = on_progress
        self.archive = archive
        self.browser = browser
        self.runner = ytdlp.YtdlpRunner(
            archive=archive, browser=browser
        )

    # ------------------------------------------------------------------ #
    def cancel(self) -> None:
        self.runner.cancel()

    # ------------------------------------------------------------------ #
    def _pick_formats(self, vi: media.VideoInfo) -> tuple[str | None, str | None, str]:
        """Возвращает (video_id, audio_id, описание выбора)."""
        combined = vi.combined_formats
        if self.preferred_quality != "best":
            limit = int(self.preferred_quality)
            combined = [f for f in combined if f.height <= limit] or combined

        # Если есть только раздельные поток + аудио (YouTube) — склеиваем их.
        # Если есть цельные файлы (OK/VK/HLS) — берём готовый, ничего не склеивая:
        # иначе format_id вроде "133" не существует у этого источника.
        if vi.video_formats and vi.audio_formats:
            videos = vi.video_formats
            if self.preferred_quality != "best":
                videos = [f for f in videos if f.height <= limit] or videos
            video = videos[0]
            audio = vi.best_audio
            return video.format_id, audio.format_id, f"{video.label} + {audio.label}"

        if combined:
            best = combined[0]
            return best.format_id, None, best.label

        if vi.video_formats:
            videos = vi.video_formats
            if self.preferred_quality != "best":
                videos = [f for f in videos if f.height <= limit] or videos
            if videos:
                return videos[0].format_id, None, videos[0].label

        return None, None, ""

    # ------------------------------------------------------------------ #
    def _download_stream(
        self,
        url: str,
        fmt: str,
        kind: str,
        preferred_id: str,
        fallback_ids: list[str],
        title: str,
    ) -> tuple[bool, str, str]:
        """Качает один поток (video/audio), при ошибке пробует запасные форматы.

        Возвращает (успех, использованный format_id, путь к файлу).
        """
        template = f"{kind}__{safe_filename(title)}.%(ext)s"
        candidates = [preferred_id] + [f for f in fallback_ids if f != preferred_id]
        last_error = ""

        for fid in candidates:
            self.on_stage(f"{'Видео' if kind == 'video' else 'Аудио'}: формат {fid}")
            result = self.runner.download(
                url,
                self.out_dir,
                format_selector=fid,
                out_template=template,
                on_progress=self.on_progress,
                on_log=self.on_log,
                use_archive=False,
            )
            if result.ok and result.files:
                path = Path(result.files[-1])
                if path.is_file():
                    return True, fid, str(path)
            last_error = result.error

        return False, "", last_error

    # ------------------------------------------------------------------ #
    def run(self, url: str) -> JobResult:
        try:
            return self._run(url)
        except Cancelled:
            return JobResult(False, url, error="Отменено пользователем")
        except Exception as e:  # noqa: BLE001
            return JobResult(False, url, error=str(e))

    # ------------------------------------------------------------------ #
    def _run(self, url: str) -> JobResult:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.on_stage("Анализ…")
        self.on_log(f"— {url}")

        # Уже скачано? Проверяем ДО анализа и любых запросов: иначе при
        # сбое прямой склейки код уходил в ручной путь и качал заново.
        # _video_key для YouTube возвращает прежний id, для ok.ru — числовой.
        video_key = _video_key(url)
        if video_key and self._in_archive(video_key):
            self.on_log("Видео уже скачано ранее — пропускаю")
            existing = self._find_existing_by_id(video_key)
            return JobResult(True, url, output=existing, skipped=True)

        info = self.runner.info(url)
        vi = media.analyze(info, url)
        title = vi.title
        self.on_log(f"Название: {title}")
        if not vi.ok:
            return JobResult(False, url, title=title, error=vi.error or "нет доступных форматов")

        video_id, audio_id, desc = self._pick_formats(vi)
        if not video_id:
            return JobResult(False, url, title=title, error="не найден подходящий формат")
        self.on_log(f"Выбрано: {desc}")

        # 1) Быстрый путь: одним вызовом yt-dlp.
        #    - видео+аудио (YouTube): склеит сам;
        #    - цельный поток (OK/VK/RuTube/HLS): audio_id is None, качаем как есть —
        #      уходить в ручной путь с YouTube-fallback-format_id нельзя.
        if video_id:
            self.on_stage(f"Скачивание {desc}")
            selector = f"{video_id}+{audio_id}" if audio_id else video_id
            result = self.runner.download(
                url,
                self.out_dir,
                format_selector=selector,
                out_template="%(title)s.%(ext)s",
                on_progress=self.on_progress,
                on_log=self.on_log,
                use_archive=True,
            )
            if result.skipped:
                # Уже скачано ранее: повторять ручной путь бессмысленно —
                # yt-dlp будет пропускать видео по кругу.
                self.on_log("Видео уже скачано ранее — пропускаю")
                existing = self._find_existing(title)
                return JobResult(True, url, title=title, output=existing,
                                 skipped=True)
            if result.ok and result.files:
                last = Path(result.files[-1])
                if last.suffix.lower() != ".mp4":
                    last = self._to_mp4(last)
                return JobResult(True, url, title=title, output=last)
            self.on_log(f"Прямая склейка не удалась ({result.error}), пробую вручную…")

        # 2) Ручной путь: качаем потоки отдельно и склеиваем ffmpeg.
        temp = self.out_dir / "temp"
        temp.mkdir(exist_ok=True)
        self._temp = temp

        video_fmt = video_id
        audio_fmt = audio_id

        ok_v, used_v, video_path = self._download_stream(
            url, video_fmt, "video", video_fmt, media.FALLBACK_VIDEO, title
        ) if video_fmt else (False, "", "")
        if not ok_v:
            return JobResult(False, url, title=title, error="не удалось скачать видео")

        ok_a, used_a, audio_path = (False, "", "")
        if audio_fmt:
            ok_a, used_a, audio_path = self._download_stream(
                url, audio_fmt, "audio", audio_fmt, media.FALLBACK_AUDIO, title
            )

        output = self.out_dir / f"{safe_filename(title)}.mp4"

        if ok_a and audio_path:
            self.on_stage("Склейка видео и аудио")
            merged, err = merge_with_ffmpeg(Path(video_path), Path(audio_path), output, self.on_log)
            if merged:
                self._cleanup_temp()
                return JobResult(True, url, title=title, output=output)
            self.on_log(f"Ошибка склейки: {err}")
            return JobResult(False, url, title=title, error=f"ошибка склейки: {err}")

        # Аудио нет — проверяем, есть ли звук в самом видео.
        if has_audio_stream(Path(video_path)):
            src = Path(video_path)
            try:
                if src.suffix.lower() == ".mp4":
                    shutil.move(str(src), str(output))
                elif not remux_to_mp4(src, output):
                    return JobResult(False, url, title=title, error="не удалось конвертировать в mp4")
            except OSError as e:
                return JobResult(False, url, title=title, error=f"не удалось сохранить: {e}")
            self._cleanup_temp()
            return JobResult(True, url, title=title, output=output)

        return JobResult(
            False, url, title=title,
            error="видео без звука и аудиодорожка не найдена",
        )

    # ------------------------------------------------------------------ #
    def _in_archive(self, video_id: str) -> bool:
        """Есть ли видео в --download-archive (строки вида 'youtube <id>')."""
        if not self.archive:
            return False
        try:
            text = Path(self.archive).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return any(
            line.strip().endswith(video_id)
            for line in text.splitlines() if line.strip()
        )

    def _find_existing_by_id(self, video_id: str) -> Path | None:
        """Ищет в папке загрузки файл, в имени которого есть id видео."""
        try:
            for cand in self.out_dir.iterdir():
                if cand.is_file() and video_id in cand.name:
                    return cand
        except OSError:
            pass
        return None

    def _find_existing(self, title: str) -> Path | None:
        """Ищет уже скачанный файл видео в папке загрузки (по названию)."""
        name = safe_filename(title)
        try:
            for cand in self.out_dir.iterdir():
                if not cand.is_file():
                    continue
                if cand.suffix.lower() not in (".mp4", ".mkv", ".webm", ".mov", ".avi"):
                    continue
                if cand.stem == name or cand.stem.startswith(name[:60]):
                    return cand
        except OSError:
            pass
        return None

    # ------------------------------------------------------------------ #
    def _to_mp4(self, path: Path) -> Path:
        """Переименовывает/перепаковывает контейнер в .mp4 без перекодирования."""
        if path.suffix.lower() == ".mp4" or not path.exists():
            return path
        target = path.with_suffix(".mp4")
        if remux_to_mp4(path, target):
            path.unlink(missing_ok=True)
            return target
        return path

    # ------------------------------------------------------------------ #
    def _cleanup_temp(self) -> None:
        temp = getattr(self, "_temp", None)
        if not temp or not temp.exists():
            return
        try:
            for item in temp.iterdir():
                if item.is_file():
                    item.unlink()
            temp.rmdir()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
#  Разбор «temp» после сбоя (портировано из find_video_audio_files/process_temp_folder)
# --------------------------------------------------------------------------- #
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".flv", ".ts"}
AUDIO_EXT = {".m4a", ".mp3", ".aac", ".opus", ".wav", ".ogg"}


def collect_temp_files(base_dir: Path) -> list[Path]:
    """Все необработанные папки temp с файлами внутри."""
    found: list[Path] = []
    if not base_dir.exists():
        return found
    for root, dirs, _files in os.walk(base_dir):
        if "temp" in dirs:
            temp = Path(root) / "temp"
            if any(p.is_file() for p in temp.iterdir()):
                found.append(temp)
    return found


def recover_temp_dir(temp_dir: Path, log: LogCb | None = None) -> JobResult:
    """Пытается склеить оставшиеся после сбоя файлы в готовый mp4."""
    log = log or (lambda _m: None)
    target_dir = temp_dir.parent
    video: Path | None = None
    audio: Path | None = None

    files = [p for p in temp_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    for path in files:
        low = path.name.lower()
        ext = path.suffix.lower()
        if "audio" in low or ext in AUDIO_EXT:
            audio = path
        elif "video" in low or ext in VIDEO_EXT:
            video = path
    if not video:
        log(f"В {temp_dir} не найден видеофайл")
        return JobResult(False, str(temp_dir), error="видео не найден")

    name = re.sub(r"^(video|audio)__", "", video.stem)
    output = target_dir / f"{safe_filename(name)}.mp4"

    if audio and merge_with_ffmpeg(video, audio, output, log)[0]:
        for item in files:
            item.unlink(missing_ok=True)
        temp_dir.rmdir()
        return JobResult(True, str(temp_dir), output=output)

    if has_audio_stream(video) and remux_to_mp4(video, output):
        for item in files:
            item.unlink(missing_ok=True)
        temp_dir.rmdir()
        return JobResult(True, str(temp_dir), output=output)

    log(f"Не удалось обработать {temp_dir} автоматически — файлы оставлены")
    return JobResult(False, str(temp_dir), error="не удалось обработать temp")
