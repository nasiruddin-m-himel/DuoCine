"""Local VLC HTTP interface launcher and controller."""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

try:
    import winreg
except ImportError:
    winreg = None  # type: ignore[assignment]


@dataclass
class VlcStatus:
    """Snapshot of the local VLC player state."""

    connected: bool = False
    state: str = "disconnected"  # playing | paused | stopped | disconnected
    pos: float = 0.0
    length: int = 0
    rate: float = 1.0
    filename: str = ""


def find_vlc_executable(custom_path: str = "") -> str | None:
    """Locate vlc.exe on Windows from custom path, common dirs, registry, or PATH."""
    candidates: list[str] = []
    if custom_path.strip():
        candidates.append(custom_path.strip())

    candidates.extend([
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ])

    if winreg is not None:
        reg_keys = (
            r"SOFTWARE\VideoLAN\VLC",
            r"SOFTWARE\WOW6432Node\VideoLAN\VLC",
        )
        for subkey in reg_keys:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                    install_dir, _ = winreg.QueryValueEx(key, "InstallDir")
                    if isinstance(install_dir, str) and install_dir:
                        candidates.append(os.path.join(install_dir, "vlc.exe"))
            except OSError:
                continue

    which_vlc = shutil.which("vlc")
    if which_vlc:
        candidates.append(which_vlc)

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def pick_free_port() -> int:
    """Pick an available local TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class VlcClient:
    """Controls a local VLC instance via its loopback HTTP interface."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._port: int | None = None
        self._password: str = ""
        self._auth_header: str = ""
        self._last_length: int = 0

    def is_running(self) -> bool:
        """Return True if the managed VLC process is still alive."""
        with self._lock:
            return self._process is not None and self._process.poll() is None

    def attach(self, port: int, password: str, process: subprocess.Popen[bytes] | None = None) -> None:
        """Attach this client to an HTTP-enabled VLC port and password."""
        token = base64.b64encode(f":{password}".encode("utf-8")).decode("ascii")
        with self._lock:
            self._process = process
            self._port = port
            self._password = password
            self._auth_header = f"Basic {token}"

    def launch(self, vlc_path: str, movie_path: str, start_paused: bool = True) -> None:
        """Open movie_path in VLC with local HTTP control enabled."""
        if not os.path.isfile(vlc_path):
            raise FileNotFoundError(f"VLC executable not found: {vlc_path}")
        if not os.path.isfile(movie_path):
            raise FileNotFoundError(f"Movie file not found: {movie_path}")

        if self.is_running() and self.get_status().connected:
            self.load_file(movie_path)
            if start_paused:
                time.sleep(0.25)
                self.force_pause()
            return

        port = pick_free_port()
        password = secrets.token_urlsafe(15)
        cmd = [
            vlc_path,
            "--extraintf",
            "http",
            "--http-host",
            "127.0.0.1",
            "--http-port",
            str(port),
            "--http-password",
            password,
            "--no-qt-privacy-ask",
            "--no-qt-error-dialogs",
        ]
        if start_paused:
            cmd.append("--start-paused")
        cmd.append(movie_path)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.attach(port, password, process=proc)

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.detach()
                raise RuntimeError("VLC exited immediately after launching.")
            if self.get_status().connected:
                return
            time.sleep(0.25)

        raise RuntimeError("VLC did not respond on its local HTTP interface within 10 seconds.")

    def _request(self, query: str = "", timeout: float = 1.0) -> dict | None:
        """Send an authenticated GET request to VLC's status.json endpoint."""
        with self._lock:
            port = self._port
            auth = self._auth_header
        if not port or not auth:
            return None

        url = f"http://127.0.0.1:{port}/requests/status.json{query}"
        req = urllib.request.Request(url, headers={"Authorization": auth})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None

    def get_status(self) -> VlcStatus:
        """Fetch current VLC playback status."""
        data = self._request("", timeout=1.0)
        if data is None:
            return VlcStatus(connected=False, state="disconnected")

        raw_state = str(data.get("state", "stopped")).lower()
        state = raw_state if raw_state in {"playing", "paused", "stopped"} else "stopped"

        try:
            time_val = float(data.get("time") or 0.0)
        except (TypeError, ValueError):
            time_val = 0.0
        try:
            position = float(data.get("position") or 0.0)
        except (TypeError, ValueError):
            position = 0.0
        try:
            length = max(0, int(data.get("length") or 0))
        except (TypeError, ValueError):
            length = 0
        try:
            rate = float(data.get("rate") or 1.0)
        except (TypeError, ValueError):
            rate = 1.0

        with self._lock:
            self._last_length = length

        if length > 0 and 0.0 <= position <= 1.0:
            cand = position * length
            pos = cand if abs(cand - time_val) <= 2.0 else time_val
        else:
            pos = time_val
        pos = max(0.0, pos)

        filename = ""
        info = data.get("information")
        if isinstance(info, dict):
            cat = info.get("category")
            if isinstance(cat, dict):
                meta = cat.get("meta")
                if isinstance(meta, dict):
                    filename = str(meta.get("filename") or "")

        return VlcStatus(
            connected=True,
            state=state,
            pos=pos,
            length=length,
            rate=rate,
            filename=filename,
        )

    def force_pause(self) -> bool:
        """Pause playback (no-op if already paused)."""
        return self._request("?command=pl_forcepause", timeout=1.5) is not None

    def force_resume(self) -> bool:
        """Resume playback (no-op if already playing)."""
        return self._request("?command=pl_forceresume", timeout=1.5) is not None

    def seek(self, seconds: float) -> bool:
        """Seek to an integer second offset clamped to [0, length]."""
        target = max(0, int(round(seconds)))
        with self._lock:
            known_len = self._last_length
        if known_len > 0:
            target = min(target, known_len)
        return self._request(f"?command=seek&val={target}", timeout=1.5) is not None

    def set_rate(self, rate: float) -> bool:
        """Adjust playback speed clamped to [0.5, 2.0]."""
        clamped = min(2.0, max(0.5, float(rate)))
        return self._request(f"?command=rate&val={clamped:.2f}", timeout=1.5) is not None

    def load_file(self, movie_path: str) -> bool:
        """Load and play a local movie file inside the existing VLC instance."""
        uri = quote(Path(movie_path).resolve().as_uri(), safe="")
        return self._request(f"?command=in_play&input={uri}", timeout=1.5) is not None

    def add_subtitle(self, sub_path: str) -> bool:
        """Attach an external subtitle file to the active VLC playback."""
        uri = quote(Path(sub_path).resolve().as_uri(), safe="")
        return self._request(f"?command=addsubtitle&val={uri}", timeout=1.5) is not None

    def detach(self) -> None:
        """Clear local connection tracking without terminating the user's VLC window."""
        with self._lock:
            self._process = None
            self._port = None
            self._password = ""
            self._auth_header = ""
            self._last_length = 0

    def terminate(self) -> None:
        """Terminate the managed VLC process if still running (mainly for cleanup/tests)."""
        with self._lock:
            proc = self._process
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.detach()
