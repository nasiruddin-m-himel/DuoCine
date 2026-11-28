# DuoCine

**DuoCine** is a lightweight, end-to-end encrypted Windows desktop app for watching local movie files together in **VLC Media Player**—built for smooth, stutter-free playback without needing a media server, port forwarding, or accounts.

---

## Why DuoCine?

Watching local `.mkv` or `.mp4` files together in VLC often suffers from stuttering, frequent hard-seeks, or awkward server setup. DuoCine keeps things simple and smooth:

- **Zero video streaming or uploading:** Both viewers play their own local movie file directly in VLC—full original quality, subtitles, and audio tracks with zero buffering.
- **Smooth drift correction:** Instead of constantly pausing or hard-jumping VLC on minor timing differences, DuoCine gently nudges playback speed (`1.04x` / `0.96x`) for small drifts (`0.35s – 1.8s`) and only hard-seeks on larger jumps (`> 1.8s`).
- **Real-time ping & clock-offset compensation:** Periodically measures round-trip latency and clock skew between both peers so play, pause, and seek events land on the exact frame.
- **End-to-end encrypted (`AES-256-GCM`):** All room events (playback state, timestamps, display names, reactions, and chat) are encrypted locally using keys derived (`PBKDF2-HMAC-SHA256`) from your Secret Room Code before leaving your PC.
- **Automatic relay failover:** Connects over TLS (`8883`) to `broker.emqx.io` with automatic fallback to `broker.hivemq.com`.
- **Movie Offset & Mismatch Warning:** Built-in `-1s / -0.5s / +0.5s / +1s` offset controls if one person's file starts slightly earlier or later, plus an automatic warning when file durations differ by more than 5 seconds.
- **Built-in Reactions & Private Chat:** One-click reactions (`❤️`, `😂`, `😮`, `😭`, `🍿`, `⏸️ Wait!`) and encrypted chat right inside the app.

---

## Quick Start (Windows)

1. Install **[VLC Media Player](https://www.videolan.org/vlc/)** on both PCs.
2. Download **`DuoCine.exe`** from the [Releases](../../releases) page (or build it from source below).
   - *Note:* On first launch, Windows SmartScreen may show *"Windows protected your PC"* for unsigned executables—click **More info** → **Run anyway**.
3. Open `DuoCine.exe` on both PCs:
   - Enter **Your Name**.
   - Click **New Code** → **Copy** and share the **Secret Room Code** privately with your partner.
   - Click **Connect to Private Room**.
4. Click **Pick Movie & Open VLC** and choose your local movie file (`.mkv`, `.mp4`, `.avi`, `.mov`, etc.).
   - Use **+ Subtitle** to attach an external `.srt` / `.ass` / `.vtt` subtitle file anytime.
5. Control playback directly in VLC or via **Play / Pause Together** and **Sync to Partner Now**.

---

## Building from Source

Requires **Python 3.11+** and **VLC Media Player** on Windows.

```bat
git clone <your-repo-url>
cd duocine
build.bat
```

`build.bat` creates a virtual environment, installs dependencies from `requirements.txt`, and outputs `dist\DuoCine.exe`.

To run the automated unit and integration tests:

```bat
.venv\Scripts\python.exe -m unittest tests/test_duocine.py -v
```

---

## Project Structure

- `main.py` — Application entry point with Windows high-DPI support
- `duocine/crypto.py` — `PBKDF2-HMAC-SHA256` key derivation and `AES-256-GCM` payload encryption
- `duocine/vlc_client.py` — Local VLC launcher and loopback HTTP (`127.0.0.1`) controller
- `duocine/transport.py` — TLS MQTT transport with broker failover and RTT/clock-offset ping estimator
- `duocine/sync_engine.py` — Playback state polling, echo suppression, and smooth drift correction
- `duocine/ui.py` — Dark-themed Tkinter desktop interface
- `duocine/config.py` — Local user preferences persistence (`%APPDATA%\DuoCine\config.json`)
- `tests/test_duocine.py` — Crypto, sync engine, live TLS MQTT, and live VLC HTTP tests
