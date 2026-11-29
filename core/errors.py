"""Классификатор ошибок yt-dlp → понятные пользователю подсказки.

Главная задача — не путать разные причины:
  * нет авторизации          → «войдите в YouTube в браузере»
  * приватное/недоступное    → ничего не делать с cookie
  * возрастное ограничение   → нужен cookies.txt (браузерный профиль может не помочь)
  * лимит запросов           → подождать
  * cookie не читаются       → сменить браузер / закрыть Chrome
  * приватное видео          → это не ошибка настройки
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ErrorKind(str, Enum):
    NEED_LOGIN = "need_login"            # требуется вход в YouTube
    NO_COOKIES = "no_cookies"            # cookie не найдены в профиле браузера
    COOKIE_UNREADABLE = "cookie_unreadable"  # не удалось расшифровать/прочитать
    AGE_RESTRICTED = "age_restricted"     # возрастное ограничение
    PRIVATE_VIDEO = "private_video"       # приватное/недоступное видео
    RATE_LIMITED = "rate_limited"         # 429 / слишком много запросов
    NOT_FOUND = "not_found"               # видео удалено/не существует
    GEO_BLOCKED = "geo_blocked"           # недоступно в регионе
    NETWORK = "network"                   # сеть/соединение
    UNKNOWN = "unknown"


@dataclass
class ErrorInfo:
    kind: ErrorKind
    title: str        # короткий заголовок
    advice: str       # что делать пользователю
    retry_with_cookie: bool  # стоит ли пробовать другой источник cookie


# Порядок важен: более специфичные шаблоны — выше.
_RULES: list[tuple[ErrorKind, tuple[str, ...]]] = [
    (ErrorKind.NO_COOKIES, (
        "no cookies found",
        "could not find cookies",
        "cookies not found",
        "hint: you may have to",
        "could not copy",
    )),
    (ErrorKind.COOKIE_UNREADABLE, (
        "failed to decrypt",
        "unable to decrypt",
        "app-bound",
        "cannot decrypt",
        "dpapi",
        "no module named 'secretstorage'",
        "keyring",
        "could not open cookie",
    )),
    (ErrorKind.AGE_RESTRICTED, (
        "confirm your age",
        "age-restricted",
        "age restricted",
        "inappropriate for some users",
        "sign in to confirm your age",
    )),
    (ErrorKind.NEED_LOGIN, (
        "sign in to confirm you're not a bot",
        "sign in to confirm you’re not a bot",
        "sign in to confirm",
        "please sign in",
        "login required",
        "use --cookies",
        "the following content is not available on this app",
        "members-only",
        "join this channel",
    )),
    (ErrorKind.PRIVATE_VIDEO, (
        "private video",
        "this video is private",
        "video is unavailable",
        "this video is not available",
        "not available in your country",
        "who has blocked it",
        "account associated with this video has been terminated",
    )),
    (ErrorKind.GEO_BLOCKED, (
        "not available in your country",
        "blocked it in your country",
        "geo restricted",
        "georestricted",
    )),
    (ErrorKind.NOT_FOUND, (
        "video unavailable",
        "this video has been removed",
        "does not exist",
        "404",
        "has been terminated",
        "removed by the uploader",
    )),
    (ErrorKind.RATE_LIMITED, (
        "429",
        "too many requests",
        "rate limit",
        "try again later",
    )),
    (ErrorKind.NETWORK, (
        "getaddrinfo failed",
        "name or service not known",
        "connection refused",
        "connection reset",
        "timed out",
        "network is unreachable",
        "ssl",
    )),
]

_MESSAGES: dict[ErrorKind, tuple[str, str, bool]] = {
    ErrorKind.NEED_LOGIN: (
        "Требуется вход в YouTube",
        "Откройте браузер, войдите в YouTube (один раз достаточно).",
        # Другой браузер может иметь рабочий вход — пробуем его.
        True,
    ),
    ErrorKind.NO_COOKIES: (
        "Cookie не найдены в браузере",
        "В выбранном браузере нет входа в YouTube. Откройте его, войдите "
        "на youtube.com и попробуйте снова.",
        True,
    ),
    ErrorKind.COOKIE_UNREADABLE: (
        "Не удалось прочитать cookie браузера",
        "Chrome/Edge шифруют cookie — закройте браузер и повторите, "
        "или переключитесь на Firefox.",
        True,
    ),
    ErrorKind.AGE_RESTRICTED: (
        "Видео с возрастным ограничением",
        "Нужен вход в YouTube. Войдите в аккаунт в браузере и нажмите "
        "«Выполнить вход в YouTube».",
        True,
    ),
    ErrorKind.PRIVATE_VIDEO: (
        "Видео недоступно",
        "Видео приватное или недоступно вашему аккаунту. Это не ошибка cookie.",
        False,
    ),
    ErrorKind.GEO_BLOCKED: (
        "Недоступно в вашем регионе",
        "Видео заблокировано по региону. Cookie тут не помогут.",
        False,
    ),
    ErrorKind.NOT_FOUND: (
        "Видео не найдено",
        "Видео удалено или ссылка неверна.",
        False,
    ),
    ErrorKind.RATE_LIMITED: (
        "Слишком много запросов",
        "YouTube временно ограничил запросы. Подождите 10–15 минут.",
        False,
    ),
    ErrorKind.NETWORK: (
        "Ошибка сети",
        "Проверьте подключение к интернету или VPN.",
        False,
    ),
    ErrorKind.UNKNOWN: (
        "Ошибка",
        "",
        # Непонятную ошибку НЕ повторяем другим браузером: это почти всегда
        # не проблема cookie, а перебор всех браузеров только путает.
        False,
    ),
}


def classify(text: str) -> ErrorInfo:
    """Определяет вид ошибки по тексту из stderr/stdout yt-dlp."""
    low = (text or "").lower()
    for kind, patterns in _RULES:
        if any(p in low for p in patterns):
            title, advice, retry = _MESSAGES[kind]
            return ErrorInfo(kind=kind, title=title, advice=advice,
                             retry_with_cookie=retry)
    title, advice, retry = _MESSAGES[ErrorKind.UNKNOWN]
    return ErrorInfo(kind=ErrorKind.UNKNOWN, title=title, advice=advice,
                     retry_with_cookie=retry)


def advice_for(text: str) -> str:
    """Готовая строка для журнала: «заголовок — совет» (совет может быть пустым)."""
    info = classify(text)
    if info.advice:
        return f"{info.title} — {info.advice}"
    return info.title
