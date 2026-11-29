"""Сохранение состояния приложения между запусками.

Что сохраняется в ``data_dir()/state.json``:
  * последние настройки интерфейса (папка, качество, архив, браузер);
  * статус входа в YouTube (какой браузер подтвердил вход и когда);
  * список уже скачанных файлов.

Формат намеренно простой JSON — его легко открыть глазами при отладке.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

STATE_VERSION = 1
MAX_HISTORY = 2000


@dataclass
class AppState:
    """Всё, что переживает перезапуск."""

    # --- настройки ---
    download_dir: str = ""
    quality: str = "Лучшее"
    skip_downloaded: bool = False

    # --- вход ---
    auth_browser: str = ""          # "Firefox" / "Chrome" / ...
    auth_verified_at: float = 0.0   # unix-time успешной проверки

    # --- история ---
    downloaded: list[dict] = field(default_factory=list)

    # --- очередь ссылок (незавершённые) ---
    queue: list[dict] = field(default_factory=list)

    # ------------------------------------------------------------------ #
    @property
    def auth_is_recent(self) -> bool:
        """Вход подтверждали в последние 24 часа."""
        return bool(self.auth_browser) and (time.time() - self.auth_verified_at) < 86400

    def set_queue(self, items: list[dict]) -> None:
        """Запоминает текущую очередь ссылок (url + состояние)."""
        self.queue = [i for i in items if isinstance(i, dict) and i.get("url")]

    def add_downloaded(self, url: str, title: str, path: str, size: int = 0) -> None:
        """Добавляет запись в историю (без дублей по url+path)."""
        self.downloaded = [
            d for d in self.downloaded
            if not (d.get("url") == url and d.get("path") == path)
        ]
        self.downloaded.append({
            "url": url,
            "title": title,
            "path": path,
            "size": size,
            "at": time.time(),
        })
        if len(self.downloaded) > MAX_HISTORY:
            del self.downloaded[: len(self.downloaded) - MAX_HISTORY]

    def is_downloaded(self, url: str) -> bool:
        return any(d.get("url") == url for d in self.downloaded)


# --------------------------------------------------------------------------- #
#  Файл
# --------------------------------------------------------------------------- #
def state_path() -> Path:
    return paths.data_dir() / "state.json"


def load() -> AppState:
    """Читает состояние; при любой ошибке возвращает пустое."""
    path = state_path()
    if not path.is_file():
        return AppState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppState()
    if not isinstance(raw, dict):
        return AppState()
    return AppState(
        download_dir=str(raw.get("download_dir") or ""),
        quality=str(raw.get("quality") or "Лучшее"),
        skip_downloaded=bool(raw.get("skip_downloaded", False)),
        auth_browser=str(raw.get("auth_browser") or ""),
        auth_verified_at=float(raw.get("auth_verified_at") or 0.0),
        downloaded=[d for d in (raw.get("downloaded") or []) if isinstance(d, dict)],
        queue=[q for q in (raw.get("queue") or []) if isinstance(q, dict)],
    )


def save(state: AppState) -> bool:
    """Атомарно записывает состояние (через временный файл)."""
    path = state_path()
    tmp = path.with_suffix(".json.tmp")
    payload = {
        "version": STATE_VERSION,
        "download_dir": state.download_dir,
        "quality": state.quality,
        "skip_downloaded": state.skip_downloaded,
        "auth_browser": state.auth_browser,
        "auth_verified_at": state.auth_verified_at,
        "downloaded": state.downloaded,
        "queue": state.queue,
    }
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        return False
