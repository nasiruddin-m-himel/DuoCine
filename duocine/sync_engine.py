"""Playback synchronization engine bridging VLC and encrypted transport."""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

from duocine.vlc_client import VlcStatus


@dataclass
class SyncSnapshot:
    """Thread-safe snapshot consumed by the Tkinter UI."""

    transport_state: str = "disconnected"  # disconnected | connecting | connected | reconnecting
    broker_label: str = ""
    ping_ms: float | None = None

    local_vlc: VlcStatus | None = None
    partner_online: bool = False
    partner_name: str = "Partner"
    partner_state: str = "offline"
    partner_pos: float = 0.0
    partner_filename: str = ""
    partner_length: int = 0

    sync_badge: str = "Waiting"
    movie_offset_sec: float = 0.0


class SyncEngine:
    """Polls local VLC, broadcasts user actions, and smoothly corrects drift."""

    POLL_INTERVAL_SEC = 0.25
    HEARTBEAT_INTERVAL_SEC = 3.0
    PARTNER_TIMEOUT_SEC = 12.0
    SUPPRESS_REMOTE_SEC = 1.5

    def __init__(
        self,
        vlc: Any,
        transport: Any,
        ui_queue: queue.Queue[dict[str, Any]] | None = None,
    ) -> None:
        self.vlc = vlc
        self.transport = transport
        self.ui_queue = ui_queue

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._transport_state = "disconnected"
        self._broker_label = ""

        self._local_status = VlcStatus()
        self._last_vlc_state = "disconnected"
        self._last_vlc_pos = 0.0
        self._last_poll_mono = time.monotonic()
        self._last_heartbeat_mono = 0.0
        self._current_rate = 1.0
        self._suppress_until_mono = 0.0
        self._last_actor_id: str | None = None
        self._state_mismatch_since_mono: float | None = None

        self._partner_online = False
        self._partner_id = ""
        self._partner_name = "Partner"
        self._partner_state = "offline"
        self._partner_pos = 0.0
        self._partner_rate = 1.0
        self._partner_filename = ""
        self._partner_length = 0
        self._partner_sent_at = 0.0
        self._partner_last_seen_mono = 0.0

        self._movie_offset_sec = 0.0
        self._sync_badge = "Waiting"

    def _push_ui(self, kind: str, **payload: Any) -> None:
        if self.ui_queue is not None:
            self.ui_queue.put({"kind": kind, **payload})

    def set_transport_status(self, state: str, detail: str = "") -> None:
        """Update transport connection state from transport callbacks."""
        with self._lock:
            self._transport_state = state
            if state == "connected":
                self._broker_label = detail
            elif state == "disconnected":
                self._broker_label = ""
                self._partner_online = False
                self._partner_state = "offline"
                self._sync_badge = "Waiting"
        if state == "connected":
            self._push_ui("log", tag="system", text=f"Connected to private room via {detail}.")
        elif state == "disconnected" and detail:
            self._push_ui("log", tag="system", text=detail)

    def start(self) -> None:
        """Start the background 250ms VLC polling loop."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="duocine-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the background polling loop."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception:
                pass
            if self._stop_event.wait(self.POLL_INTERVAL_SEC):
                break

    def get_snapshot(self) -> SyncSnapshot:
        """Return a consistent snapshot of local & partner state for the UI."""
        with self._lock:
            now_wall = time.time()
            partner_pos = self._partner_pos
            if self._partner_online and self._partner_state == "playing" and self._partner_sent_at > 0:
                elapsed = min(
                    5.0,
                    max(0.0, (now_wall + self.transport.clock_offset_sec) - self._partner_sent_at),
                )
                partner_pos = max(0.0, self._partner_pos + elapsed * self._partner_rate)

            return SyncSnapshot(
                transport_state=self._transport_state,
                broker_label=self._broker_label,
                ping_ms=self.transport.ping_ms,
                local_vlc=self._local_status,
                partner_online=self._partner_online,
                partner_name=self._partner_name,
                partner_state=self._partner_state,
                partner_pos=partner_pos,
                partner_filename=self._partner_filename,
                partner_length=self._partner_length,
                sync_badge=self._sync_badge,
                movie_offset_sec=self._movie_offset_sec,
            )

    def adjust_movie_offset(self, delta_sec: float) -> float:
        """Shift local movie offset in seconds and return the new offset."""
        with self._lock:
            self._movie_offset_sec = round(max(-300.0, min(300.0, self._movie_offset_sec + delta_sec)), 1)
            return self._movie_offset_sec

    def reset_movie_offset(self) -> float:
        """Reset movie offset back to 0.0s."""
        with self._lock:
            self._movie_offset_sec = 0.0
            return 0.0

    def poll_once(self, now_mono: float | None = None, now_wall: float | None = None) -> None:
        """Execute one poll cycle: detect local VLC user actions and send heartbeats."""
        if now_mono is None:
            now_mono = time.monotonic()
        if now_wall is None:
            now_wall = time.time()

        status = self.vlc.get_status()
        events_to_send: list[tuple[str, dict[str, Any]]] = []
        partner_timed_out_name: str | None = None

        with self._lock:
            if self._partner_online and (now_mono - self._partner_last_seen_mono) > self.PARTNER_TIMEOUT_SEC:
                self._partner_online = False
                self._partner_state = "offline"
                self._sync_badge = "Waiting"
                partner_timed_out_name = self._partner_name

            self._local_status = status

            if not status.connected or status.state not in {"playing", "paused"}:
                self._last_vlc_state = status.state
                self._last_vlc_pos = status.pos
                self._last_poll_mono = now_mono
                if not self._partner_online:
                    self._sync_badge = "Waiting"
                if (
                    self.transport.connected
                    and (now_mono - self._last_heartbeat_mono) >= self.HEARTBEAT_INTERVAL_SEC
                ):
                    self._last_heartbeat_mono = now_mono
                    events_to_send.append((
                        "heartbeat",
                        {
                            "pos": 0.0,
                            "state": status.state,
                            "rate": 1.0,
                            "filename": "",
                            "length": 0,
                            "sent_at": now_wall,
                        },
                    ))
            else:
                was_active = self._last_vlc_state in {"playing", "paused"}
                if not was_active:
                    self._last_vlc_state = status.state
                    self._last_vlc_pos = status.pos
                    self._last_poll_mono = now_mono
                    self._current_rate = status.rate
                    self._last_heartbeat_mono = now_mono
                    if self.transport.connected:
                        events_to_send.append((
                            "heartbeat",
                            self._build_playback_payload(status, 1.0, now_wall),
                        ))
                else:
                    if now_mono >= self._suppress_until_mono:
                        if status.state != self._last_vlc_state:
                            self._last_actor_id = self.transport.client_id
                            if abs(self._current_rate - 1.0) > 0.01:
                                self.vlc.set_rate(1.0)
                                self._current_rate = 1.0
                            etype = "play" if status.state == "playing" else "pause"
                            events_to_send.append((
                                etype,
                                self._build_playback_payload(status, 1.0, now_wall),
                            ))
                            self._last_heartbeat_mono = now_mono
                        else:
                            dt = max(0.0, now_mono - self._last_poll_mono)
                            if status.state == "playing":
                                expected = dt * self._current_rate
                                jumped = abs((status.pos - self._last_vlc_pos) - expected) > 1.8
                            else:
                                jumped = abs(status.pos - self._last_vlc_pos) > 1.2
                            if jumped:
                                self._last_actor_id = self.transport.client_id
                                events_to_send.append((
                                    "seek",
                                    self._build_playback_payload(status, self._current_rate, now_wall),
                                ))
                                self._last_heartbeat_mono = now_mono

                    self._last_vlc_state = status.state
                    self._last_vlc_pos = status.pos
                    self._last_poll_mono = now_mono

                    if (
                        self.transport.connected
                        and (now_mono - self._last_heartbeat_mono) >= self.HEARTBEAT_INTERVAL_SEC
                    ):
                        self._last_heartbeat_mono = now_mono
                        events_to_send.append((
                            "heartbeat",
                            self._build_playback_payload(status, self._current_rate, now_wall),
                        ))

        if partner_timed_out_name:
            self._push_ui("log", tag="system", text=f"{partner_timed_out_name} went offline.")

        for etype, payload in events_to_send:
            self.transport.send(etype, payload)

    @staticmethod
    def _build_playback_payload(status: VlcStatus, rate: float, now_wall: float) -> dict[str, Any]:
        return {
            "pos": round(status.pos, 3),
            "state": status.state,
            "rate": round(rate, 3),
            "filename": status.filename,
            "length": status.length,
            "sent_at": now_wall,
        }

    def _estimate_target(self, msg: dict[str, Any], now_wall: float, offset_sec: float) -> float:
        sent_at = float(msg.get("sent_at", now_wall))
        elapsed = min(2.5, max(0.0, (now_wall + self.transport.clock_offset_sec) - sent_at))
        base_pos = float(msg.get("pos", 0.0))
        rate = float(msg.get("rate", 1.0))
        advance = elapsed * rate if msg.get("state") == "playing" else 0.0
        return max(0.0, base_pos + advance + offset_sec)

    def handle_remote_event(
        self,
        msg: dict[str, Any],
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> None:
        """Process an incoming decrypted event from the partner."""
        if now_mono is None:
            now_mono = time.monotonic()
        if now_wall is None:
            now_wall = time.time()

        etype = str(msg.get("type", ""))
        sender = str(msg.get("sender", ""))
        sender_name = str(msg.get("name") or "Partner")

        ui_logs: list[tuple[str, str]] = []
        reply_heartbeat: dict[str, Any] | None = None

        with self._lock:
            was_online = self._partner_online
            self._partner_id = sender
            self._partner_name = sender_name
            self._partner_last_seen_mono = now_mono

            if etype == "bye":
                self._partner_online = False
                self._partner_state = "offline"
                self._sync_badge = "Waiting"
                if was_online:
                    ui_logs.append(("system", f"{sender_name} left the room."))
            else:
                self._partner_online = True
                if not was_online and etype != "hello":
                    ui_logs.append(("system", f"{sender_name} is online."))

            if etype == "hello":
                if not was_online:
                    ui_logs.append(("system", f"{sender_name} joined the room."))
                reply_heartbeat = self._build_playback_payload(
                    self._local_status, self._current_rate, now_wall
                )
            elif etype == "chat":
                text = str(msg.get("text", "")).strip()
                if text:
                    ui_logs.append(("partner", f"{sender_name}: {text}"))
            elif etype == "reaction":
                emoji = str(msg.get("emoji", "")).strip()
                if emoji:
                    ui_logs.append(("reaction", f"{sender_name} reacted {emoji}"))
            elif etype in {"play", "pause", "seek"}:
                self._update_partner_playback_fields(msg)
                self._last_actor_id = sender
                self._state_mismatch_since_mono = None
                self._apply_remote_playback_action(etype, msg, now_mono, now_wall)
            elif etype == "heartbeat":
                self._update_partner_playback_fields(msg)
                self._maybe_correct_drift(msg, now_mono, now_wall)

        for tag, text in ui_logs:
            self._push_ui("log", tag=tag, text=text)

        if reply_heartbeat is not None and self.transport.connected:
            self.transport.send("heartbeat", reply_heartbeat)

    def _update_partner_playback_fields(self, msg: dict[str, Any]) -> None:
        self._partner_state = str(msg.get("state", "stopped"))
        try:
            self._partner_pos = float(msg.get("pos", 0.0))
        except (TypeError, ValueError):
            self._partner_pos = 0.0
        try:
            self._partner_rate = float(msg.get("rate", 1.0))
        except (TypeError, ValueError):
            self._partner_rate = 1.0
        self._partner_filename = str(msg.get("filename", ""))
        try:
            self._partner_length = int(msg.get("length", 0))
        except (TypeError, ValueError):
            self._partner_length = 0
        try:
            self._partner_sent_at = float(msg.get("sent_at", time.time()))
        except (TypeError, ValueError):
            self._partner_sent_at = time.time()

    def _apply_remote_playback_action(
        self,
        etype: str,
        msg: dict[str, Any],
        now_mono: float,
        now_wall: float,
    ) -> None:
        cur = self.vlc.get_status()
        self._local_status = cur
        if not cur.connected:
            return

        target = self._estimate_target(msg, now_wall, self._movie_offset_sec)
        if abs(self._current_rate - 1.0) > 0.01:
            self.vlc.set_rate(1.0)
            self._current_rate = 1.0

        self._suppress_until_mono = now_mono + self.SUPPRESS_REMOTE_SEC

        if etype == "pause":
            self.vlc.force_pause()
            if abs(cur.pos - target) > 0.9:
                self.vlc.seek(target)
            self._last_vlc_state = "paused"
            self._last_vlc_pos = target
            self._sync_badge = "In Sync"
        elif etype == "play":
            if abs(cur.pos - target) > 1.2:
                self.vlc.seek(target)
            self.vlc.force_resume()
            self._last_vlc_state = "playing"
            self._last_vlc_pos = target
            self._sync_badge = "In Sync"
        elif etype == "seek":
            self.vlc.seek(target)
            desired = str(msg.get("state", "paused"))
            if desired == "playing":
                self.vlc.force_resume()
                self._last_vlc_state = "playing"
            else:
                self.vlc.force_pause()
                self._last_vlc_state = "paused"
            self._last_vlc_pos = target
            self._sync_badge = "In Sync"

    def _maybe_correct_drift(self, msg: dict[str, Any], now_mono: float, now_wall: float) -> None:
        if not self._local_status.connected or self._local_status.state not in {"playing", "paused"}:
            self._sync_badge = "Waiting"
            return
        if self._partner_state not in {"playing", "paused"}:
            self._sync_badge = "Waiting"
            return

        if self._last_actor_id in {self.transport.client_id, self._partner_id}:
            leader = self._last_actor_id
        else:
            leader = min(self.transport.client_id, self._partner_id)

        if leader == self.transport.client_id:
            if abs(self._current_rate - 1.0) > 0.01:
                self.vlc.set_rate(1.0)
                self._current_rate = 1.0
            self._state_mismatch_since_mono = None
            self._sync_badge = "In Sync"
            return

        if now_mono < self._suppress_until_mono:
            return

        if self._local_status.state != self._partner_state:
            if self._state_mismatch_since_mono is None:
                self._state_mismatch_since_mono = now_mono
                return
            if (now_mono - self._state_mismatch_since_mono) > 4.0:
                self._state_mismatch_since_mono = None
                target = self._estimate_target(msg, now_wall, self._movie_offset_sec)
                self._suppress_until_mono = now_mono + self.SUPPRESS_REMOTE_SEC
                self.vlc.seek(target)
                if self._partner_state == "playing":
                    self.vlc.force_resume()
                else:
                    self.vlc.force_pause()
                self._last_vlc_state = self._partner_state
                self._last_vlc_pos = target
                self._sync_badge = "Re-syncing..."
            return

        self._state_mismatch_since_mono = None

        if self._local_status.state != "playing":
            if abs(self._current_rate - 1.0) > 0.01:
                self.vlc.set_rate(1.0)
                self._current_rate = 1.0
            self._sync_badge = "In Sync"
            return

        partner_now = self._estimate_target(msg, now_wall, self._movie_offset_sec)
        drift = partner_now - self._local_status.pos

        if abs(drift) <= 0.35:
            if abs(self._current_rate - 1.0) > 0.01:
                self.vlc.set_rate(1.0)
                self._current_rate = 1.0
            self._sync_badge = "In Sync"
        elif abs(drift) <= 1.8:
            target_rate = 1.04 if drift > 0 else 0.96
            if abs(self._current_rate - target_rate) > 0.005:
                self.vlc.set_rate(target_rate)
                self._current_rate = target_rate
            self._sync_badge = "Catching up..."
        else:
            self.vlc.seek(partner_now)
            if abs(self._current_rate - 1.0) > 0.01:
                self.vlc.set_rate(1.0)
                self._current_rate = 1.0
            self._suppress_until_mono = now_mono + 2.5
            self._last_vlc_pos = partner_now
            self._sync_badge = "Re-syncing..."

    def toggle_play_pause_together(self) -> bool:
        """Toggle local VLC play/pause and immediately broadcast to partner."""
        cur = self.vlc.get_status()
        if not cur.connected:
            return False

        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            self._suppress_until_mono = now_mono + 0.8
            self._last_actor_id = self.transport.client_id
            if abs(self._current_rate - 1.0) > 0.01:
                self.vlc.set_rate(1.0)
                self._current_rate = 1.0

            if cur.state == "playing":
                self.vlc.force_pause()
                new_state = "paused"
                etype = "pause"
            else:
                self.vlc.force_resume()
                new_state = "playing"
                etype = "play"

            self._last_vlc_state = new_state
            self._last_vlc_pos = cur.pos
            self._last_poll_mono = now_mono
            payload = {
                "pos": round(cur.pos, 3),
                "state": new_state,
                "rate": 1.0,
                "filename": cur.filename,
                "length": cur.length,
                "sent_at": now_wall,
            }

        self.transport.send(etype, payload)
        return True

    def force_sync_to_partner(self) -> bool:
        """Immediately jump local VLC to match partner's live position and state."""
        cur = self.vlc.get_status()
        if not cur.connected:
            return False

        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            if not self._partner_online or self._partner_state not in {"playing", "paused"}:
                return False
            elapsed = 0.0
            if self._partner_state == "playing" and self._partner_sent_at > 0:
                elapsed = min(
                    5.0,
                    max(0.0, (now_wall + self.transport.clock_offset_sec) - self._partner_sent_at),
                )
            target = max(0.0, self._partner_pos + elapsed * self._partner_rate + self._movie_offset_sec)
            self._suppress_until_mono = now_mono + 2.0
            self._last_actor_id = self._partner_id
            self.vlc.set_rate(1.0)
            self._current_rate = 1.0
            self.vlc.seek(target)
            if self._partner_state == "playing":
                self.vlc.force_resume()
            else:
                self.vlc.force_pause()
            self._last_vlc_state = self._partner_state
            self._last_vlc_pos = target
            self._sync_badge = "In Sync"

        self._push_ui("log", tag="system", text="Synced directly to partner.")
        return True

    def send_chat(self, text: str) -> bool:
        """Send an encrypted chat message to the room."""
        cleaned = text.strip()
        if not cleaned or not self.transport.connected:
            return False
        if self.transport.send("chat", {"text": cleaned}):
            self._push_ui("log", tag="you", text=f"{self.transport.display_name}: {cleaned}")
            return True
        return False

    def send_reaction(self, emoji: str) -> bool:
        """Send an encrypted quick reaction to the room."""
        if not emoji or not self.transport.connected:
            return False
        if self.transport.send("reaction", {"emoji": emoji}):
            self._push_ui("log", tag="reaction", text=f"You reacted {emoji}")
            return True
        return False
