"""Главное окно приложения YouTube Downloader (Flet).

Структура окна:
  ┌ Панель инструментов ──────────────────────────────────────────────┐
  │ папка загрузки · качество · cookies · архив · обновить yt-dlp      │
  ├ Ссылки ───────────────────────────────────────────────────────────┤
  │ многострочное поле + «Добавить в список» / «Импорт из файла»       │
  ├ Очередь ──────────────────────────────────────────────────────────┤
  │ карточка на каждую ссылку: статус, панель прогресса, лог          │
  ├ Журнал ───────────────────────────────────────────────────────────┤
  │ общий технический лог                                              │
  └ Строка статуса + кнопки Старт / Стоп / Открыть папку               ┘
"""

from __future__ import annotations

import re
import threading
import time
import webbrowser
from pathlib import Path

import flet as ft

from core import jobs, paths, ytdlp_runner

APP_TITLE = "YouTube Downloader"
QUALITY_CHOICES = {
    "Лучшее": "best",
    "До 1080p": "1080",
    "До 720p": "720",
    "До 480p": "480",
    "До 360p": "360",
}

URL_RE = re.compile(r"https?://\S+")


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
        self.title_text = ft.Text(url, weight=ft.FontWeight.W_500, max_lines=2,
                                  overflow=ft.TextOverflow.ELLIPSIS, selectable=True,
                                  tooltip=url)
        self.status_text = ft.Text("В очереди", size=12, color=ft.Colors.GREY_600)
        self.bar = ft.ProgressBar(value=0, bar_height=6, color=ft.Colors.BLUE_400,
                                  visible=False)
        self.remove_btn = ft.IconButton(icon=ft.Icons.CLOSE, tooltip="Убрать из списка",
                                        on_click=lambda _e: on_remove(self))
        self.icon = ft.Icon(ft.Icons.HOURGLASS_EMPTY, size=20, color=ft.Colors.GREY_500)
        self._bar_target = 0.0

        self.padding = 10
        self.border_radius = 8
        self.bgcolor = ft.Colors.with_opacity(0.04, ft.Colors.ON_SURFACE)
        self._build_content()

    # ------------------------------------------------------------------ #
    def _build_content(self) -> None:
        """Собирает содержимое карточки с нуля (используется и при обновлении)."""
        children = [self.title_text, self.status_text, self.bar]
        if self.bar.visible:
            self.bar.value = self._bar_target
        self.content = ft.Row(
            [
                self.icon,
                ft.Column(children, spacing=3, expand=True),
                self.remove_btn,
            ],
            vertical_alignment=ft.CrossAxisAlignment.START,
            spacing=10,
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

        self._build_ui()
        self.refresh_tools()

    # ------------------------------------------------------------------ #
    #  UI
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        page = self.page
        page.title = APP_TITLE
        page.theme = ft.Theme(color_scheme_seed=ft.Colors.BLUE, use_material3=True)
        page.theme_mode = ft.ThemeMode.SYSTEM
        page.padding = 12
        try:
            page.window.width = 1100
            page.window.height = 820
            page.window.min_width = 820
            page.window.min_height = 600
        except Exception:  # noqa: BLE001 - на web-таргете window может отсутствовать
            pass

        # --- папка загрузки ---
        self.dir_field = ft.TextField(
            label="Папка загрузки", value=str(paths.default_downloads_dir()),
            dense=True, expand=True, read_only=False,
        )
        self.pick_dir_btn = ft.OutlinedButton("Выбрать…", icon=ft.Icons.FOLDER_OPEN,
                                              on_click=self.on_pick_dir)

        # --- качество ---
        self.quality_dd = ft.Dropdown(
            label="Качество", value="Лучшее", dense=True, width=170,
            options=[ft.DropdownOption(key=label, text=label) for label in QUALITY_CHOICES],
        )

        # --- cookies / архив ---
        self.cookies_field = ft.TextField(label="cookies.txt (необязательно)", dense=True,
                                          expand=True, value=str(self._default_cookies()))
        self.cookies_btn = ft.OutlinedButton("…", tooltip="Выбрать cookies.txt",
                                             on_click=self.on_pick_cookies)
        self.archive_switch = ft.Switch(label="Пропускать уже скачанные (archive)", value=False)

        # --- инструменты ---
        self.tools_text = ft.Text("", size=12, selectable=True)
        self.update_btn = ft.OutlinedButton("Обновить yt-dlp", icon=ft.Icons.SYSTEM_UPDATE,
                                            on_click=self.on_update_ytdlp)

        # --- ввод ссылок ---
        self.urls_field = ft.TextField(
            label="Ссылки на видео (по одной на строку, можно с #комментарием)",
            multiline=True, min_lines=3, max_lines=6, dense=True, expand=True,
        )
        self.add_btn = ft.FilledButton("Добавить в список", icon=ft.Icons.ADD,
                                       on_click=self.on_add_urls)
        self.import_btn = ft.OutlinedButton("Импорт из файла…", icon=ft.Icons.FILE_OPEN,
                                            on_click=self.on_import_file)
        self.clear_btn = ft.TextButton("Очистить список", icon=ft.Icons.DELETE_SWEEP,
                                       on_click=self.on_clear_list)

        # --- очередь ---
        self.jobs_list = ft.ListView(expand=True, spacing=6, auto_scroll=True)
        self.queue_empty = ft.Text("Список пуст — добавь ссылки выше.", color=ft.Colors.GREY_500)

        # --- журнал ---
        self.log_list = ft.ListView(expand=True, spacing=1, auto_scroll=True)
        self.log_container = ft.Container(
            content=self.log_list, height=150, border_radius=8, padding=8,
            bgcolor=ft.Colors.with_opacity(0.04, ft.Colors.ON_SURFACE),
        )

        # --- нижняя панель ---
        self.start_btn = ft.FilledButton("Старт", icon=ft.Icons.PLAY_ARROW,
                                         on_click=self.on_start)
        self.stop_btn = ft.OutlinedButton("Стоп", icon=ft.Icons.STOP,
                                          on_click=self.on_stop, disabled=True)
        self.open_dir_btn = ft.TextButton("Открыть папку", icon=ft.Icons.FOLDER,
                                          on_click=self.on_open_dir)
        self.recover_btn = ft.TextButton("Разобрать temp", icon=ft.Icons.BUILD,
                                         on_click=self.on_recover_temp,
                                         tooltip="Склеить файлы, оставшиеся после сбоев")
        self.summary_text = ft.Text("", size=12, weight=ft.FontWeight.W_500)
        self.save_failed_btn = ft.TextButton("Сохранить ошибки в файл", icon=ft.Icons.SAVE_ALT,
                                             on_click=self.on_save_failed, visible=False)

        page.add(
            ft.Column(
                [
                    ft.Row([ft.Icon(ft.Icons.MOVIE, color=ft.Colors.BLUE_400),
                            ft.Text(APP_TITLE, size=20, weight=ft.FontWeight.BOLD),
                            ft.Container(expand=True),
                            self.tools_text, self.update_btn],
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ft.Divider(height=1),
                    ft.Row([self.dir_field, self.pick_dir_btn, self.quality_dd]),
                    ft.Row([self.cookies_field, self.cookies_btn, self.archive_switch]),
                    ft.Row([self.urls_field]),
                    ft.Row([self.add_btn, self.import_btn, self.clear_btn,
                            ft.Container(expand=True), self.summary_text]),
                    ft.Container(content=ft.Column([self.queue_empty, self.jobs_list], expand=True),
                                 expand=True),
                    ft.Text("Журнал", size=12, weight=ft.FontWeight.W_500),
                    self.log_container,
                    ft.Divider(height=1),
                    ft.Row([self.start_btn, self.stop_btn, self.open_dir_btn,
                            self.recover_btn, ft.Container(expand=True), self.save_failed_btn]),
                ],
                expand=True,
                spacing=8,
            )
        )
        self._toggle_queue_empty()

    # ------------------------------------------------------------------ #
    #  Мелкие помощники
    # ------------------------------------------------------------------ #
    def _default_cookies(self) -> str:
        cand = paths.data_dir() / "cookies.txt"
        if cand.exists():
            return str(cand)
        # рядом со старыми скриптами, если приложение запущено из той же папки
        legacy = paths.PROJECT_DIR.parent / "app" / "cookies.txt"
        return str(legacy) if legacy.exists() else ""

    def _toggle_queue_empty(self) -> None:
        self.queue_empty.visible = not self.cards

    def log(self, message: str, level: str = "info") -> None:
        """Потокобезопасный лог (вызывается из рабочих потоков)."""
        colors = {"info": ft.Colors.ON_SURFACE_VARIANT, "warn": ft.Colors.ORANGE_600,
                  "error": ft.Colors.RED_400, "ok": ft.Colors.GREEN_600}
        stamp = time.strftime("%H:%M:%S")
        row = ft.Text(f"[{stamp}] {message}", size=11, selectable=True,
                      color=colors.get(level, ft.Colors.ON_SURFACE_VARIANT))
        with self._log_lock:
            self._pending_log.append(row)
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
        """Показывает наличие инструментов, затем (в фоне) их версии."""
        exe = paths.find_ytdlp()
        if exe is None:
            # обновлённая копия могла быть повреждена/удалена антивирусом —
            # убираем её и пробуем встроенный yt-dlp
            paths.reset_ytdlp_override()
            exe = paths.find_ytdlp()
        ff = paths.find_ffmpeg()
        fp = paths.find_ffprobe()
        self.tools_text.value = (
            f"yt-dlp: {exe.name if exe else 'не найден'}   ·   "
            f"ffmpeg: {'есть' if ff else 'НЕТ'}   ·   ffprobe: {'есть' if fp else 'НЕТ'}"
        )
        self.tools_text.color = ft.Colors.GREEN_600 if (exe and ff) else ft.Colors.RED_400
        self.safe_update(self.tools_text)

        def work():
            version = ytdlp_runner.ytdlp_version(timeout=15) if exe else ""
            self.post(self._apply_tools_version, version, bool(exe and ff))

        threading.Thread(target=work, daemon=True).start()

    async def _apply_tools_version(self, version: str, healthy: bool) -> None:
        self.tools_text.value = (
            f"yt-dlp: {version or 'не найден'}   ·   "
            f"ffmpeg: {'есть' if paths.find_ffmpeg() else 'НЕТ'}   ·   "
            f"ffprobe: {'есть' if paths.find_ffprobe() else 'НЕТ'}"
        )
        self.tools_text.color = ft.Colors.GREEN_600 if healthy else ft.Colors.RED_400
        self.safe_update(self.tools_text)

    # ------------------------------------------------------------------ #
    #  Обработчики: папка / cookies / качество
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
            self.safe_update(self.dir_field)

    async def on_pick_cookies(self, e) -> None:
        fp = ft.FilePicker()
        self.page.services.append(fp)
        try:
            files = await fp.pick_files(
                dialog_title="Выберите cookies.txt",
                allowed_extensions=["txt"],
                allow_multiple=False,
            )
        finally:
            self.page.services.remove(fp)
        if files:
            self.cookies_field.value = files[0].path or ""
            self.safe_update(self.cookies_field)

    async def on_import_file(self, e) -> None:
        fp = ft.FilePicker()
        self.page.services.append(fp)
        try:
            files = await fp.pick_files(
                dialog_title="Файл со ссылками (.txt)",
                allowed_extensions=["txt"],
                allow_multiple=False,
            )
        finally:
            self.page.services.remove(fp)
        if not files:
            return
        path = Path(files[0].path or "")
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as err:
            self.log(f"Не удалось прочитать {path.name}: {err}", "error")
            return
        urls = parse_urls(content)
        self.urls_field.value = (self.urls_field.value or "").rstrip() + "\n" + "\n".join(urls)
        self.log(f"Импортировано ссылок: {len(urls)} из {path.name}")
        self.safe_update(self.urls_field)

    # ------------------------------------------------------------------ #
    #  Обработчики: список
    # ------------------------------------------------------------------ #
    def on_add_urls(self, e) -> None:
        urls = parse_urls(self.urls_field.value or "")
        existing = {c.url for c in self.cards}
        added = 0
        for url in urls:
            if url in existing:
                continue
            existing.add(url)
            card = JobCard(url, self.on_remove_card)
            self.cards.append(card)
            self.jobs_list.controls.append(card)
            added += 1
        if added:
            self.urls_field.value = ""
            self.log(f"Добавлено в очередь: {added}")
        else:
            self.log("Новых ссылок не найдено", "warn")
        self._toggle_queue_empty()
        self.safe_update(self.jobs_list, self.urls_field, self.queue_empty)

    def on_remove_card(self, card: JobCard) -> None:
        if card in self.cards:
            self.cards.remove(card)
            if card in self.jobs_list.controls:
                self.jobs_list.controls.remove(card)
            self._toggle_queue_empty()
            self.safe_update(self.jobs_list, self.queue_empty)

    def on_clear_list(self, e) -> None:
        running = self.worker is not None and self.worker.is_alive()
        if running:
            self.log("Сначала остановите загрузку", "warn")
            return
        self.cards.clear()
        self.jobs_list.controls.clear()
        self._toggle_queue_empty()
        self.safe_update(self.jobs_list, self.queue_empty)

    # ------------------------------------------------------------------ #
    #  Обработчики: запуск / остановка
    # ------------------------------------------------------------------ #
    def on_start(self, e) -> None:
        if self.worker and self.worker.is_alive():
            return
        pending = [c for c in self.cards if c.status_text.value != "Готово"]
        if not pending:
            self.log("Сначала добавь ссылки в список", "warn")
            return
        if not paths.find_ytdlp():
            self.log("yt-dlp не найден — нажми «Обновить yt-dlp»", "error")
            return

        out_dir = Path(self.dir_field.value or paths.default_downloads_dir())
        cookies = Path(self.cookies_field.value) if (self.cookies_field.value or "").strip() else None
        if cookies and not cookies.is_file():
            self.log(f"cookies.txt не найден: {cookies}", "warn")
            cookies = None

        archive = (paths.data_dir() / "downloaded.txt") if self.archive_switch.value else None

        self.stop_requested.clear()
        self.start_btn.disabled = True
        self.stop_btn.disabled = False
        self.safe_update(self.start_btn, self.stop_btn)

        quality = QUALITY_CHOICES.get(self.quality_dd.value or "Лучшее", "best")
        self.worker = threading.Thread(
            target=self._worker_main,
            args=(pending, out_dir, cookies, quality, archive),
            daemon=True,
        )
        self.worker.start()

    def on_stop(self, e) -> None:
        self.stop_requested.set()
        self.log("Останавливаю после текущей загрузки…", "warn")
        if self.downloader:
            self.downloader.cancel()

    def _worker_main(self, cards, out_dir: Path, cookies, quality: str, archive) -> None:
        ok_count = 0
        failed: list[tuple[JobCard, str]] = []
        total = len(cards)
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
                downloader = jobs.Downloader(
                    out_dir=out_dir,
                    cookies=cookies,
                    preferred_quality=quality,
                    archive=archive,
                    on_log=lambda m, c=card: self._on_downloader_log(c, m),
                    on_stage=lambda s, c=card: self._set_card_status(c, s),
                    on_progress=lambda p, c=card: self._on_progress(c, p),
                )
                self.downloader = downloader
                try:
                    result = downloader.run(card.url)
                finally:
                    self.downloader = None

                if result.ok and result.output:
                    ok_count += 1
                    # перед сменой состояния дорисовываем полоску до конца,
                    # иначе на клиенте остаётся «недогруженный» кадр прогресса
                    self.post(self._apply_finish_progress, card)
                    size = result.output.stat().st_size if result.output.exists() else 0
                    self.post(self._apply_card_state, card, "done",
                              f"Готово: {result.output.name} ({ytdlp_runner.human_size(size)})")
                    self.log(f"✓ {result.title or card.url}", "ok")
                else:
                    self._set_card(card, "error", f"Ошибка: {result.error}")
                    failed.append((card, result.error))
                    self.log(f"✗ {card.url}: {result.error}", "error")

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
        target = Path(self.dir_field.value or paths.default_downloads_dir())
        try:
            target.mkdir(parents=True, exist_ok=True)
            webbrowser.open(target.as_uri())
        except Exception as err:  # noqa: BLE001
            self.log(f"Не удалось открыть папку: {err}", "error")

    def on_recover_temp(self, e) -> None:
        base = Path(self.dir_field.value or paths.default_downloads_dir())
        found = jobs.collect_temp_files(base)
        if not found:
            self.log("Папок temp с файлами не найдено")
            return
        self.log(f"Найдено папок temp: {len(found)}")

        def work():
            for temp in found:
                res = jobs.recover_temp_dir(temp, lambda m: self.log(m))
                if res.ok and res.output:
                    self.log(f"Восстановлено: {res.output}", "ok")
                else:
                    self.log(f"Не удалось восстановить: {temp} ({res.error})", "warn")

        threading.Thread(target=work, daemon=True).start()

    async def on_update_ytdlp(self, e) -> None:
        if getattr(self, "_updating", False):
            return
        self._updating = True
        self.update_btn.disabled = True
        self.safe_update(self.update_btn)
        self.log("Обновляю yt-dlp…")

        def work():
            success, message = ytdlp_runner.update_ytdlp(lambda m: self.log(m))
            self.log(message, "ok" if success else "error")
            self._updating = False
            self.post(self._after_update)

        threading.Thread(target=work, daemon=True).start()

    async def _after_update(self) -> None:
        self.update_btn.disabled = False
        self.refresh_tools()
        self.safe_update(self.update_btn)


def main(page: ft.Page) -> None:
    App(page)
