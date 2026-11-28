"""Точка входа приложения.

Локальный запуск:
    .venv\\Scripts\\flet.exe run main.py
"""

from __future__ import annotations

import flet as ft

from ui.app_view import main

if __name__ == "__main__":
    ft.run(main, assets_dir="assets")
