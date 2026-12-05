"""Обёртка над yt-dlp.exe.

yt-dlp запускается отдельным процессом (без pip-пакета) — это позволяет
обновлять его кнопкой и не тащить в сборку лишние зависимости.

Прогресс читается построчно благодаря ``--newline`` и
``--progress-template``: каждая загрузка отделена маркером ``@@YTDLP@@``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import paths

PROGRESS_MARK = "@@YTDLP@@"
YTDLP_UPDATE_URL = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
)

# --- формат строки прогресса ---------------------------------------------- #
# Не используем JSON: yt-dlp подставляет в шаблон «сырые» пути Windows
# (C:\Users\...), которые ломают JSON-экранирование. Вместо этого склеиваем
# поля через невидимый разделитель , а путь (filename) всегда стоит последним,
# чтобы его нельзя было спутать с остальными полями.
FIELD_SEP = ""
_PROGRESS_FIELDS = (
    "status",
    "downloaded_bytes",
    "total_bytes",
    "total_bytes_estimate",
    "speed",
    "eta",
    "title",
)
PROGRESS_TEMPLATE = "download:" + PROGRESS_MARK + FIELD_SEP.join(
    [f"%(progress.{f})s" for f in _PROGRESS_FIELDS] + ["%(progress.filename)s"]
)


@dataclass
class DownloadProgress:
    status: str = "downloading"
    downloaded: int = 0
    total: int = 0
    speed: float = 0.0
    eta: int | None = None
    filename: str = ""
    title: str = ""

    @property
    def percent(self) -> float:
        total = self.total or 0
        if total <= 0:
            return 0.0
        return max(0.0, min(100.0, self.downloaded * 100.0 / total))


@dataclass
class DownloadResult:
    ok: bool
    returncode: int = 0
    files: list[str] = field(default_factory=list)
    error: str = ""
    skipped: bool = False      # видео уже было в архиве — качать не нужно


@dataclass
class AuthCheck:
    """Результат проверки входа в YouTube."""

    ok: bool
    message: str = ""
    kind: Any = None   # core.errors.ErrorKind


# Нейтральное публичное видео для проверки авторизации.
TEST_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

# Проверочные ссылки по источникам. Для VK/OK важен не «вход» как таковой,
# а то, что профиль браузера рабочий и сервис доступен (приватные видео
# требуют входа, публичные — нет). Если проверка не удалась, это не
# блокирует скачивание: решение принимает сам yt-dlp при загрузке.
TEST_URLS: dict[str, str] = {
    "youtube": TEST_URL,
    "vk": "https://vk.com/video-220754053_456239090",
    "ok": "https://ok.ru/video/1122334455",
    "rutube": "https://rutube.ru/video/d5830d5fe5c173a5887790fb70ee96f8/",
    "mailru": "http://my.mail.ru/corp/hitech/video/news_hi-tech_mail_ru/1263.html",
}


def source_of(url: str) -> str:
    """Определяет источник ссылки: youtube | vk | ok | rutube | mailru | ''."""
    low = (url or "").lower()
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    if "vk.com" in low or "vkvideo.ru" in low or "vk.ru" in low:
        return "vk"
    if "ok.ru" in low or "odnoklassniki.ru" in low:
        return "ok"
    if "rutube.ru" in low:
        return "rutube"
    if "my.mail.ru" in low:
        return "mailru"
    return ""


def test_url_for(url: str) -> str:
    """Проверочная ссылка, соответствующая источнику исходного URL."""
    return TEST_URLS.get(source_of(url), TEST_URL)


# --------------------------------------------------------------------------- #
#  Вспомогательное
# --------------------------------------------------------------------------- #
def human_size(num: float | int | None) -> str:
    if not num:
        return "неизв."
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if num < 1024.0:
            return f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} ТБ"


def human_speed(bps: float | None) -> str:
    if not bps:
        return ""
    return f"{human_size(bps)}/с"


def human_duration(seconds: float | int | None) -> str:
    if not seconds:
        return "неизвестно"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}ч {m:02d}м {s:02d}с"
    if m:
        return f"{m}м {s:02d}с"
    return f"{s}с"


def _no_window() -> subprocess.STARTUPINFO | None:
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return si


def run_capture(args: list[str], timeout: int | None = 120) -> subprocess.CompletedProcess:
    """Запуск процесса с захватом вывода (UTF-8, скрытое окно)."""
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        startupinfo=_no_window(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def ytdlp_version(timeout: int = 30) -> str:
    exe = paths.find_ytdlp()
    if not exe:
        return ""
    try:
        return run_capture([str(exe), "--version"], timeout=timeout).stdout.strip()
    except Exception:
        return ""


def update_ytdlp(log: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Скачивает свежий yt-dlp.exe в папку данных пользователя."""
    import urllib.request

    def _log(msg: str) -> None:
        if log:
            log(msg)

    old = ytdlp_version()
    _log(f"Текущая версия yt-dlp: {old or 'не найдена'}")

    target = paths.ytdlp_update_target()
    tmp = target.with_suffix(".download")
    _log(f"Скачиваю {YTDLP_UPDATE_URL} ...")
    try:
        req = urllib.request.Request(
            YTDLP_UPDATE_URL,
            headers={"User-Agent": "VideoDownloaderFlet/1.0"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as f:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
        if target.exists():
            target.unlink()
        tmp.replace(target)
    except Exception as e:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"Не удалось скачать yt-dlp: {e}"

    new = ytdlp_version()
    if not new:
        return False, "Файл скачан, но yt-dlp не запускается (проверьте антивирус)."
    _log(f"Новая версия yt-dlp: {new}")
    return True, f"yt-dlp обновлён: {old or '—'} → {new}"


# --------------------------------------------------------------------------- #
#  Запуск загрузки
# --------------------------------------------------------------------------- #
class YtdlpRunner:
    """Запускает yt-dlp и транслирует прогресс/лог через callback'и.

    Cookie берутся только из профиля браузера (``--cookies-from-browser``).
    Файл cookies.txt не поддерживается намеренно: это фактически пароль
    от Google-аккаунта пользователя и легко утекает.
    """

    def __init__(
        self,
        ffmpeg: Path | None = None,
        archive: Path | None = None,
        browser: str | None = None,
    ) -> None:
        self.exe = paths.find_ytdlp()
        self.ffmpeg = ffmpeg or paths.find_ffmpeg()
        self.browser = browser
        self.archive = archive
        self._proc: subprocess.Popen | None = None
        self._cancelled = False

    # ------------------------------------------------------------------ #
    def available(self) -> bool:
        return self.exe is not None and Path(self.exe).is_file()

    def base_args(self, archive: bool = False) -> list[str]:
        """Общие аргументы yt-dlp.

        ``archive=False`` — для анализа информации (--dump-single-json):
        с --download-archive yt-dlp может ничего не вывести для уже
        скачанного видео, и разбор падает.
        """
        args = [
            str(self.exe),
            "--newline",
            "--no-colors",
            "--no-playlist",
            "--ignore-config",
            "--encoding", "utf-8",
            "--js-runtimes", "node",                  # решает JS-челленджи YouTube
            "--remote-components", "ejs:github",
            "--progress-template", PROGRESS_TEMPLATE,
        ]
        if self.ffmpeg:
            args += ["--ffmpeg-location", str(self.ffmpeg)]
        if self.browser:
            args += ["--cookies-from-browser", self.browser]
        if archive and self.archive:
            args += ["--download-archive", str(self.archive)]
        return args

    # ------------------------------------------------------------------ #
    def cookie_source_label(self) -> str:
        """Человекочитаемое описание источника cookie (для лога)."""
        if self.browser:
            name = self.browser.split(":", 1)[0]
            return f"cookie из браузера {name}"
        return "без cookie"

    # ------------------------------------------------------------------ #
    def info(self, url: str, timeout: int = 120) -> dict:
        """json-информация о видео без скачивания."""
        if not self.available():
            raise RuntimeError("yt-dlp не найден")
        args = self.base_args(archive=False) + ["--no-progress", "--dump-single-json", url]
        res = run_capture(args, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(_clean_error(res.stderr or res.stdout))

        out = (res.stdout or "").strip()
        if not out:
            # yt-dlp вернул успех, но ничего не вывел (бывает при сбоях cookie)
            detail = _clean_error(res.stderr or "")
            raise RuntimeError(detail if detail and detail != "неизвестная ошибка"
                               else "yt-dlp вернул пустой ответ")
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"некорректный ответ yt-dlp: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("yt-dlp вернул неожиданный ответ")
        return data

    # ------------------------------------------------------------------ #
    def check_auth(self, url: str = TEST_URL, timeout: int = 90) -> "AuthCheck":
        """Пробный запрос к YouTube: подтверждён ли вход.

        Возвращает AuthCheck(ok, message, kind) — не бросает исключений,
        чтобы UI мог просто показать результат.
        """
        from . import errors

        if not self.available():
            return AuthCheck(False, "yt-dlp не найден", errors.ErrorKind.UNKNOWN)
        try:
            info = self.info(url, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            info_err = errors.classify(text)
            return AuthCheck(False, f"{info_err.title}. {info_err.advice}".strip(),
                             info_err.kind)
        name = str(info.get("uploader") or info.get("channel") or "")
        return AuthCheck(True, f"Вход подтверждён ({name})" if name else "Вход подтверждён",
                         errors.ErrorKind.UNKNOWN)

    # ------------------------------------------------------------------ #
    def download(
        self,
        url: str,
        out_dir: Path,
        format_selector: str | None = None,
        on_progress: Callable[[DownloadProgress], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        out_template: str | None = None,
        use_archive: bool = False,
    ) -> DownloadResult:
        """Скачивает URL.

        ``use_archive=True`` включает --download-archive (пропуск уже
        скачанного). Для покачивания отдельных потоков (видео/аудио по
        format_id) архив не нужен — он бы пропустил сам поток.
        """
        if not self.available():
            return DownloadResult(False, -1, error="yt-dlp не найден")

        out_dir.mkdir(parents=True, exist_ok=True)
        out_tmpl = out_template or "%(title)s.%(ext)s"

        args = self.base_args(archive=use_archive)
        args += ["-o", str(out_dir / out_tmpl), "--no-simulate"]
        if format_selector:
            args += ["-f", format_selector]
        args.append(url)

        files: list[str] = []
        errors: list[str] = []
        _plain_lines: list[str] = []   # весь вывод — для распознавания «уже в архиве»
        self._cancelled = False

        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                startupinfo=_no_window(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:  # noqa: BLE001
            return DownloadResult(False, -1, error=f"Не удалось запустить yt-dlp: {e}")

        assert self._proc.stdout is not None
        self._handle_proc_output(
            self._proc, on_progress, on_log, files, errors, _plain_lines
        )

        rc = self._proc.wait()
        self._proc = None

        if self._cancelled:
            return DownloadResult(False, rc, files=files, error="Отменено пользователем")
        if rc != 0:
            return DownloadResult(False, rc, files=files, error=_clean_error("\n".join(errors)))
        # Видео уже было скачано ранее (--download-archive): rc=0, файлов нет.
        if use_archive and not files and any(
            "already been recorded in the archive" in e for e in errors + _plain_lines
        ):
            return DownloadResult(True, rc, files=files, skipped=True)
        return DownloadResult(True, rc, files=files)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _handle_proc_output(
        proc: subprocess.Popen,
        on_progress: Callable[[DownloadProgress], None] | None,
        on_log: Callable[[str], None] | None,
        files: list[str],
        errors: list[str],
        plain_lines: list[str] | None = None,
    ) -> None:
        """Читает stdout построчно: отделяет строки прогресса от обычного лога.

        Прогресс приходит строками ``@@YTDLP@@{"...": "..."}``, но JSON может
        быть разбит на несколько строк (поле ``filename`` экранируется), поэтому
        фрагменты склеиваются до полного объекта.
        """
        assert proc.stdout is not None

        def _balanced(text: str) -> bool:
            return text.count("{") <= text.count("}")

        def _emit(payload: str) -> None:
            if not on_progress:
                return
            try:
                on_progress(_parse_progress(payload))
            except Exception:  # noqa: BLE001 - прогресс не должен ломать загрузку
                pass

        def _handle_plain(segment: str) -> None:
            line = segment.rstrip("\r\n")
            if not line.strip():
                return
            if plain_lines is not None:
                plain_lines.append(line)
            for pattern in (
                r"\[download\] Destination: (.+)$",
                r'\[Merger\] Merging formats into "(.+)"',
                r"\[download\] (.+) has already been downloaded",
            ):
                m = re.search(pattern, line)
                if m and m.group(1).strip() not in files:
                    files.append(m.group(1).strip())
            if line.startswith("ERROR"):
                errors.append(line)
            name = title_from_filename(line)
            if name and on_log:
                on_log(f"Файл: {name}")
            if on_log:
                on_log(line)

        pending = ""
        for raw in proc.stdout:
            chunks = raw.split(PROGRESS_MARK)
            if not pending:
                _handle_plain(chunks[0])
            else:
                pending += chunks[0]
                if _balanced(pending):
                    _emit(pending)
                    pending = ""
            for chunk in chunks[1:]:
                if _balanced(chunk):
                    _emit(chunk)
                else:
                    pending = chunk
        if pending:
            _emit(pending)

    # ------------------------------------------------------------------ #
    def cancel(self) -> None:
        self._cancelled = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
#  Парсинг
# --------------------------------------------------------------------------- #
def title_from_filename(line: str) -> str:
    """Название видео из строки лога yt-dlp (``Destination:`` / ``Merging``)."""
    patterns = (
        r"\[download\] Destination: (.+?)(?:\.f\d+)?\.[a-z0-9]+$",
        r'\[Merger\] Merging formats into "(.+?)(?:\.f\d+)?\.[a-z0-9]+"$',
    )
    for pattern in patterns:
        m = re.search(pattern, line)
        if m:
            return Path(m.group(1)).name
    return ""


def _parse_progress(payload: str) -> DownloadProgress:
    """Разбирает строку прогресса (поля через FIELD_SEP, путь — последний)."""
    raw = (payload or "").strip()
    parts = raw.split(FIELD_SEP)
    if len(parts) < len(_PROGRESS_FIELDS):
        return DownloadProgress()
    values = dict(zip(_PROGRESS_FIELDS, parts[:len(_PROGRESS_FIELDS)]))
    filename = FIELD_SEP.join(parts[len(_PROGRESS_FIELDS):]).strip()

    def _num(key: str) -> float:
        text = str(values.get(key) or "").strip()
        try:
            return float(text)
        except ValueError:
            return 0.0

    def _txt(key: str) -> str:
        text = str(values.get(key) or "").strip()
        return "" if text in ("NA", "None") else text

    return DownloadProgress(
        status=_txt("status") or "downloading",
        downloaded=int(_num("downloaded_bytes")),
        total=int(_num("total_bytes")) or int(_num("total_bytes_estimate")),
        speed=_num("speed"),
        eta=int(_num("eta")) or None,
        filename=filename,
        title=_txt("title"),
    )


def _clean_error(text: str) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    errs = [ln for ln in lines if ln.startswith("ERROR")]
    if errs:
        return errs[-1].replace("ERROR: ", "", 1)
    return lines[-1] if lines else "неизвестная ошибка"
