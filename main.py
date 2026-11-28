"""Entry point for DuoCine."""

from __future__ import annotations

import ctypes

from duocine.ui import run_app


def main() -> None:
    """Enable high-DPI rendering on Windows and start the UI."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    run_app()


if __name__ == "__main__":
    main()
