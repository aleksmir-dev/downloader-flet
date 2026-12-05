"""Главное окно приложения Video Downloader (Flet): YouTube, OK, VK.

Структура окна:
  ┌ Панель инструментов ──────────────────────────────────────────────┐
  │ папка загрузки · качество · вход в YouTube · архив · обновить yt-dlp│
  ├ Ссылки ───────────────────────────────────────────────────────────┤
  │ многострочное поле + «Добавить в список» / «Импорт из файла»       │
  ├ Очередь ──────────────────────────────────────────────────────────┤
  │ карточка на каждую ссылку: статус, панель прогресса, лог          │
  ├ Журнал ───────────────────────────────────────────────────────────┤
  │ общий технический лог                                              │
  └ Строка статуса + кнопки Старт / Стоп / Открыть папку               ┘
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
import webbrowser
from pathlib import Path

import flet as ft

from core import browsers, errors, jobs, paths, state, ytdlp_runner

APP_TITLE = "Video Downloader — YouTube • OK • VK • RuTube • Mail.ru"

# Человекочитаемые названия источников (ключи — из ytdlp_runner.source_of)
SRC_LABELS = {"youtube": "YouTube", "vk": "VK", "ok": "OK",
              "rutube": "RuTube", "mailru": "Mail.ru"}
QUALITY_CHOICES = {
    "Лучшее": "best",
    "До 1080p": "1080",
    "До 720p": "720",
    "До 480p": "480",
    "До 360p": "360",
}

URL_RE = re.compile(r"https?://\S+")

# Сколько строк журнала хранить для копирования в буфер.
LOG_MAX_LINES = 5000


def _copy_via_powershell(text: str) -> bool:
    """Запасной путь копирования: PowerShell Set-Clipboard (Windows)."""
    import subprocess
    import tempfile

    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                         encoding="utf-8") as fh:
            tmp = fh.name
            fh.write(text)
        # -Raw читает UTF-8; Get-Content -Encoding utf8 обязателен для кириллицы
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Get-Content -LiteralPath '{tmp}' -Raw -Encoding utf8 | Set-Clipboard"],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0
    except Exception:  # noqa: BLE001
        return False
    finally:
        if tmp:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass


def parse_urls(text: str) -> list[str]:
    """Вытаскивает ссылки из произвольного текста (по одной на строку, с #комментариями)."""
    urls: list[str] = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        found = URL_RE.findall(line)
        urls.extend(found or [line])
    # уникальные, с сохранением порядка
    return list(dict.fromkeys(urls))


# --------------------------------------------------------------------------- #
#  Карточка задачи
# --------------------------------------------------------------------------- #
class JobCard(ft.Container):
    """Карточка одной ссылки: заголовок, статус, полоска прогресса."""

    _STYLES = {
        "pending": (ft.Icons.HOURGLASS_EMPTY, ft.Colors.GREY_500, "В очереди"),
        "working": (ft.Icons.DOWNLOADING, ft.Colors.BLUE_400, "Загрузка…"),
        "done": (ft.Icons.CHECK_CIRCLE, ft.Colors.GREEN_500, "Готово"),
        "failed": (ft.Icons.ERROR_OUTLINE, ft.Colors.RED_400, "Ошибка"),
        "cancelled": (ft.Icons.CANCEL, ft.Colors.ORANGE_400, "Отменено"),
    }

    def __init__(self, url: str, on_remove) -> None:
        super().__init__()
        self.url = url
        self.state = "pending"
        self.stage = ""                 # подпись текущего этапа («Скачивание 1080p…»)
        # высоту строки задаём явно — иначе Flutter добавляет большие
        # межстрочные отступы и карточка раздувается
        self.title_text = ft.Text(url, size=13, weight=ft.FontWeight.W_500, max_lines=1,
                                  overflow=ft.TextOverflow.ELLIPSIS, selectable=True,
                                  tooltip=url, height=18)
        self.status_text = ft.Text("В очереди", size=12, weight=ft.FontWeight.W_500,
                                   color=ft.Colors.GREY_600, max_lines=1,
                                   overflow=ft.TextOverflow.ELLIPSIS, height=16)
        self.bar = ft.ProgressBar(value=0, bar_height=5, color=ft.Colors.BLUE_400,
                                  visible=False)
        self.remove_btn = ft.IconButton(icon=ft.Icons.CLOSE, tooltip="Убрать из списка",
                                        icon_size=18, width=32, height=32,
                                        padding=0,
                                        style=ft.ButtonStyle(
                                            padding=0,
                                            mouse_cursor=ft.MouseCursor.CLICK,
                                        ),
                                        on_click=lambda _e: on_remove(self))
        self.icon = ft.Icon(ft.Icons.HOURGLASS_EMPTY, size=18, color=ft.Colors.GREY_500)
        self._bar_target = 0.0

        self.padding = ft.Padding.symmetric(horizontal=10, vertical=4)
        self.border_radius = 6
        self.bgcolor = ft.Colors.with_opacity(0.04, ft.Colors.ON_SURFACE)
        self._build_content()

    # ------------------------------------------------------------------ #
    def _build_content(self) -> None:
        """Собирает содержимое карточки с нуля (используется и при обновлении)."""
        if self.bar.visible:
            self.bar.value = self._bar_target
        # в одну строку: иконка + URL, ниже — статус/прогресс, всё вплотную
        info = ft.Column(
            [
                self.title_text,
                self.status_text,
                self.bar,
            ],
            spacing=0,
            tight=True,
            expand=True,
        )
        self.content = ft.Row(
            [
                self.icon,
                info,
                self.remove_btn,
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=8,
        )

    def rebuild(self) -> None:
        """Пересоздаёт дерево карточки — сбрасывает «застрявшие» обновления."""
        self._build_content()
        try:
            self.update()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    def set_progress(self, done: int, total: int, speed: float, eta: int | None) -> None:
        """Полоска + текст статуса с процентами, скоростью и ETA."""
        if self.state != "working":
            return
        pct = (done / total * 100.0) if total else 0.0
        self._set_bar(pct)

        parts = [f"{pct:.1f}%"]
        if total:
            parts.append(f"{ytdlp_runner.human_size(done)} / {ytdlp_runner.human_size(total)}")
        elif done:
            parts.append(ytdlp_runner.human_size(done))
        if speed:
            parts.append(ytdlp_runner.human_speed(speed))
        if eta:
            parts.append(f"осталось {ytdlp_runner.human_duration(eta)}")
        head = self.stage or "Загрузка"
        self.status_text.value = f"{head} · " + " · ".join(parts)

    def finish_progress(self) -> None:
        """Дотягивает полоску до 100 % после последнего кадра загрузки.

        yt-dlp может прислать итоговый кадр чуть меньше 100 % (или вовсе
        не прислать), а затем наступает склейка — без этого шага клиент
        так и оставляет полоску на «недогруженном» значении.
        """
        if self.state != "working":
            return
        self._set_bar(100.0)
        head = self.stage or "Загрузка"
        self.status_text.value = f"{head} · 100.0%"

    def _set_bar(self, pct: float) -> None:
        self._bar_target = max(0.0, min(100.0, pct)) / 100.0
        self.bar.value = self._bar_target
        self.bar.visible = True

    def set_state(self, state: str, message: str = "") -> None:
        icon, color, default = self._STYLES.get(state, self._STYLES["pending"])
        self.state = state
        self.icon.name = icon
        self.icon.color = color
        self.status_text.value = message or default
        self.status_text.color = color
        if state == "working":
            self._bar_target = 0.0
        else:
            self._bar_target = 1.0
        self.bar.visible = state == "working"
        self._build_content()

# --------------------------------------------------------------------------- #
#  Приложение
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, page: ft.Page) -> None:
        self.page = page
        self.cards: list[JobCard] = []
        self.worker: threading.Thread | None = None
        self.downloader: jobs.Downloader | None = None
        self.stop_requested = threading.Event()
        self._last_update = 0.0
        self._log_lock = threading.Lock()
        self._pending_log: list[str] = []
        self._log_lines: list[str] = []   # полный текст журнала для копирования
        self.state = state.load()          # настройки, вход и история скачиваний

        self._build_ui()
        self._apply_saved_state()
        # если папка ещё не сохранялась — фиксируем текущую, чтобы
        # она не терялась между запусками
        if not self.state.download_dir:
            self._save_settings()
        self.refresh_tools()

    # ------------------------------------------------------------------ #
    #  UI
    # ------------------------------------------------------------------ #
    # Единые размеры контролов: компактно, но кликабельно.
    CTRL_H = 34          # высота кнопок и полей
    MAIN_BTN_H = 38      # высота кнопок Старт/Стоп

    def _caption(self, text: str) -> ft.Container:
        """Заголовок секции фиксированной ширины — рядом с ним идут контролы."""
        return ft.Container(
            content=ft.Text(text, size=13, weight=ft.FontWeight.W_700,
                            color=ft.Colors.ON_SURFACE_VARIANT),
            width=104,
            alignment=ft.Alignment.CENTER_LEFT,
        )

    def _card(self, *controls, expand: bool = False) -> ft.Container:
        """Карточка секции без заголовка внутри (заголовок — в строке)."""
        return ft.Container(
            content=ft.Column(list(controls), spacing=8, tight=not expand, expand=expand),
            padding=ft.Padding.symmetric(horizontal=14, vertical=10),
            border_radius=10,
            bgcolor=ft.Colors.with_opacity(0.035, ft.Colors.ON_SURFACE),
            border=ft.Border.all(1, ft.Colors.with_opacity(0.08, ft.Colors.ON_SURFACE)),
            expand=expand,
        )

    def _build_ui(self) -> None:
        page = self.page
        page.title = f"{APP_TITLE} {paths.app_version()}"
        page.theme = ft.Theme(
            color_scheme_seed=ft.Colors.BLUE,
            use_material3=True,
            visual_density=ft.VisualDensity.COMPACT,
        )
        page.theme_mode = ft.ThemeMode.SYSTEM
        page.padding = 0
        try:
            page.window.width = 1120
            page.window.height = 820
            page.window.min_width = 900
            page.window.min_height = 640
        except Exception:  # noqa: BLE001
            pass

        # --- общий стиль полей ---
        h = self.CTRL_H
        # курсор-«рука» на всех кнопках (иначе Flutter показывает стрелку)
        self._btn_style = ft.ButtonStyle(mouse_cursor=ft.MouseCursor.CLICK)
        field_style = dict(
            height=h,
            text_size=13,
            filled=True,
            border_radius=6,
            border_color=ft.Colors.with_opacity(0.18, ft.Colors.ON_SURFACE),
            content_padding=ft.Padding.symmetric(horizontal=10, vertical=0),
        )

        # ------------------------------------------------------------ #
        #  Верхняя панель
        # ------------------------------------------------------------ #
        header = ft.Container(
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.MOVIE_CREATION_OUTLINED,
                            color=ft.Colors.BLUE_500, size=24),
                    ft.Text(APP_TITLE, size=17, weight=ft.FontWeight.W_600),
                    ft.Text(f"v{paths.app_version()}", size=12,
                            color=ft.Colors.with_opacity(0.5, ft.Colors.ON_SURFACE_VARIANT)),
                    ft.Container(expand=True),
                ],
                spacing=10,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.Padding.symmetric(horizontal=16, vertical=10),
            border=ft.Border.only(
                bottom=ft.BorderSide(1, ft.Colors.with_opacity(0.08, ft.Colors.ON_SURFACE))
            ),
        )

        # ------------------------------------------------------------ #
        #  ЗАГРУЗКА: caption + поле + кнопки + качество в одну строку
        # ------------------------------------------------------------ #
        self.dir_field = ft.TextField(
            value=self.state.download_dir or str(paths.default_downloads_dir()),
            expand=True,
            on_change=lambda _e: self._save_settings(),
            **field_style,
        )
        self.pick_dir_btn = ft.OutlinedButton(
            "Выбрать", icon=ft.Icons.FOLDER_OPEN, height=h,
            on_click=self.on_pick_dir,
            style=self._btn_style,
        )
        self.explorer_btn = ft.OutlinedButton(
            "Проводник", icon=ft.Icons.FOLDER, height=h,
            tooltip="Открыть папку загрузки в Проводнике Windows",
            on_click=self.on_open_dir,
            style=self._btn_style,
        )
        self.quality_dd = ft.Dropdown(
            value=self.state.quality if self.state.quality in QUALITY_CHOICES else "Лучшее",
            width=132,
            height=h,
            text_size=13,
            filled=True,
            border_radius=6,
            border_color=ft.Colors.with_opacity(0.18, ft.Colors.ON_SURFACE),
            content_padding=ft.Padding.symmetric(horizontal=10, vertical=0),
            options=[ft.DropdownOption(key=label, text=label) for label in QUALITY_CHOICES],
            on_select=lambda _e: self._save_settings(),
        )

        self.auth_status = ft.Text("Проверяю вход в YouTube…", size=13,
                                   color=ft.Colors.ON_SURFACE_VARIANT)

        destination_row = ft.Row(
            [
                self._caption("ЗАГРУЗКА"),
                ft.Container(content=self.dir_field, expand=True),
                self.pick_dir_btn,
                self.explorer_btn,
                ft.Container(
                    content=ft.Row(
                        [
                            ft.Text("Качество", size=13,
                                    color=ft.Colors.ON_SURFACE_VARIANT),
                            self.quality_dd,
                        ],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        tight=True,
                    ),
                ),
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        # статус входа в интерфейсе не дублируем — он пишется в журнал
        destination_card = self._card(destination_row)

        # ------------------------------------------------------------ #
        #  ССЫЛКИ: caption + поле в одну строку, кнопки под полем
        # ------------------------------------------------------------ #
        # Высота многострочного поля определяется min_lines/max_lines
        # (по умолчанию max_lines = 1, что и обрезало поле до одной строки).
        # Высоту задаём числом строк, а не height/expand.
        self.urls_field = ft.TextField(
            hint_text=(
                "Вставьте ссылки — по одной на строку. "
                "Поддерживаются YouTube, OK, VK, RuTube и Mail.ru."
            ),
            multiline=True,
            min_lines=6,
            max_lines=6,
            text_size=13,
            filled=True,
            border_radius=6,
            border_color=ft.Colors.with_opacity(0.18, ft.Colors.ON_SURFACE),
            content_padding=ft.Padding.symmetric(horizontal=10, vertical=8),
        )
        urls_field_box = ft.Container(content=self.urls_field, expand=True)
        # одинаковая ширина у всех трёх кнопок
        BTN_W = 132
        self.add_btn = ft.FilledButton(
            "Добавить", icon=ft.Icons.ADD, height=h, width=BTN_W,
            on_click=self.on_add_urls,
            style=self._btn_style,
        )
        self.clear_btn = ft.OutlinedButton(
            "Очистить", icon=ft.Icons.DELETE_SWEEP, height=h, width=BTN_W,
            on_click=self.on_clear_list,
            style=self._btn_style,
        )
        self.summary_text = ft.Text("", size=13, weight=ft.FontWeight.W_600)

        urls_row = ft.Row(
            [
                self._caption("ССЫЛКИ"),
                urls_field_box,
                ft.Column(
                    [self.add_btn, self.clear_btn],
                    spacing=6,
                    tight=True,
                ),
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.START,
        )
        urls_card = self._card(
            urls_row,
            # подсказка о поддерживаемых источниках
            ft.Row(
                [
                    ft.Container(width=114),
                    ft.Icon(ft.Icons.INFO_OUTLINE, size=14,
                            color=ft.Colors.with_opacity(0.5, ft.Colors.ON_SURFACE_VARIANT)),
                    ft.Text(
                        "Источники: YouTube (youtu.be, youtube.com), "
                        "OK (ok.ru/video/…), VK (vk.com/video…, vkvideo.ru), "
                        "RuTube (rutube.ru/video/…), "
                        "Mail.ru (my.mail.ru/…/<номер>.html). "
                        "Для YouTube нужен вход в браузере.",
                        size=12, color=ft.Colors.ON_SURFACE_VARIANT,
                    ),
                ],
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )

        # ------------------------------------------------------------ #
        #  ОЧЕРЕДЬ: caption слева, список растягивается
        # ------------------------------------------------------------ #
        self.jobs_list = ft.ListView(expand=True, spacing=6, auto_scroll=True,
                                     padding=ft.Padding.only(top=2, bottom=2))
        self.queue_empty = ft.Container(
            content=ft.Column(
                [
                    ft.Icon(ft.Icons.INBOX_OUTLINED, size=32,
                            color=ft.Colors.with_opacity(0.35, ft.Colors.ON_SURFACE)),
                    ft.Text("Список пуст", size=14, weight=ft.FontWeight.W_500,
                            color=ft.Colors.ON_SURFACE_VARIANT),
                ],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=4,
                tight=True,
            ),
            alignment=ft.Alignment.CENTER,
            expand=True,
        )
        queue_list = ft.Container(
            content=ft.Column([self.queue_empty, self.jobs_list], expand=True),
            expand=True,
        )
        queue_header = ft.Row(
            [
                self._caption("ОЧЕРЕДЬ"),
                ft.Container(expand=True),
                self.summary_text,
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        queue_card = ft.Container(
            content=ft.Column(
                [
                    queue_header,
                    ft.Row(
                        [ft.Container(width=114), queue_list],
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.START,
                        expand=True,
                    ),
                ],
                spacing=6,
                expand=True,
            ),
            padding=ft.Padding.symmetric(horizontal=14, vertical=10),
            border_radius=10,
            bgcolor=ft.Colors.with_opacity(0.035, ft.Colors.ON_SURFACE),
            border=ft.Border.all(1, ft.Colors.with_opacity(0.08, ft.Colors.ON_SURFACE)),
            expand=True,
        )

        # ------------------------------------------------------------ #
        #  ЖУРНАЛ
        # ------------------------------------------------------------ #
        self.log_list = ft.ListView(expand=True, spacing=2, auto_scroll=True,
                                    padding=ft.Padding.symmetric(horizontal=10, vertical=6))
        self.log_container = ft.Container(
            content=self.log_list,
            height=170,
            border_radius=8,
            bgcolor=ft.Colors.with_opacity(0.03, ft.Colors.ON_SURFACE),
            border=ft.Border.all(1, ft.Colors.with_opacity(0.08, ft.Colors.ON_SURFACE)),
            expand=True,
        )
        # Старт/Стоп живут справа от журнала — отдельная нижняя панель не нужна
        self.start_btn = ft.FilledButton(
            "Старт", icon=ft.Icons.PLAY_ARROW, height=self.MAIN_BTN_H, width=120,
            on_click=self.on_start,
            style=self._btn_style,
        )
        self.stop_btn = ft.OutlinedButton(
            "Стоп", icon=ft.Icons.STOP, height=self.MAIN_BTN_H, width=120,
            on_click=self.on_stop, disabled=True,
            style=self._btn_style,
        )
        self.save_failed_btn = ft.TextButton(
            "Сохранить ошибки", icon=ft.Icons.SAVE_ALT, height=h,
            on_click=self.on_save_failed, visible=False,
            style=self._btn_style,
        )
        log_actions = ft.Column(
            [
                self.start_btn,
                self.stop_btn,
                ft.TextButton("Копировать", icon=ft.Icons.COPY, height=h,
                              on_click=self.on_copy_log,
                              style=self._btn_style,
                              tooltip="Скопировать весь журнал в буфер обмена"),
                ft.TextButton("Копировать 10", icon=ft.Icons.CONTENT_COPY, height=h,
                              on_click=lambda e: self.on_copy_log(e, lines=10),
                              style=self._btn_style,
                              tooltip="Скопировать последние 10 строк"),
                self.save_failed_btn,
                ft.Container(expand=True),
            ],
            spacing=6,
            tight=True,
        )
        log_row = ft.Row(
            [self._caption("ЖУРНАЛ"), self.log_container, log_actions],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.STRETCH,
            expand=True,
        )
        log_card = self._card(log_row, expand=True)

        # ------------------------------------------------------------ #
        #  Сборка
        # ------------------------------------------------------------ #
        page.add(
            ft.Column(
                [
                    header,
                    ft.Container(
                        content=ft.Column(
                            [destination_card, urls_card, queue_card, log_card],
                            spacing=10,
                            expand=True,
                        ),
                        padding=ft.Padding.symmetric(horizontal=16, vertical=12),
                        expand=True,
                    ),
                ],
                spacing=0,
                expand=True,
            )
        )
        self._toggle_queue_empty()


    # ------------------------------------------------------------------ #
    #  Мелкие помощники
    # ------------------------------------------------------------------ #
    def _apply_saved_state(self) -> None:
        """Показывает сохранённый статус входа и восстанавливает историю."""
        st = self.state
        if st.auth_is_recent:
            self.auth_status.value = f"{st.auth_browser}: вход подтверждён (сохранён)"
            self.auth_status.color = ft.Colors.GREEN_600
        elif st.auth_browser:
            self.auth_status.value = (
                f"{st.auth_browser}: вход сохранён, проверяю заново…"
            )
            self.auth_status.color = ft.Colors.ON_SURFACE_VARIANT
        else:
            # статус неизвестен — проверяем автоматически в фоне
            self.auth_status.value = "Проверяю вход в YouTube…"
            self.auth_status.color = ft.Colors.ON_SURFACE_VARIANT

        if st.downloaded:
            self.log(
                f"История: {len(st.downloaded)} скачанных файлов. "
                f"Добавленные ранее ссылки помечаются как «Уже скачано»."
            )

        # восстанавливаем очередь ссылок из прошлого запуска
        if st.queue:
            restored = 0
            for item in st.queue:
                url = str(item.get("url") or "").strip()
                if not url or any(c.url == url for c in self.cards):
                    continue
                card = JobCard(url, self.on_remove_card)
                saved_state = str(item.get("state") or "")
                if saved_state in ("done", "failed", "cancelled", "pending"):
                    card.set_state(saved_state, str(item.get("message") or ""))
                self.cards.append(card)
                self.jobs_list.controls.append(card)
                restored += 1
            if restored:
                self._toggle_queue_empty()
                self.safe_update(self.jobs_list, self.queue_empty)
                self.log(f"Восстановлено из очереди: {restored}")

        # фоновая проверка входа, чтобы не писать «Вход не проверен»
        threading.Thread(target=self._check_auth_quietly, daemon=True).start()

    def _check_auth_quietly(self) -> None:
        """Проверяет вход на старте и ничего не открывает в браузере.

        Проверяются все источники, которые есть в очереди (YouTube, VK, OK),
        и для каждого ищется браузер, через который вход работает.
        Для VK/OK достаточно, что сервис доступен: публичные видео
        скачиваются и без входа.
        """
        try:
            sources = {ytdlp_runner.source_of(c.url) for c in self.cards}
            sources.discard("")
            if not sources:
                sources = {"youtube"}

            found = browsers.detect_browsers(check_login=True)
            if not found:
                self.post(self._apply_auth_instruction,
                          "Браузер не найден. Установите Firefox — он надёжнее.",
                          [])
                return
            with_login = browsers.browsers_with_login(found) or found

            for src in sorted(sources):
                test_url = ytdlp_runner.TEST_URLS.get(
                    src, ytdlp_runner.TEST_URL
                )
                label = SRC_LABELS.get(src, src)
                ok_label = ""
                for info in with_login:
                    profile = info.best_profile()
                    if not profile:
                        continue
                    runner = ytdlp_runner.YtdlpRunner(
                        browser=browsers.ytdlp_browser_arg(profile)
                    )
                    check = runner.check_auth(url=test_url)
                    if check.ok:
                        ok_label = f"{label}: {info.label} — {check.message}"
                        self.log(ok_label, "ok")
                        break
                    self.log(f"{label} / {info.label}: {check.message}", "warn")

                if not ok_label:
                    if src == "youtube":
                        # YouTube без входа не работает — просим войти
                        self.post(self._apply_auth_instruction,
                                  f"{label}: вход не подтверждён.",
                                  [b.label for b in found])
                    else:
                        # VK/OK: без входа доступны публичные видео
                        self.log(
                            f"{label}: вход не подтверждён — публичные видео "
                            f"скачиваются без него, приватные недоступны", "warn"
                        )

            self.post(self._apply_auth_ok)
        except Exception as exc:  # noqa: BLE001
            print(f"[auth] check failed: {exc!r}", flush=True)

    async def _apply_auth_ok(self) -> None:
        """Отмечает статус как проверенный, если он ещё нейтральный."""
        if self.auth_status.color == ft.Colors.ON_SURFACE_VARIANT:
            self.auth_status.value = "Вход проверен"
            self.auth_status.color = ft.Colors.GREEN_600
        self.safe_update(self.auth_status)

    async def _apply_login_result(self, ok: bool, message: str, browser_label) -> None:
        """Успешная проверка входа: зелёный статус + сохранение браузера."""
        self.auth_status.value = message
        self.auth_status.color = ft.Colors.GREEN_600 if ok else ft.Colors.ORANGE_600
        if ok:
            self.log(message, "ok")
            if browser_label:
                self._remember_auth(browser_label)
        self.safe_update(self.auth_status)

    async def _apply_auth_instruction(self, reason: str, installed: list) -> None:
        """Показывает статус и пишет пошаговую инструкцию в журнал."""
        self.auth_status.value = reason
        self.auth_status.color = ft.Colors.ORANGE_600
        self.safe_update(self.auth_status)

        browsers_txt = ", ".join(installed) if installed else "не найдены"
        self.log(reason, "warn")
        self.log(f"Найденные браузеры: {browsers_txt}", "warn")
        for line in (
            "Как включить вход в YouTube:",
            "  1. Откройте браузер (лучше Firefox).",
            "  2. Зайдите на https://www.youtube.com и войдите в аккаунт Google.",
            "  3. Убедитесь, что в браузере не включён мастер-пароль профиля.",
            "  4. Закройте браузер (для Chrome/Edge это важно) и нажмите",
            "     «Выполнить вход в YouTube» ещё раз.",
        ):
            self.log(line)

    def _save_queue(self) -> None:
        """Запоминает очередь ссылок, чтобы восстановить её после перезапуска."""
        items = [
            {
                "url": card.url,
                "state": getattr(card, "state", "pending"),
                "message": card.status_text.value or "",
            }
            for card in self.cards
        ]
        self.state.set_queue(items)
        state.save(self.state)

    def _save_settings(self) -> None:
        """Сохраняет настройки интерфейса (вызывается при их изменении)."""
        self.state.download_dir = self.dir_field.value or ""
        self.state.quality = self.quality_dd.value or "Лучшее"
        state.save(self.state)

    def _remember_auth(self, browser_label: str) -> None:
        """Запоминает подтверждённый вход, чтобы показать его после перезапуска."""
        self.state.auth_browser = browser_label
        self.state.auth_verified_at = time.time()
        state.save(self.state)

    def _remember_download(self, url: str, title: str, path: Path, size: int) -> None:
        self.state.add_downloaded(url, title, str(path), size)
        state.save(self.state)

    def _toggle_queue_empty(self) -> None:
        self.queue_empty.visible = not self.cards

    def log(self, message: str, level: str = "info") -> None:
        """Потокобезопасный лог (вызывается из рабочих потоков)."""
        colors = {"info": ft.Colors.ON_SURFACE_VARIANT, "warn": ft.Colors.ORANGE_600,
                  "error": ft.Colors.RED_400, "ok": ft.Colors.GREEN_600}
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {message}"
        row = ft.Text(line, size=13, selectable=True,
                      color=colors.get(level, ft.Colors.ON_SURFACE_VARIANT))
        with self._log_lock:
            self._pending_log.append(row)
            # полный текст для копирования (не обрезается как UI-список)
            self._log_lines.append(line)
            if len(self._log_lines) > LOG_MAX_LINES:
                del self._log_lines[: len(self._log_lines) - LOG_MAX_LINES]
        now = time.monotonic()
        if level in ("warn", "error", "ok") or now - self._last_update > 0.15:
            self._last_update = now
            self.post(self._flush_log)

    async def _flush_log(self) -> None:
        with self._log_lock:
            rows = self._pending_log[:]
            self._pending_log.clear()
        if not rows:
            return
        self.log_list.controls.extend(rows)
        if len(self.log_list.controls) > 400:
            del self.log_list.controls[: len(self.log_list.controls) - 400]
        try:
            self.log_list.update()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    #  Копирование журнала
    # ------------------------------------------------------------------ #
    def _log_text(self) -> str:
        with self._log_lock:
            return "\n".join(self._log_lines)

    async def on_copy_log(self, e, lines: int | None = None) -> None:
        """Копирует журнал в буфер обмена.

        ``lines`` — скопировать только последние N строк (удобно, когда
        нужен фрагмент, а всё выделять мышью неудобно).

        Основной путь — сервис ``ft.Clipboard``; если клиент его не поддерживает,
        на Windows используем PowerShell Set-Clipboard.
        """
        text = self._log_text()
        if lines:
            text = chr(10).join(text.splitlines()[-lines:])
        if not text.strip():
            self.log("Журнал пуст — копировать нечего", "warn")
            return
        copied = False
        try:
            clip = ft.Clipboard()
            self.page.services.append(clip)
            try:
                await clip.set(text)
                copied = True
            finally:
                self.page.services.remove(clip)
        except Exception as exc:  # noqa: BLE001 - платформа может не поддерживать
            print(f"[ui] Clipboard.set failed: {exc!r}", flush=True)
        if not copied and sys.platform == "win32":
            copied = _copy_via_powershell(text)
        if copied:
            what = f"последние {lines} строк" if lines else "журнал"
            self.log(f"Скопировано в буфер: {what} ({len(text)} символов)", "ok")
        else:
            self.log("Не удалось скопировать журнал в буфер обмена", "error")

    def post(self, fn, *args) -> None:
        """Выполняет fn(*args) в event-loop Flet (безопасно из рабочих потоков).

        run_task принимает только корутину, поэтому для синхронных функций
        подставляем обёртку.
        """
        import inspect

        if not inspect.iscoroutinefunction(fn):
            sync_fn = fn

            async def task() -> None:
                try:
                    sync_fn(*args)
                except Exception as exc:  # noqa: BLE001 - не должно «неметь» в лог
                    print(f"[ui] {sync_fn.__name__} failed: {exc!r}", flush=True)

            fn, args = task, ()
        try:
            self.page.run_task(fn, *args)
        except Exception:  # noqa: BLE001 - сессия могла закрыться
            pass

    def safe_update(self, *controls: ft.Control) -> None:
        for c in controls:
            try:
                c.update()
            except Exception:  # noqa: BLE001 - контрол мог уже удалиться
                pass

    # ------------------------------------------------------------------ #
    #  Инструменты / статус
    # ------------------------------------------------------------------ #
    def refresh_tools(self) -> None:
        """Проверяет инструменты в фоне; при проблеме — чинит автоматически.

        В интерфейсе версии не показываются: пользователю достаточно того,
        что программа работает. Диагностика пишется в журнал.
        """
        def work():
            exe = paths.find_ytdlp()
            version = ytdlp_runner.ytdlp_version(timeout=15) if exe else ""
            if not version:
                # рабочего yt-dlp нет (после установки встроенный может быть
                # битым) — скачиваем свежий автоматически
                self.log("yt-dlp не работает — скачиваю свежую версию…", "warn")
                ok, message = ytdlp_runner.update_ytdlp(lambda m: self.log(m))
                if ok:
                    self.log(message, "ok")
                    version = ytdlp_runner.ytdlp_version(timeout=15)
                else:
                    self.log(message, "error")
            if not paths.find_ffmpeg():
                self.log("ffmpeg не найден — склейка видео и звука будет недоступна",
                         "error")

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ #
    #  Обработчики: папка / качество
    # ------------------------------------------------------------------ #
    async def on_pick_dir(self, e) -> None:
        fp = ft.FilePicker()
        self.page.services.append(fp)
        try:
            path = await fp.get_directory_path(dialog_title="Куда сохранять видео",
                                               initial_directory=self.dir_field.value or None)
        finally:
            self.page.services.remove(fp)
        if path:
            self.dir_field.value = path
            self._save_settings()
            self.safe_update(self.dir_field)

    def on_add_urls(self, e) -> None:
        urls = parse_urls(self.urls_field.value or "")
        existing = {c.url for c in self.cards}
        added = 0
        known = 0
        for url in urls:
            if url in existing:
                continue
            existing.add(url)
            card = JobCard(url, self.on_remove_card)
            # помечаем ссылки, которые уже качались ранее (сохраняются между запусками)
            if self.state.is_downloaded(url):
                card.set_state("done", "Уже скачано ранее")
                known += 1
            self.cards.append(card)
            self.jobs_list.controls.append(card)
            added += 1
        if added:
            self.urls_field.value = ""
            msg = f"Добавлено в очередь: {added}"
            if known:
                msg += f" (из них уже скачано ранее: {known})"
            self.log(msg)
        else:
            self.log("Новых ссылок не найдено", "warn")
        self._toggle_queue_empty()
        self._save_queue()
        self.safe_update(self.jobs_list, self.urls_field, self.queue_empty)
        # в очереди появились новые источники (OK, VK, YouTube) — проверяем
        # вход для каждого, иначе куки для OK/VK никто не проверит
        if added:
            self._check_auth_quietly_async()

    def _check_auth_quietly_async(self) -> None:
        """Запускает проверку входа в фоне (не блокирует интерфейс)."""
        if getattr(self, "_auth_checking", False):
            return
        self._auth_checking = True

        def work():
            try:
                self._check_auth_quietly()
            finally:
                self._auth_checking = False

        threading.Thread(target=work, daemon=True).start()

    def on_remove_card(self, card: JobCard) -> None:
        if card in self.cards:
            self.cards.remove(card)
            if card in self.jobs_list.controls:
                self.jobs_list.controls.remove(card)
            self._toggle_queue_empty()
            self._save_queue()
            self.safe_update(self.jobs_list, self.queue_empty)

    def on_clear_list(self, e) -> None:
        running = self.worker is not None and self.worker.is_alive()
        if running:
            self.log("Сначала остановите загрузку", "warn")
            return
        self.cards.clear()
        self.jobs_list.controls.clear()
        self._toggle_queue_empty()
        self._save_queue()
        self.safe_update(self.jobs_list, self.queue_empty)

    # ------------------------------------------------------------------ #
    #  Обработчики: запуск / остановка
    # ------------------------------------------------------------------ #
    def on_start(self, e) -> None:
        """Запускает очередь.

        ВАЖНО: сначала переводим кнопки в «нажатое» состояние и отправляем
        это клиенту, и только потом делаем тяжёлую работу (проверка yt-dlp,
        разбор temp, детект браузеров) в фоновом потоке. Иначе интерфейс
        замирает на несколько секунд и кажется, что кнопка не нажалась.
        """
        if self.worker and self.worker.is_alive():
            return
        pending = [c for c in self.cards if c.status_text.value != "Готово"]
        if not pending:
            self.log("Сначала добавь ссылки в список", "warn")
            return

        # 1) Сразу визуальная реакция: старт неактивен, стоп доступен
        self.stop_requested.clear()
        self.start_btn.disabled = True
        self.stop_btn.disabled = False
        self.safe_update(self.start_btn, self.stop_btn)

        out_dir = Path(self.dir_field.value or paths.default_downloads_dir())

        # 2) Всё остальное — в фоне, интерфейс не блокируется
        def prepare() -> None:
            try:
                if not paths.find_ytdlp() or not ytdlp_runner.ytdlp_version(timeout=15):
                    self.log("yt-dlp не работает. Скачиваю свежую версию…", "warn")
                    ok, message = ytdlp_runner.update_ytdlp(lambda m: self.log(m))
                    self.log(message, "ok" if ok else "error")
                    if not ok:
                        self.post(self._start_aborted)
                        return

                # уже скачанное пропускаем всегда (зачем качать повторно)
                archive = paths.data_dir() / "downloaded.txt"

                # источники cookie: только браузеры (файл cookies.txt убран из-за
                # риска утечки — это фактически пароль от Google-аккаунта)
                sources = jobs.build_cookie_sources(log=self.log)
                if not sources:
                    self.log("Cookie не найдены — откройте браузер и войдите в YouTube",
                             "warn")

                # перед стартом всегда чиним оставшиеся temp-файлы от прошлых сбоев
                self._recover_temp_before_start(out_dir)

                quality = QUALITY_CHOICES.get(self.quality_dd.value or "Лучшее", "best")
                self.worker = threading.Thread(
                    target=self._worker_main,
                    args=(pending, out_dir, sources, quality, archive),
                    daemon=True,
                )
                self.worker.start()
            except Exception as exc:  # noqa: BLE001
                self.log(f"Не удалось запустить очередь: {exc}", "error")
                self.post(self._start_aborted)

        threading.Thread(target=prepare, daemon=True).start()

    async def _start_aborted(self) -> None:
        """Возвращает кнопки в исходное состояние, если старт не удался."""
        self.start_btn.disabled = False
        self.stop_btn.disabled = True
        self.safe_update(self.start_btn, self.stop_btn)

    def on_stop(self, e) -> None:
        self.stop_requested.set()
        self.log("Останавливаю после текущей загрузки…", "warn")
        if self.downloader:
            self.downloader.cancel()

    def _worker_main(self, cards, out_dir: Path, sources, quality: str, archive) -> None:
        ok_count = 0
        failed: list[tuple[JobCard, str]] = []
        total = len(cards)
        # индекс рабочего источника cookie; растёт при ошибке, связанной с cookie
        src_index = 0

        def make_downloader(src, card):
            return jobs.Downloader(
                out_dir=out_dir,
                browser=src.browser if src else None,
                preferred_quality=quality,
                archive=archive,
                on_log=lambda m, c=card: self._on_downloader_log(c, m),
                on_stage=lambda s, c=card: self._set_card_status(c, s),
                on_progress=lambda p, c=card: self._on_progress(c, p),
            )
        try:
            for idx, card in enumerate(cards, 1):
                # карточка в очереди: полоска прогресса не нужна
                card.bar.value = 0
                card.bar.visible = False
                if self.stop_requested.is_set():
                    self._set_card(card, "cancelled", "Отменено")
                    failed.append((card, "отменено"))
                    continue

                self._set_card(card, "working", f"Анализ… ({idx} из {total})")

                # Перебор источников cookie нужен только для YouTube:
                # у ok.ru cookie других браузеров не помогут.
                youtube_url = "youtube.com" in card.url or "youtu.be" in card.url

                result = None
                while True:
                    src = sources[src_index] if src_index < len(sources) else None
                    downloader = make_downloader(src, card)
                    self.downloader = downloader
                    try:
                        result = downloader.run(card.url)
                    finally:
                        self.downloader = None

                    if result.ok:
                        break
                    info = errors.classify(result.error or "")
                    if (not youtube_url or not info.retry_with_cookie
                            or src_index + 1 >= len(sources)):
                        break
                    src_index += 1
                    nxt = sources[src_index]
                    self.log(
                        f"{src.label if src else 'без cookie'}: {info.title}. "
                        f"Пробую {nxt.label}…", "warn"
                    )
                    self._set_card(card, "working", f"Повтор: {nxt.label}")

                if result is None:
                    result_ok = False
                else:
                    # «уже скачано» — тоже успех, даже если файл не найден
                    result_ok = bool(result.ok and (result.output or result.skipped))

                if result_ok:
                    ok_count += 1
                    self.post(self._apply_finish_progress, card)
                    if result.skipped and result.output is None:
                        self.post(self._apply_card_state, card, "done",
                                  "Уже скачано ранее")
                        self.log(f"✓ {result.title or card.url} — уже скачано", "ok")
                    else:
                        size = result.output.stat().st_size if result.output.exists() else 0
                        self.post(self._apply_card_state, card, "done",
                                  f"Готово: {result.output.name} ({ytdlp_runner.human_size(size)})")
                        self.log(f"✓ {result.title or card.url}", "ok")
                        # запоминаем в истории, чтобы после перезапуска не качать снова
                        self._remember_download(
                            card.url, result.title or result.output.name,
                            result.output, size,
                        )
                else:
                    err_text = result.error if result else "нет результата"
                    self._set_card(card, "error", f"Ошибка: {err_text}")
                    failed.append((card, err_text))
                    self.log(f"✗ {card.url}: {err_text}", "error")
                    advice = errors.classify(err_text).advice
                    if advice:
                        self.log(advice, "warn")

            self._set_card_summary(
                f"Успешно: {ok_count} из {total}" + (f"   ·   ошибок: {len(failed)}" if failed else "")
            )
            self._last_failed = [(c.url, err) for c, err in failed]
            self.post(self._apply_failed_button)
        except Exception as exc:  # noqa: BLE001
            self.log(f"Критическая ошибка: {exc}", "error")
        finally:
            self.post(self._worker_finished)

    async def _worker_finished(self) -> None:
        self.start_btn.disabled = False
        self.stop_btn.disabled = True
        self.safe_update(self.start_btn, self.stop_btn)
        self._save_queue()   # сохраняем итоговые состояния карточек
        await self._apply_failed_button()

    # ------------------------------------------------------------------ #
    #  Колбэки из рабочего потока
    # ------------------------------------------------------------------ #
    def _set_card(self, card: JobCard, state: str, message: str) -> None:
        self.post(self._apply_card_state, card, state, message)

    def _set_card_status(self, card: JobCard, message: str) -> None:
        """Смена этапа (Анализ / Скачивание / Видео / Аудио / Склейка)."""
        card.stage = message
        self.post(self._apply_stage_text, card, message)

    async def _apply_stage_text(self, card: JobCard, message: str) -> None:
        """Первый этап переводит карточку в working; дальше меняем только текст."""
        if card.state != "working":
            card.state = "working"
            card.set_state("working", message)
            card._build_content()
            self.safe_update(card)
            return
        card.status_text.value = message
        self.safe_update(card.status_text)

    def _build_and_update(self, card: JobCard) -> None:
        """Пересобирает содержимое карточки и отправляет его клиенту."""
        card._build_content()
        self.post(card.update)

    async def _apply_card_state(self, card: JobCard, state: str, message: str) -> None:
        card.state = state
        if state != "working":
            card.stage = ""
        card.set_state(state, message)
        self.safe_update(card)

    def _on_progress(self, card: JobCard, p) -> None:
        """Прогресс в фоновом потоке; UI обновляем через run_task (безопасно)."""
        if not getattr(card, "_diag", False):
            card._diag = True
            print(f"[progress] first frame: {p.downloaded}/{p.total} state={card.state!r}", flush=True)
        if getattr(card, "state", "pending") != "working":
            return
        now = time.monotonic()
        if now - getattr(card, "_last_paint", 0) < 0.1:
            return
        card._last_paint = now
        self.post(self._apply_progress, card, p)

    async def _apply_progress(self, card: JobCard, p) -> None:
        """Полоска + строка с процентами, скоростью и остатком времени."""
        if card.state != "working":
            return
        card.set_progress(p.downloaded, p.total, p.speed, p.eta)
        self.safe_update(card)

    async def _apply_finish_progress(self, card: JobCard) -> None:
        """Дорисовывает полоску до 100 % — вызывается в самом конце загрузки."""
        if card.state != "working":
            return
        card.finish_progress()
        self.safe_update(card, card.status_text)

    def _hide_progress(self, card: JobCard) -> None:
        pass  # прогресс отключён: карточка не показывает проценты

    def _refresh_layout(self) -> None:
        """Полная перерисовка списка после прогона."""
        try:
            self.jobs_list.update()
        except Exception:  # noqa: BLE001
            pass

    def _on_downloader_log(self, card: JobCard, message: str) -> None:
        if message.startswith("Файл: "):
            # настоящее название видео — показываем в карточке
            self.post(self._apply_card_title, card, message[6:].strip())
            return
        level = "error" if message.startswith("ERROR") else (
            "warn" if message.startswith("WARNING") else "info")
        self.log(message, level)

    async def _apply_card_title(self, card: JobCard, title: str) -> None:
        card.title_text.value = title
        self.safe_update(card)

    def _set_card_summary(self, text: str) -> None:
        self.post(self._apply_summary, text)

    async def _apply_failed_button(self) -> None:
        self.save_failed_btn.visible = bool(getattr(self, "_last_failed", []))
        self.safe_update(self.save_failed_btn)

    async def on_save_failed(self, e) -> None:
        items = getattr(self, "_last_failed", [])
        if not items:
            return
        fp = ft.FilePicker()
        self.page.services.append(fp)
        try:
            path = await fp.save_file(
                dialog_title="Сохранить неудавшиеся ссылки",
                file_name="failed_urls.txt",
                allowed_extensions=["txt"],
                src_bytes=("\n".join(u for u, _ in items) + "\n").encode("utf-8"),
            )
        finally:
            self.page.services.remove(fp)
        if path:
            self.log(f"Список ошибок сохранён: {path}")

    async def _apply_summary(self, text: str) -> None:
        self.summary_text.value = text
        self.safe_update(self.summary_text)

    # ------------------------------------------------------------------ #
    #  Прочее
    # ------------------------------------------------------------------ #
    def on_open_dir(self, e) -> None:
        """Открывает папку загрузки в Проводнике Windows (не в браузере)."""
        raw = (self.dir_field.value or "").strip().strip('"').strip("'")
        target = Path(raw) if raw else paths.default_downloads_dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            self.log(f"Не удалось создать папку {target}: {err}", "error")
            return
        if not target.is_dir():
            self.log(f"Папка не найдена: {target}", "error")
            return
        try:
            if os.name == "nt":
                # explorer.exe надёжнее os.startfile: не зависит от
                # ассоциаций и не открывает браузер
                import subprocess
                subprocess.Popen(["explorer", str(target)])
            else:
                import subprocess
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(target)], close_fds=True)
            self.log(f"Открываю папку: {target}")
        except Exception as err:  # noqa: BLE001
            self.log(f"Не удалось открыть папку: {err}", "error")

    def _recover_temp_before_start(self, base: Path) -> None:
        """Склеивает файлы, оставшиеся в папках temp после прошлых сбоев.

        Вызывается автоматически при нажатии «Старт» — отдельная кнопка
        не нужна.
        """
        try:
            found = jobs.collect_temp_files(base)
        except Exception as exc:  # noqa: BLE001
            self.log(f"Не удалось проверить temp: {exc}", "warn")
            return
        if not found:
            return
        self.log(f"Найдено папок temp: {len(found)} — разбираю перед загрузкой")
        for temp in found:
            try:
                res = jobs.recover_temp_dir(temp, lambda m: self.log(m))
            except Exception as exc:  # noqa: BLE001
                self.log(f"Ошибка разбора {temp}: {exc}", "warn")
                continue
            if res.ok and res.output:
                self.log(f"Восстановлено: {res.output}", "ok")
            else:
                self.log(f"Не удалось восстановить: {temp} ({res.error})", "warn")


def main(page: ft.Page) -> None:
    App(page)
