"""Automated unit, live MQTT TLS, and live VLC HTTP smoke tests for DuoCine."""

from __future__ import annotations

import os
import queue
import subprocess
import time
import unittest
import uuid

from duocine.crypto import decrypt_payload, derive_room_secrets, encrypt_payload
from duocine.sync_engine import SyncEngine
from duocine.transport import SyncTransport
from duocine.vlc_client import VlcClient, VlcStatus, find_vlc_executable, pick_free_port


class FakeVlc:
    """In-memory mock of VlcClient for deterministic SyncEngine tests."""

    def __init__(self, status: VlcStatus | None = None) -> None:
        self.status = status or VlcStatus(
            connected=True,
            state="paused",
            pos=100.0,
            length=3600,
            rate=1.0,
            filename="movie.mkv",
        )
        self.calls: list[tuple[str, object]] = []

    def get_status(self) -> VlcStatus:
        return VlcStatus(
            connected=self.status.connected,
            state=self.status.state,
            pos=self.status.pos,
            length=self.status.length,
            rate=self.status.rate,
            filename=self.status.filename,
        )

    def force_pause(self) -> bool:
        self.calls.append(("force_pause", None))
        self.status.state = "paused"
        return True

    def force_resume(self) -> bool:
        self.calls.append(("force_resume", None))
        self.status.state = "playing"
        return True

    def seek(self, seconds: float) -> bool:
        self.calls.append(("seek", seconds))
        self.status.pos = max(0.0, float(seconds))
        return True

    def set_rate(self, rate: float) -> bool:
        self.calls.append(("set_rate", rate))
        self.status.rate = float(rate)
        return True


class FakeTransport:
    """In-memory mock of SyncTransport for deterministic SyncEngine tests."""

    def __init__(self, client_id: str = "client-a", name: str = "Alice") -> None:
        self.client_id = client_id
        self.display_name = name
        self.connected = True
        self.ping_ms = 40.0
        self.clock_offset_sec = 0.0
        self.sent: list[tuple[str, dict]] = []

    def send(self, event_type: str, payload: dict | None = None) -> bool:
        self.sent.append((event_type, dict(payload or {})))
        return True


class TestCrypto(unittest.TestCase):
    def test_round_trip_and_normalization(self) -> None:
        topic_a, key_a = derive_room_secrets("  Moon-Cinema-42  ")
        topic_b, key_b = derive_room_secrets("moon-cinema-42")
        self.assertEqual(topic_a, topic_b)
        self.assertEqual(key_a, key_b)
        self.assertEqual(len(topic_a), 32)
        self.assertEqual(len(key_a), 32)

        payload = {"type": "play", "pos": 123.45, "name": "Test"}
        blob = encrypt_payload(key_a, payload)
        self.assertEqual(decrypt_payload(key_b, blob), payload)

    def test_wrong_room_and_tampered_ciphertext_fail(self) -> None:
        _, key_a = derive_room_secrets("room-alpha")
        _, key_wrong = derive_room_secrets("room-beta")
        blob = encrypt_payload(key_a, {"type": "chat", "text": "hi"})

        self.assertIsNone(decrypt_payload(key_wrong, blob))
        tampered = blob[:-4] + b"AAAA"
        self.assertIsNone(decrypt_payload(key_a, tampered))
        self.assertIsNone(decrypt_payload(key_a, b"not-valid-base64!!!"))


class TestSyncEngine(unittest.TestCase):
    def test_local_play_pause_seek_emits_events(self) -> None:
        vlc = FakeVlc()
        tr = FakeTransport(client_id="aaa", name="Alice")
        engine = SyncEngine(vlc, tr)

        # Initial poll establishes baseline and sends initial heartbeat
        engine.poll_once(now_mono=10.0, now_wall=1000.0)
        self.assertEqual(tr.sent[-1][0], "heartbeat")
        tr.sent.clear()

        # Local play
        vlc.status.state = "playing"
        engine.poll_once(now_mono=10.25, now_wall=1000.25)
        self.assertEqual([e[0] for e in tr.sent], ["play"])
        tr.sent.clear()

        # Normal playback advance does NOT emit seek
        vlc.status.pos += 0.25
        engine.poll_once(now_mono=10.50, now_wall=1000.50)
        self.assertEqual(tr.sent, [])

        # Big jump emits seek
        vlc.status.pos = 500.0
        engine.poll_once(now_mono=10.75, now_wall=1000.75)
        self.assertEqual([e[0] for e in tr.sent], ["seek"])
        tr.sent.clear()

        # Local pause
        vlc.status.state = "paused"
        engine.poll_once(now_mono=11.0, now_wall=1001.0)
        self.assertEqual([e[0] for e in tr.sent], ["pause"])

    def test_remote_action_applies_and_suppresses_echo(self) -> None:
        vlc = FakeVlc(VlcStatus(connected=True, state="paused", pos=10.0, length=3600, rate=1.0))
        tr = FakeTransport(client_id="client-a", name="Alice")
        engine = SyncEngine(vlc, tr)
        engine.poll_once(now_mono=10.0, now_wall=1000.0)
        tr.sent.clear()

        # Partner plays at pos=120.0
        engine.handle_remote_event(
            {
                "type": "play",
                "sender": "client-b",
                "name": "Bob",
                "pos": 120.0,
                "state": "playing",
                "rate": 1.0,
                "sent_at": 1000.2,
            },
            now_mono=10.2,
            now_wall=1000.2,
        )
        self.assertEqual(vlc.status.state, "playing")
        self.assertAlmostEqual(vlc.status.pos, 120.0, places=1)

        # Next poll within suppression window must NOT echo a play/seek back
        engine.poll_once(now_mono=10.5, now_wall=1000.5)
        self.assertEqual(tr.sent, [])

    def test_follower_drift_correction_and_movie_offset(self) -> None:
        vlc = FakeVlc(VlcStatus(connected=True, state="playing", pos=200.0, length=3600, rate=1.0))
        tr = FakeTransport(client_id="zzz-follower", name="Bob")
        engine = SyncEngine(vlc, tr)
        engine.adjust_movie_offset(2.0)  # +2.0s offset
        engine.poll_once(now_mono=10.0, now_wall=1000.0)

        def send_hb(partner_pos: float, now_mono: float, now_wall: float) -> None:
            engine.handle_remote_event(
                {
                    "type": "heartbeat",
                    "sender": "aaa-leader",
                    "name": "Alice",
                    "pos": partner_pos,
                    "state": "playing",
                    "rate": 1.0,
                    "sent_at": now_wall,
                },
                now_mono=now_mono,
                now_wall=now_wall,
            )

        # With +2.0s offset, partner_pos=198.2 -> target=200.2 -> drift=+0.2s (within 0.35s -> rate 1.0)
        vlc.calls.clear()
        send_hb(198.2, now_mono=11.0, now_wall=1001.0)
        self.assertEqual(vlc.status.rate, 1.0)

        # partner_pos=198.8 -> target=200.8 -> drift=+0.8s -> smooth catch-up 1.04
        send_hb(198.8, now_mono=12.0, now_wall=1002.0)
        self.assertAlmostEqual(vlc.status.rate, 1.04)

        # partner_pos=197.2 -> target=199.2 -> drift=-0.8s -> smooth slow-down 0.96
        send_hb(197.2, now_mono=13.0, now_wall=1003.0)
        self.assertAlmostEqual(vlc.status.rate, 0.96)

        # partner_pos=201.0 -> target=203.0 -> drift=+3.0s -> hard seek + reset rate 1.0
        send_hb(201.0, now_mono=14.0, now_wall=1004.0)
        self.assertAlmostEqual(vlc.status.pos, 203.0, places=1)
        self.assertEqual(vlc.status.rate, 1.0)


class TestLiveMqttIntegration(unittest.TestCase):
    def test_two_clients_tls_encrypted_exchange(self) -> None:
        room_code = f"duocine-test-{uuid.uuid4().hex}"
        events_b: queue.Queue[dict] = queue.Queue()

        client_a = SyncTransport(
            room_code=room_code,
            display_name="TestA",
            client_id="test-a-" + uuid.uuid4().hex[:6],
            broker_mode="emqx",
        )
        client_b = SyncTransport(
            room_code=room_code,
            display_name="TestB",
            client_id="test-b-" + uuid.uuid4().hex[:6],
            broker_mode="emqx",
            on_event=events_b.put,
        )

        try:
            label_a = client_a.connect()
            label_b = client_b.connect()
            self.assertEqual(label_a, "EMQX")
            self.assertEqual(label_b, "EMQX")

            # Wait briefly for subscription + initial ping/pong exchange
            client_a.send("ping", {"ping_id": "p1", "t0": time.time()})
            client_a.send("play", {"pos": 42.0, "state": "playing", "rate": 1.0, "sent_at": time.time()})
            client_a.send("seek", {"pos": 180.0, "state": "playing", "rate": 1.0, "sent_at": time.time()})
            client_a.send("chat", {"text": "hello movie night"})

            seen_types: set[str] = set()
            seen_chat = ""
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not {"play", "seek", "chat"}.issubset(seen_types):
                try:
                    evt = events_b.get(timeout=0.5)
                    etype = evt.get("type", "")
                    seen_types.add(etype)
                    if etype == "chat":
                        seen_chat = evt.get("text", "")
                except queue.Empty:
                    continue

            self.assertTrue({"play", "seek", "chat"}.issubset(seen_types), f"Got only: {seen_types}")
            self.assertEqual(seen_chat, "hello movie night")

            # Verify client_a got a valid pong & ping_ms > 0
            ping_deadline = time.monotonic() + 5.0
            while time.monotonic() < ping_deadline and client_a.ping_ms is None:
                time.sleep(0.1)
            self.assertIsNotNone(client_a.ping_ms)
            self.assertGreater(client_a.ping_ms, 0.0)
        finally:
            client_a.disconnect()
            client_b.disconnect()


class TestLiveVlcSmoke(unittest.TestCase):
    def test_vlc_http_interface_responds(self) -> None:
        vlc_exe = find_vlc_executable()
        self.assertIsNotNone(vlc_exe, "VLC executable must be installed for live VLC smoke test.")
        assert vlc_exe is not None

        port = pick_free_port()
        pw = "smoke_test_pw_123"
        proc = subprocess.Popen(
            [
                vlc_exe,
                "--intf",
                "dummy",
                "--vout",
                "dummy",
                "--aout",
                "dummy",
                "--extraintf",
                "http",
                "--http-host",
                "127.0.0.1",
                "--http-port",
                str(port),
                "--http-password",
                pw,
                "--no-qt-privacy-ask",
                "--no-qt-error-dialogs",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        client = VlcClient()
        client.attach(port, pw, process=proc)
        try:
            deadline = time.monotonic() + 10.0
            status = VlcStatus()
            while time.monotonic() < deadline:
                status = client.get_status()
                if status.connected:
                    break
                time.sleep(0.25)

            self.assertTrue(status.connected, "VLC HTTP interface did not respond in time.")
            self.assertIn(status.state, {"playing", "paused", "stopped"})
        finally:
            client.terminate()


if __name__ == "__main__":
    unittest.main()
