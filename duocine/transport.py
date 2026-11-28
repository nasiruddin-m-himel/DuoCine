"""Encrypted TLS MQTT transport with broker failover and clock-offset ping."""

from __future__ import annotations

import ssl
import statistics
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable

import certifi
import paho.mqtt.client as mqtt

from duocine.crypto import decrypt_payload, derive_room_secrets, encrypt_payload

BROKERS: dict[str, tuple[str, int, str]] = {
    "emqx": ("broker.emqx.io", 8883, "EMQX"),
    "hivemq": ("broker.hivemq.com", 8883, "HiveMQ"),
}

_QOS1_EVENTS = {"hello", "bye", "play", "pause", "seek", "chat", "reaction", "sync_req"}


class SyncTransport:
    """Manages an E2E-encrypted MQTT over TLS session for a private room."""

    def __init__(
        self,
        room_code: str,
        display_name: str,
        client_id: str | None = None,
        broker_mode: str = "auto",
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[[str, str], None] | None = None,
    ) -> None:
        self.client_id = client_id or uuid.uuid4().hex[:16]
        self.display_name = display_name.strip() or "Me"
        self.broker_mode = broker_mode if broker_mode in {"auto", "emqx", "hivemq"} else "auto"
        self.on_event = on_event
        self.on_status = on_status

        self.topic_id, self.enc_key = derive_room_secrets(room_code)
        self.topic = f"duocine/v1/{self.topic_id}/events"

        self._lock = threading.Lock()
        self._client: mqtt.Client | None = None
        self._connected = False
        self._active_broker_label = ""
        self._stop_event = threading.Event()
        self._ping_thread: threading.Thread | None = None

        self._rtt_samples: deque[float] = deque(maxlen=5)
        self._offset_samples: deque[float] = deque(maxlen=5)
        self._ping_ms: float | None = None
        self._clock_offset_sec: float = 0.0

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def active_broker(self) -> str:
        with self._lock:
            return self._active_broker_label

    @property
    def ping_ms(self) -> float | None:
        with self._lock:
            return self._ping_ms

    @property
    def clock_offset_sec(self) -> float:
        with self._lock:
            return self._clock_offset_sec

    def _emit_status(self, state: str, detail: str = "") -> None:
        if self.on_status is not None:
            try:
                self.on_status(state, detail)
            except Exception:
                pass

    def _broker_sequence(self) -> list[str]:
        if self.broker_mode == "emqx":
            return ["emqx"]
        if self.broker_mode == "hivemq":
            return ["hivemq"]
        return ["emqx", "hivemq"]

    def connect(self) -> str:
        """Connect to the selected TLS broker (with auto-failover). Returns broker label."""
        self.disconnect()
        self._stop_event.clear()

        last_err = "Could not connect to relay server."
        for broker_key in self._broker_sequence():
            host, port, label = BROKERS[broker_key]
            self._emit_status("connecting", f"Connecting to {label}...")
            if self._try_connect_broker(host, port, label):
                with self._lock:
                    self._active_broker_label = label
                self._emit_status("connected", label)
                self._start_ping_loop()
                self.send("hello", {})
                return label
            last_err = f"Timed out connecting to {label} ({host}:{port})."

        self._emit_status("disconnected", last_err)
        raise ConnectionError(last_err)

    def _try_connect_broker(self, host: str, port: int, label: str) -> bool:
        connected_evt = threading.Event()
        failed_evt = threading.Event()

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"duocine-{self.client_id[:12]}-{uuid.uuid4().hex[:4]}",
            clean_session=True,
        )
        client.tls_set(ca_certs=certifi.where(), cert_reqs=ssl.CERT_REQUIRED)

        def on_connect(_c: mqtt.Client, _ud: Any, _flags: Any, rc: Any, _props: Any) -> None:
            if getattr(rc, "is_failure", False) or rc != 0:
                failed_evt.set()
                return
            with self._lock:
                self._connected = True
            _c.subscribe(self.topic, qos=1)
            connected_evt.set()

        def on_disconnect(_c: mqtt.Client, _ud: Any, _flags: Any, _rc: Any, _props: Any) -> None:
            with self._lock:
                was_connected = self._connected
                self._connected = False
            if not self._stop_event.is_set() and was_connected:
                self._emit_status("reconnecting", f"Reconnecting to {label}...")

        def on_message(_c: mqtt.Client, _ud: Any, msg: mqtt.MQTTMessage) -> None:
            self._handle_raw_message(msg.payload)

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        client.reconnect_delay_set(min_delay=1, max_delay=10)

        try:
            client.connect_async(host, port, keepalive=30)
            client.loop_start()
        except Exception:
            try:
                client.loop_stop()
            except Exception:
                pass
            return False

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if connected_evt.is_set():
                with self._lock:
                    self._client = client
                return True
            if failed_evt.is_set() or self._stop_event.is_set():
                break
            time.sleep(0.05)

        try:
            client.disconnect()
        except Exception:
            pass
        try:
            client.loop_stop()
        except Exception:
            pass
        with self._lock:
            self._connected = False
        return False

    def _handle_raw_message(self, payload: bytes) -> None:
        data = decrypt_payload(self.enc_key, payload)
        if not data:
            return
        sender = data.get("sender")
        if not sender or sender == self.client_id:
            return

        etype = data.get("type")
        if etype == "ping":
            target = data.get("target")
            if not target or target == self.client_id:
                self.send(
                    "pong",
                    {
                        "target": sender,
                        "ping_id": data.get("ping_id", ""),
                        "t0": data.get("t0", 0.0),
                        "t_recv": time.time(),
                    },
                )
        elif etype == "pong" and data.get("target") == self.client_id:
            now = time.time()
            try:
                t0 = float(data.get("t0", 0.0))
                t_recv = float(data.get("t_recv", now))
            except (TypeError, ValueError):
                t0 = 0.0
                t_recv = now
            if t0 > 0.0 and now >= t0:
                rtt_sec = now - t0
                rtt_ms = rtt_sec * 1000.0
                offset = t_recv - (t0 + rtt_sec / 2.0)
                with self._lock:
                    self._rtt_samples.append(rtt_ms)
                    self._offset_samples.append(offset)
                    self._ping_ms = statistics.median(self._rtt_samples)
                    self._clock_offset_sec = statistics.median(self._offset_samples)

        if self.on_event is not None:
            try:
                self.on_event(data)
            except Exception:
                pass

    def _start_ping_loop(self) -> None:
        def _loop() -> None:
            while not self._stop_event.is_set():
                if self.connected:
                    self.send(
                        "ping",
                        {
                            "ping_id": uuid.uuid4().hex[:8],
                            "t0": time.time(),
                        },
                    )
                if self._stop_event.wait(5.0):
                    break

        t = threading.Thread(target=_loop, name="duocine-ping", daemon=True)
        self._ping_thread = t
        t.start()

    def send(self, event_type: str, payload: dict[str, Any] | None = None) -> bool:
        """Encrypt and publish a room event."""
        with self._lock:
            client = self._client
            is_conn = self._connected
        if client is None or not is_conn:
            return False

        envelope: dict[str, Any] = {
            "v": 1,
            "type": event_type,
            "sender": self.client_id,
            "name": self.display_name,
            "ts": time.time(),
        }
        if payload:
            envelope.update(payload)

        blob = encrypt_payload(self.enc_key, envelope)
        qos = 1 if event_type in _QOS1_EVENTS else 0
        try:
            info = client.publish(self.topic, blob, qos=qos)
            return info.rc == mqtt.MQTT_ERR_SUCCESS
        except Exception:
            return False

    def disconnect(self) -> None:
        """Gracefully notify partner and disconnect from the broker."""
        self._stop_event.set()
        if self.connected:
            self.send("bye", {})
            time.sleep(0.15)

        with self._lock:
            client = self._client
            self._client = None
            self._connected = False
            self._active_broker_label = ""
            self._rtt_samples.clear()
            self._offset_samples.clear()
            self._ping_ms = None
            self._clock_offset_sec = 0.0

        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass

        self._emit_status("disconnected", "")
