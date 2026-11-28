"""Tkinter desktop UI for DuoCine."""

from __future__ import annotations

import os
import queue
import secrets
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from duocine import APP_NAME, APP_VERSION
from duocine.config import load_config, save_config
from duocine.sync_engine import SyncEngine, SyncSnapshot
from duocine.transport import SyncTransport
from duocine.vlc_client import VlcClient, find_vlc_executable

_BG = "#12141c"
_CARD = "#1b1f2e"
_CARD_INNER = "#141722"
_INPUT_BG = "#23283b"
_BTN_BG = "#2b3248"
_BTN_HOVER = "#37405c"
_ACCENT = "#ff6b81"
_ACCENT_HOVER = "#ff526b"
_GREEN = "#2ed573"
_AMBER = "#f59e0b"
_RED = "#ef4444"
_TEXT = "#f1f5f9"
_MUTED = "#94a3b8"

_ROOM_WORDS = (
    "amber", "aurora", "berry", "breeze", "candle", "cherry", "cinema", "cloud",
    "clover", "cocoa", "comet", "coral", "cozy", "daisy", "dream", "ember",
    "velvet", "honey", "indigo", "iris", "jasmine", "lantern", "lilac", "lotus",
    "lunar", "maple", "meadow", "mocha", "moon", "nebula", "olive", "peach",
    "pearl", "petal", "pillow", "plum", "popcorn", "rain", "rose", "ruby",
    "saffron", "sky", "spark", "star", "sunset", "tea", "violet", "willow",
)


def format_hms(seconds: float) -> str:
    """Format non-negative seconds as HH:MM:SS."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def generate_room_code() -> str:
    """Generate a friendly but hard-to-guess shared room code."""
    w1 = secrets.choice(_ROOM_WORDS)
    w2 = secrets.choice(_ROOM_WORDS)
    w3 = secrets.choice(_ROOM_WORDS)
    num = secrets.randbelow(9000) + 1000
    return f"{w1}-{w2}-{w3}-{num}"


class DuoCineApp:
    """Main desktop application window."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} — Watch Together")
        self.root.geometry("540x780")
        self.root.minsize(490, 700)
        self.root.configure(bg=_BG)

        self.cfg = load_config()
        self.vlc = VlcClient()
        self.ui_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.transport: SyncTransport | None = None
        self.engine: SyncEngine | None = None
        self._connecting = False
        self._code_visible = False
        self._loaded_movie_name = ""

        self._setup_styles()
        self._build_ui()
        self._load_initial_values()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._tick)

    def _setup_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Duo.TCombobox",
            fieldbackground=_INPUT_BG,
            background=_BTN_BG,
            foreground=_TEXT,
            arrowcolor=_TEXT,
            borderwidth=0,
        )
        style.map(
            "Duo.TCombobox",
            fieldbackground=[("readonly", _INPUT_BG)],
            foreground=[("readonly", _TEXT)],
        )

    def _make_btn(
        self,
        parent: tk.Widget,
        text: str,
        command: Any,
        *,
        accent: bool = False,
        padx: int = 12,
        pady: int = 6,
        font_size: int = 9,
        bold: bool = False,
    ) -> tk.Button:
        bg = _ACCENT if accent else _BTN_BG
        hover = _ACCENT_HOVER if accent else _BTN_HOVER
        fg = "#ffffff" if accent else _TEXT
        weight = "bold" if bold else "normal"
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            disabledforeground="#64748b",
            relief="flat",
            bd=0,
            cursor="hand2",
            padx=padx,
            pady=pady,
            font=("Segoe UI", font_size, weight),
        )
        btn.bind("<Enter>", lambda _e: btn.configure(bg=hover) if str(btn["state"]) != "disabled" else None)
        btn.bind("<Leave>", lambda _e: btn.configure(bg=bg))
        return btn

    def _make_card(self, parent: tk.Widget, title: str) -> tk.Frame:
        outer = tk.Frame(parent, bg=_CARD, padx=14, pady=12)
        outer.pack(fill="x", pady=(0, 10))
        tk.Label(
            outer,
            text=title,
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        return outer

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=_BG, padx=16, pady=14)
        container.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(container, bg=_BG)
        header.pack(fill="x", pady=(0, 12))

        title_box = tk.Frame(header, bg=_BG)
        title_box.pack(side="left", fill="x", expand=True)
        tk.Label(
            title_box,
            text=f"{APP_NAME}",
            bg=_BG,
            fg=_TEXT,
            font=("Segoe UI", 18, "bold"),
        ).pack(side="left")
        tk.Label(
            title_box,
            text=f" v{APP_VERSION}",
            bg=_BG,
            fg=_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", pady=(6, 0))

        self.pill_label = tk.Label(
            header,
            text="  ● Offline  ",
            bg=_BTN_BG,
            fg=_MUTED,
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=4,
        )
        self.pill_label.pack(side="right")

        # Card 1: Private Room
        room_card = self._make_card(container, "PRIVATE ROOM (END-TO-END ENCRYPTED)")

        row1 = tk.Frame(room_card, bg=_CARD)
        row1.pack(fill="x", pady=(0, 8))

        name_col = tk.Frame(row1, bg=_CARD)
        name_col.pack(side="left", fill="x", expand=True, padx=(0, 10))
        tk.Label(name_col, text="Your Name", bg=_CARD, fg=_TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        self.var_name = tk.StringVar()
        self.entry_name = tk.Entry(
            name_col,
            textvariable=self.var_name,
            bg=_INPUT_BG,
            fg=_TEXT,
            insertbackground=_TEXT,
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.entry_name.pack(fill="x", ipady=5, pady=(3, 0))

        srv_col = tk.Frame(row1, bg=_CARD)
        srv_col.pack(side="right")
        tk.Label(srv_col, text="Relay Server", bg=_CARD, fg=_TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        self.var_broker = tk.StringVar(value="Auto")
        self.combo_broker = ttk.Combobox(
            srv_col,
            textvariable=self.var_broker,
            values=("Auto", "EMQX", "HiveMQ"),
            state="readonly",
            width=10,
            style="Duo.TCombobox",
            font=("Segoe UI", 9),
        )
        self.combo_broker.pack(ipady=3, pady=(3, 0))

        tk.Label(
            room_card,
            text="Secret Room Code (share only with your partner)",
            bg=_CARD,
            fg=_TEXT,
            font=("Segoe UI", 9),
        ).pack(anchor="w")

        row2 = tk.Frame(room_card, bg=_CARD)
        row2.pack(fill="x", pady=(3, 10))

        self.var_code = tk.StringVar()
        self.entry_code = tk.Entry(
            row2,
            textvariable=self.var_code,
            show="•",
            bg=_INPUT_BG,
            fg=_TEXT,
            insertbackground=_TEXT,
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.entry_code.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))

        self.btn_toggle_code = self._make_btn(row2, "Show", self._toggle_code_visibility, padx=8, pady=4)
        self.btn_toggle_code.pack(side="left", padx=(0, 4))

        self.btn_new_code = self._make_btn(row2, "New Code", self._generate_new_code, padx=8, pady=4)
        self.btn_new_code.pack(side="left", padx=(0, 4))

        self.btn_copy_code = self._make_btn(row2, "Copy", self._copy_code, padx=8, pady=4)
        self.btn_copy_code.pack(side="left")

        self.btn_connect = self._make_btn(
            room_card,
            "Connect to Private Room",
            self._toggle_connect,
            accent=True,
            bold=True,
            pady=8,
            font_size=10,
        )
        self.btn_connect.pack(fill="x")

        # Card 2: Movie & VLC
        vlc_card = self._make_card(container, "MOVIE & VLC PLAYER")

        vlc_row1 = tk.Frame(vlc_card, bg=_CARD)
        vlc_row1.pack(fill="x", pady=(0, 8))

        self.btn_pick_movie = self._make_btn(
            vlc_row1,
            "Pick Movie & Open VLC",
            self._pick_and_open_movie,
            accent=True,
            bold=True,
            pady=7,
            font_size=10,
        )
        self.btn_pick_movie.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_subtitle = self._make_btn(
            vlc_row1,
            "+ Subtitle",
            self._pick_subtitle,
            pady=7,
        )
        self.btn_subtitle.pack(side="left", padx=(0, 6))
        self.btn_subtitle.configure(state="disabled")

        self.btn_vlc_path = self._make_btn(
            vlc_row1,
            "VLC Path",
            self._pick_vlc_exe,
            pady=7,
        )
        self.btn_vlc_path.pack(side="left")

        self.lbl_movie_info = tk.Label(
            vlc_card,
            text="No movie loaded yet",
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.lbl_movie_info.pack(fill="x")

        self.lbl_duration_warn = tk.Label(
            vlc_card,
            text="",
            bg=_CARD,
            fg=_AMBER,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )
        self.lbl_duration_warn.pack(fill="x")

        status_box = tk.Frame(vlc_card, bg=_CARD_INNER, padx=10, pady=8)
        status_box.pack(fill="x", pady=(6, 8))

        left_status = tk.Frame(status_box, bg=_CARD_INNER)
        left_status.pack(side="left", fill="x", expand=True)

        self.lbl_you_status = tk.Label(
            left_status,
            text="You: VLC not open • 00:00:00",
            bg=_CARD_INNER,
            fg=_TEXT,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.lbl_you_status.pack(fill="x")

        self.lbl_partner_status = tk.Label(
            left_status,
            text="Partner: Offline • 00:00:00",
            bg=_CARD_INNER,
            fg=_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.lbl_partner_status.pack(fill="x", pady=(2, 0))

        self.lbl_sync_badge = tk.Label(
            status_box,
            text="Waiting",
            bg=_BTN_BG,
            fg=_MUTED,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        )
        self.lbl_sync_badge.pack(side="right")

        ctrl_row = tk.Frame(vlc_card, bg=_CARD)
        ctrl_row.pack(fill="x", pady=(0, 8))

        self.btn_play_pause = self._make_btn(
            ctrl_row,
            "Play / Pause Together",
            self._on_play_pause_together,
            bold=True,
            pady=7,
        )
        self.btn_play_pause.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_sync_now = self._make_btn(
            ctrl_row,
            "Sync to Partner Now",
            self._on_sync_to_partner,
            pady=7,
        )
        self.btn_sync_now.pack(side="left", fill="x", expand=True)

        offset_row = tk.Frame(vlc_card, bg=_CARD)
        offset_row.pack(fill="x")

        for label, delta in (("-1s", -1.0), ("-0.5s", -0.5)):
            self._make_btn(
                offset_row,
                label,
                lambda d=delta: self._adjust_offset(d),
                padx=8,
                pady=3,
                font_size=8,
            ).pack(side="left", padx=(0, 4))

        self.lbl_offset = tk.Label(
            offset_row,
            text="Offset: 0.0s",
            bg=_CARD,
            fg=_TEXT,
            font=("Segoe UI", 9, "bold"),
            padx=6,
        )
        self.lbl_offset.pack(side="left", expand=True)

        for label, delta in (("+0.5s", 0.5), ("+1s", 1.0)):
            self._make_btn(
                offset_row,
                label,
                lambda d=delta: self._adjust_offset(d),
                padx=8,
                pady=3,
                font_size=8,
            ).pack(side="left", padx=(0, 4))

        self._make_btn(
            offset_row,
            "Reset",
            self._reset_offset,
            padx=8,
            pady=3,
            font_size=8,
        ).pack(side="left")

        tk.Label(
            vlc_card,
            text="Use Offset only if your two movie files start at slightly different times.",
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x", pady=(4, 0))

        # Card 3: Quick Reactions & Chat
        chat_card = tk.Frame(container, bg=_CARD, padx=14, pady=12)
        chat_card.pack(fill="both", expand=True)

        tk.Label(
            chat_card,
            text="REACTIONS & PRIVATE CHAT",
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 6))

        react_row = tk.Frame(chat_card, bg=_CARD)
        react_row.pack(fill="x", pady=(0, 8))

        for emoji in ("❤️", "😂", "😮", "😭", "🍿", "⏸️ Wait!"):
            self._make_btn(
                react_row,
                emoji,
                lambda em=emoji: self._send_reaction(em),
                padx=8,
                pady=4,
                font_size=9,
            ).pack(side="left", padx=(0, 4))

        log_frame = tk.Frame(chat_card, bg=_CARD_INNER)
        log_frame.pack(fill="both", expand=True, pady=(0, 8))

        scrollbar = tk.Scrollbar(log_frame)
        scrollbar.pack(side="right", fill="y")

        self.txt_chat = tk.Text(
            log_frame,
            height=7,
            bg=_CARD_INNER,
            fg=_TEXT,
            relief="flat",
            wrap="word",
            state="disabled",
            font=("Segoe UI", 9),
            yscrollcommand=scrollbar.set,
            padx=8,
            pady=6,
        )
        self.txt_chat.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self.txt_chat.yview)

        self.txt_chat.tag_configure("time", foreground="#64748b")
        self.txt_chat.tag_configure("system", foreground=_MUTED)
        self.txt_chat.tag_configure("you", foreground=_ACCENT)
        self.txt_chat.tag_configure("partner", foreground=_GREEN)
        self.txt_chat.tag_configure("reaction", foreground=_AMBER)

        send_row = tk.Frame(chat_card, bg=_CARD)
        send_row.pack(fill="x")

        self.var_chat = tk.StringVar()
        self.entry_chat = tk.Entry(
            send_row,
            textvariable=self.var_chat,
            bg=_INPUT_BG,
            fg=_TEXT,
            insertbackground=_TEXT,
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.entry_chat.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))
        self.entry_chat.bind("<Return>", lambda _e: self._send_chat())

        self.btn_send = self._make_btn(send_row, "Send", self._send_chat, accent=True, padx=14, pady=5)
        self.btn_send.pack(side="right")

    def _load_initial_values(self) -> None:
        self.var_name.set(self.cfg.get("display_name") or "")
        saved_code = self.cfg.get("room_code") or ""
        if not saved_code:
            saved_code = generate_room_code()
        self.var_code.set(saved_code)

        mode_map = {"auto": "Auto", "emqx": "EMQX", "hivemq": "HiveMQ"}
        self.var_broker.set(mode_map.get(self.cfg.get("broker_mode", "auto"), "Auto"))

        vlc_exe = find_vlc_executable(self.cfg.get("vlc_path", ""))
        if vlc_exe:
            self.cfg["vlc_path"] = vlc_exe
            self._append_log("system", f"Ready! Found VLC at {vlc_exe}")
        else:
            self._append_log("system", "VLC not found automatically. Click 'VLC Path' to select vlc.exe.")

    def _save_current_config(self) -> None:
        rev_map = {"Auto": "auto", "EMQX": "emqx", "HiveMQ": "hivemq"}
        self.cfg["display_name"] = self.var_name.get().strip()
        self.cfg["room_code"] = self.var_code.get().strip()
        self.cfg["broker_mode"] = rev_map.get(self.var_broker.get(), "auto")
        save_config(self.cfg)

    def _toggle_code_visibility(self) -> None:
        self._code_visible = not self._code_visible
        self.entry_code.configure(show="" if self._code_visible else "•")
        self.btn_toggle_code.configure(text="Hide" if self._code_visible else "Show")

    def _generate_new_code(self) -> None:
        if self.transport is not None and self.transport.connected:
            messagebox.showinfo(APP_NAME, "Disconnect from the current room before generating a new code.")
            return
        self.var_code.set(generate_room_code())
        self._save_current_config()

    def _copy_code(self) -> None:
        code = self.var_code.get().strip()
        if not code:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(code)
        self._append_log("system", "Secret room code copied to clipboard.")

    def _toggle_connect(self) -> None:
        if self._connecting:
            return
        if self.transport is not None and self.transport.connected:
            self._disconnect()
            return

        name = self.var_name.get().strip() or "Me"
        code = self.var_code.get().strip()
        if not code:
            messagebox.showwarning(APP_NAME, "Please enter or generate a Secret Room Code first.")
            return

        self._save_current_config()
        rev_map = {"Auto": "auto", "EMQX": "emqx", "HiveMQ": "hivemq"}
        broker_mode = rev_map.get(self.var_broker.get(), "auto")

        self._connecting = True
        self.btn_connect.configure(text="Connecting...", state="disabled")
        self._set_inputs_locked(True)

        transport = SyncTransport(
            room_code=code,
            display_name=name,
            broker_mode=broker_mode,
        )
        engine = SyncEngine(self.vlc, transport, ui_queue=self.ui_queue)
        transport.on_event = engine.handle_remote_event
        transport.on_status = engine.set_transport_status

        self.transport = transport
        self.engine = engine
        engine.start()

        def _worker() -> None:
            try:
                transport.connect()
                self.ui_queue.put({"kind": "connect_ok"})
            except Exception as exc:
                self.ui_queue.put({"kind": "connect_err", "error": str(exc)})

        threading.Thread(target=_worker, daemon=True).start()

    def _disconnect(self) -> None:
        if self.engine is not None:
            self.engine.stop()
        if self.transport is not None:
            self.transport.disconnect()
        self.engine = None
        self.transport = None
        self._connecting = False
        self.btn_connect.configure(text="Connect to Private Room", state="normal")
        self._set_inputs_locked(False)
        self._append_log("system", "Disconnected from room.")

    def _set_inputs_locked(self, locked: bool) -> None:
        state = "disabled" if locked else "normal"
        self.entry_name.configure(state=state)
        self.entry_code.configure(state=state)
        self.btn_new_code.configure(state=state)
        self.combo_broker.configure(state="disabled" if locked else "readonly")

    def _pick_vlc_exe(self) -> None:
        path = filedialog.askopenfilename(
            title="Select vlc.exe",
            filetypes=[("VLC Executable", "vlc.exe"), ("Executables", "*.exe")],
        )
        if path and os.path.isfile(path):
            self.cfg["vlc_path"] = path
            self._save_current_config()
            self._append_log("system", f"VLC path set to {path}")

    def _pick_and_open_movie(self) -> None:
        vlc_exe = find_vlc_executable(self.cfg.get("vlc_path", ""))
        if not vlc_exe:
            messagebox.showwarning(
                APP_NAME,
                "VLC Media Player was not found. Please install VLC or click 'VLC Path' to select vlc.exe.",
            )
            return

        initial_dir = self.cfg.get("last_movie_dir", "")
        if not initial_dir or not os.path.isdir(initial_dir):
            initial_dir = str(Path.home() / "Videos")

        movie_path = filedialog.askopenfilename(
            title="Choose your movie file",
            initialdir=initial_dir,
            filetypes=[
                ("Video Files", "*.mkv *.mp4 *.avi *.mov *.m4v *.webm *.ts *.flv"),
                ("All Files", "*.*"),
            ],
        )
        if not movie_path:
            return

        self.cfg["vlc_path"] = vlc_exe
        self.cfg["last_movie_dir"] = str(Path(movie_path).parent)
        self._save_current_config()

        self._loaded_movie_name = Path(movie_path).name
        self.btn_pick_movie.configure(text="Opening VLC...", state="disabled")
        self._append_log("system", f"Opening {self._loaded_movie_name} in VLC (paused)...")

        def _launch() -> None:
            try:
                self.vlc.launch(vlc_exe, movie_path, start_paused=True)
                self.ui_queue.put({"kind": "vlc_ready", "name": Path(movie_path).name})
            except Exception as exc:
                self.ui_queue.put({"kind": "vlc_err", "error": str(exc)})

        threading.Thread(target=_launch, daemon=True).start()

    def _pick_subtitle(self) -> None:
        if not self.vlc.get_status().connected:
            messagebox.showinfo(APP_NAME, "Open a movie in VLC first before adding subtitles.")
            return
        initial_dir = self.cfg.get("last_movie_dir", "") or str(Path.home())
        sub_path = filedialog.askopenfilename(
            title="Select subtitle file",
            initialdir=initial_dir,
            filetypes=[("Subtitles", "*.srt *.ass *.ssa *.vtt *.sub"), ("All Files", "*.*")],
        )
        if sub_path:
            if self.vlc.add_subtitle(sub_path):
                self._append_log("system", f"Loaded subtitle: {Path(sub_path).name}")
            else:
                self._append_log("system", "Could not attach subtitle to VLC.")

    def _on_play_pause_together(self) -> None:
        if self.engine is None or self.transport is None or not self.transport.connected:
            messagebox.showinfo(APP_NAME, "Connect to your private room first.")
            return
        if not self.engine.toggle_play_pause_together():
            messagebox.showinfo(APP_NAME, "Open a movie in VLC first.")

    def _on_sync_to_partner(self) -> None:
        if self.engine is None or self.transport is None or not self.transport.connected:
            messagebox.showinfo(APP_NAME, "Connect to your private room first.")
            return
        if not self.engine.force_sync_to_partner():
            messagebox.showinfo(APP_NAME, "Make sure both you and your partner have a movie open in VLC.")

    def _adjust_offset(self, delta: float) -> None:
        if self.engine is None:
            messagebox.showinfo(APP_NAME, "Connect to a room first.")
            return
        new_val = self.engine.adjust_movie_offset(delta)
        self.lbl_offset.configure(text=f"Offset: {new_val:+.1f}s")

    def _reset_offset(self) -> None:
        if self.engine is None:
            self.lbl_offset.configure(text="Offset: 0.0s")
            return
        self.engine.reset_movie_offset()
        self.lbl_offset.configure(text="Offset: 0.0s")

    def _send_reaction(self, emoji: str) -> None:
        if self.engine is None or self.transport is None or not self.transport.connected:
            self._append_log("system", "Connect to a room first to send reactions.")
            return
        self.engine.send_reaction(emoji)

    def _send_chat(self) -> None:
        text = self.var_chat.get().strip()
        if not text:
            return
        if self.engine is None or self.transport is None or not self.transport.connected:
            self._append_log("system", "Connect to a room first to chat.")
            return
        if self.engine.send_chat(text):
            self.var_chat.set("")

    def _append_log(self, tag: str, text: str) -> None:
        stamp = time.strftime("%H:%M")
        self.txt_chat.configure(state="normal")
        self.txt_chat.insert("end", f"[{stamp}] ", "time")
        self.txt_chat.insert("end", f"{text}\n", tag)
        self.txt_chat.see("end")
        self.txt_chat.configure(state="disabled")

    def _tick(self) -> None:
        while True:
            try:
                evt = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            kind = evt.get("kind")
            if kind == "log":
                self._append_log(str(evt.get("tag", "system")), str(evt.get("text", "")))
            elif kind == "connect_ok":
                self._connecting = False
                self.btn_connect.configure(text="Disconnect", state="normal")
            elif kind == "connect_err":
                self._disconnect()
                messagebox.showerror(APP_NAME, f"Connection failed:\n{evt.get('error', '')}")
            elif kind == "vlc_ready":
                self.btn_pick_movie.configure(text="Pick Movie & Open VLC", state="normal")
                self._append_log("system", f"VLC ready ({evt.get('name', '')}).")
            elif kind == "vlc_err":
                self.btn_pick_movie.configure(text="Pick Movie & Open VLC", state="normal")
                messagebox.showerror(APP_NAME, f"Could not open VLC:\n{evt.get('error', '')}")

        self._refresh_status_labels()
        self.root.after(150, self._tick)

    def _refresh_status_labels(self) -> None:
        if self.engine is not None:
            snap = self.engine.get_snapshot()
        else:
            local = self.vlc.get_status() if self.vlc.is_running() else None
            snap = SyncSnapshot(local_vlc=local)

        # Header pill
        if snap.transport_state == "connected":
            if snap.partner_online:
                ping_txt = f" • {int(round(snap.ping_ms))}ms" if snap.ping_ms is not None else ""
                self.pill_label.configure(
                    text=f"  ● Connected with {snap.partner_name}{ping_txt}  ",
                    fg=_GREEN,
                )
            else:
                self.pill_label.configure(text="  ● Waiting for partner...  ", fg=_AMBER)
        elif snap.transport_state in {"connecting", "reconnecting"}:
            self.pill_label.configure(text="  ● Connecting...  ", fg=_AMBER)
        else:
            self.pill_label.configure(text="  ● Offline  ", fg=_MUTED)

        # Local VLC readout
        lv = snap.local_vlc
        if lv is not None and lv.connected:
            self.btn_subtitle.configure(state="normal")
            name = lv.filename or self._loaded_movie_name or "Movie loaded"
            len_txt = f" ({format_hms(lv.length)})" if lv.length > 0 else ""
            self.lbl_movie_info.configure(text=f"Movie: {name}{len_txt}", fg=_TEXT)
            state_lbl = lv.state.capitalize()
            self.lbl_you_status.configure(text=f"You: {state_lbl} • {format_hms(lv.pos)}")
        else:
            self.btn_subtitle.configure(state="disabled")
            self.lbl_movie_info.configure(text="No movie loaded yet", fg=_MUTED)
            self.lbl_you_status.configure(text="You: VLC not open • 00:00:00")

        # Partner readout
        if snap.partner_online:
            pstate = snap.partner_state.capitalize()
            self.lbl_partner_status.configure(
                text=f"{snap.partner_name}: {pstate} • {format_hms(snap.partner_pos)}",
                fg=_TEXT,
            )
        else:
            self.lbl_partner_status.configure(text="Partner: Offline • 00:00:00", fg=_MUTED)

        # Duration mismatch warning
        if (
            lv is not None
            and lv.connected
            and lv.length > 0
            and snap.partner_online
            and snap.partner_length > 0
            and abs(lv.length - snap.partner_length) > 5
        ):
            diff = abs(lv.length - snap.partner_length)
            self.lbl_duration_warn.configure(
                text=f"⚠ Movie durations differ by {diff}s — use Offset if scenes don't match."
            )
        else:
            self.lbl_duration_warn.configure(text="")

        # Sync badge
        badge_colors = {
            "In Sync": _GREEN,
            "Catching up...": _AMBER,
            "Re-syncing...": _AMBER,
            "Waiting": _MUTED,
        }
        self.lbl_sync_badge.configure(
            text=snap.sync_badge,
            fg=badge_colors.get(snap.sync_badge, _MUTED),
        )
        self.lbl_offset.configure(text=f"Offset: {snap.movie_offset_sec:+.1f}s")

    def _on_close(self) -> None:
        self._save_current_config()
        self._disconnect()
        self.vlc.detach()
        self.root.destroy()


def run_app() -> None:
    """Launch the DuoCine Tkinter application."""
    root = tk.Tk()
    DuoCineApp(root)
    root.mainloop()
