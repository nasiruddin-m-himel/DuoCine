"""Local JSON configuration persistence for DuoCine."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "display_name": "",
    "room_code": "",
    "vlc_path": "",
    "last_movie_dir": "",
    "broker_mode": "auto",
}

_VALID_BROKERS = {"auto", "emqx", "hivemq"}


def get_config_path() -> Path:
    """Return the user config file path under %APPDATA% (or home fallback)."""
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / "DuoCine" / "config.json"
    return Path.home() / ".duocine_config.json"


def load_config() -> dict[str, Any]:
    """Load configuration from disk, merging missing keys with defaults."""
    cfg = dict(DEFAULT_CONFIG)
    path = get_config_path()
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in DEFAULT_CONFIG:
                    if key in raw and isinstance(raw[key], str):
                        cfg[key] = raw[key]
    except (OSError, ValueError, TypeError):
        pass

    if cfg["broker_mode"] not in _VALID_BROKERS:
        cfg["broker_mode"] = "auto"
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    """Persist configuration safely to disk."""
    path = get_config_path()
    merged = dict(DEFAULT_CONFIG)
    for key in DEFAULT_CONFIG:
        if key in cfg and isinstance(cfg[key], str):
            merged[key] = cfg[key]
    if merged["broker_mode"] not in _VALID_BROKERS:
        merged["broker_mode"] = "auto"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    except (OSError, TypeError):
        pass
