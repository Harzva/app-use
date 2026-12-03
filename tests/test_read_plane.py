"""Step 3 read-plane unit tests: WAL watcher, SQLite mirror, daemon client, router."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.engine import WritePlaneFusedError, WritePlaneLease  # noqa: E402
from wechat_control.read_plane import (  # noqa: E402
    LocalSQLiteReadBackend,
    NativeDaemonClient,
    ReadBackend,
    ReadEvent,
    ReadPlaneRouter,
    VisionDaemonReadBackend,
    WeChatWalWatcher,
)


class FakeDaemon:
    def __init__(self, dhash: str = "h1", error_code: str = "") -> None:
        self.dhash = dhash
        self.error_code = error_code
        self.calls = []

    def request(self, command, options=None, flags=None):
        self.calls.append((command, dict(options or {})))
        if self.error_code:
            return {"ok": False, "error_code": self.error_code}
        return {"ok": True, "dhash": self.dhash, "windows": []}


class FakeLease:
    def __init__(self, active: bool = False) -> None:
        self.active = active


class DummyBackend:
    def __init__(self, events=None, available=True) -> None:
        self.events = list(events or [])
        self.available = available
        self.polls = 0

    def poll_events(self, since_cursor=None):
        self.polls += 1
        return list(self.events)

    def health(self):
        return {"available": self.available}


class ProtocolTest(unittest.TestCase):
    def test_minimal_read_backend_protocol(self):
        self.assertIsInstance(DummyBackend(), ReadBackend)
        event = ReadEvent(source="unit", cursor="u:1", payload={"a": 1})
        self.assertEqual(event.to_dict()["payload"], {"a": 1})


class WalWatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for wxid in ("wxid_a", "wxid_b", "all_users", "WMPF"):
            base = self.root / wxid / "db_storage"
            (base / "session").mkdir(parents=True)
            (base / "message").mkdir(parents=True)
        self.session_wal = (self.root / "wxid_a" / "db_storage" / "session" / "session.db-wal")
        self.session_wal.write_bytes(b"initial")
        (self.root / "wxid_a" / "db_storage" / "session" / "session.db").write_bytes(b"db")
        (self.root / "wxid_a" / "db_storage" / "message" / "message_0.db").write_bytes(b"m0")
        (self.root / "wxid_a" / "db_storage" / "message" / "message_fts.db").write_bytes(b"fts")
        self.clock = {"now": 1000.0}
        self.daemon = FakeDaemon()

    def tearDown(self):
        self.tmp.cleanup()

    def _watcher(self, *, lease=None, guard=None, daemon=None, heartbeat=1000.0):
        return WeChatWalWatcher(
            self.root, client=daemon or self.daemon, lease=lease,
            account_guard=guard, heartbeat_interval=heartbeat,
            now_fn=lambda: self.clock["now"],
        )

    def _touch_wal(self):
        self.session_wal.write_bytes(b"more bytes " + str(time.time_ns()).encode())

    def test_excluded_accounts_and_spec_limit(self):
        watcher = self._watcher()
        self.assertEqual(watcher._discover()[0].name, "wxid_a")
        names = [p.name for p in watcher._discover()]
        self.assertNotIn("all_users", names)
        self.assertNotIn("WMPF", names)
        message_dir = self.root / "wxid_a" / "db_storage" / "message"
        for i in range(1, 16):
            (message_dir / f"message_{i}.db").write_bytes(f"m{i}".encode())
            (message_dir / f"message_{i}.db-wal").write_bytes(b"w")
        specs = watcher._file_specs(self.root / "wxid_a")
        shards = [p for p in specs if p.name.startswith("message_")
                  and p.name.endswith(".db") and not p.name.startswith("message_fts")]
        self.assertEqual(len(shards), 10)
        self.assertTrue(any(p.name == "message_fts.db" for p in specs))

    def test_tail_edge_confirmation_emits_wal_trigger(self):
        watcher = self._watcher()
        watcher.poll_events()  # baseline (initial dhash sample)
        baseline_calls = len(self.daemon.calls)
        self._touch_wal()
        self.clock["now"] += 0.01
        watcher.poll_events()  # arms t+80ms
        self.assertEqual(len(self.daemon.calls), baseline_calls)
        self.clock["now"] += 0.09
        watcher.poll_events()  # first probe: dhash still old
        self.assertEqual(len(self.daemon.calls), baseline_calls + 1)
        self.daemon.dhash = "h2"
        self.clock["now"] += 0.31  # tail-edge window (250-350ms)
        events = [e for e in watcher.poll_events() if not e.control]
        self.assertTrue(any(e.kind == "wal_trigger" and e.payload["phase"] == "tail_edge"
                            for e in events))
        health = watcher.health()
        self.assertTrue(health["available"])
        self.assertLess(health["lastScanCostMs"], 100.0)

    def test_write_lease_suppresses_dhash_and_capture(self):
        lease = FakeLease(active=True)
        watcher = self._watcher(lease=lease)
        watcher.poll_events()
        self._touch_wal()
        for delta in (0.01, 0.09, 0.5, 1.0):
            self.clock["now"] += delta
            watcher.poll_events()
        self.assertEqual(self.daemon.calls, [])

    def test_frozen_dhash_raises_window_occluded(self):
        watcher = self._watcher()
        watcher.poll_events()
        frozen = []
        for _ in range(2):
            self._touch_wal()
            self.clock["now"] += 0.09
            watcher.poll_events()       # arm t+80ms
            self.clock["now"] += 0.31
            watcher.poll_events()       # first probe (unchanged)
            self.clock["now"] += 0.31
            frozen.extend(e for e in watcher.poll_events() if e.kind == "window_frozen")
        self.assertTrue(frozen)
        self.assertEqual(frozen[-1].payload["errorCode"], "WINDOW_OCCLUDED_OR_FROZEN")
        self.assertEqual(frozen[-1].payload["frozenChecks"], 2)

    def test_window_not_renderable_propagates(self):
        self.daemon.error_code = "window_not_renderable"
        watcher = self._watcher()
        watcher.poll_events()  # baseline dhash = err marker
        events = []
        self._touch_wal()
        self.clock["now"] += 0.09
        watcher.poll_events()
        self.clock["now"] += 0.31
        watcher.poll_events()
        self.clock["now"] += 0.31
        events = watcher.poll_events()
        self.assertTrue(any(e.payload.get("errorCode") == "window_not_renderable"
                            for e in events if e.kind == "window_frozen"))

    def test_account_switch_fuses_writes(self):
        guard = Mock()
        watcher = self._watcher(guard=guard)
        watcher.poll_events()
        self.clock["now"] += 11.0  # account refresh interval
        new_dir = self.root / "wxid_c" / "db_storage"
        (new_dir / "session").mkdir(parents=True)
        (new_dir / "session" / "session.db").write_bytes(b"new")
        events = watcher.poll_events()
        self.assertTrue(any(e.kind == "account_guard" for e in events))
        guard.assert_called_once()
        self.assertIn("wxid_c", watcher.health()["activeAccounts"])

    def test_file_specs_retries_interrupted_glob_and_survives_oserror(self):
        account_dir = self.root / "wxid_a"
        original_glob = Path.glob
        calls = {"n": 0}

        def flaky_glob(self_path, pattern):
            if pattern == "*.material":
                calls["n"] += 1
                if calls["n"] < 3:
                    raise InterruptedError(4, "Interrupted system call")
            return original_glob(self_path, pattern)

        with patch.object(Path, "glob", flaky_glob):
            specs = WeChatWalWatcher._file_specs(account_dir)
        self.assertEqual(calls["n"], 3)
        self.assertTrue(any(p.name == "session.db" for p in specs))

        def always_interrupted(self_path, pattern):
            if pattern == "*.material":
                raise InterruptedError(4, "Interrupted system call")
            return original_glob(self_path, pattern)

        with patch.object(Path, "glob", always_interrupted):
            specs_after_exhaustion = WeChatWalWatcher._file_specs(account_dir)
        self.assertTrue(any(p.name == "session.db" for p in specs_after_exhaustion))


class LocalSQLiteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_db(self, path: Path):
        conn = sqlite3.connect(str(path))
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, account TEXT, msg_id TEXT, text TEXT)")
        conn.executemany(
            "INSERT INTO messages(account, msg_id, text) VALUES (?,?,?)",
            [("a", "m1", "你好"), ("a", "m2", "world")],
        )
        conn.commit()
        conn.close()

    def test_readonly_uri_and_cursor_watermark(self):
        path = self.dir / "mirror.db"
        self._make_db(path)
        backend = LocalSQLiteReadBackend(self.dir, table="messages")
        uri = backend.ro_uri(path)
        self.assertTrue(uri.startswith("file:"))
        self.assertTrue(uri.endswith("?mode=ro"))
        self.assertNotIn("immutable=", uri)
        health = backend.health()
        self.assertTrue(health["available"])
        self.assertEqual(health["busyTimeoutMs"], 500)
        self.assertFalse(health["immutable"])
        self.assertFalse(health["pysqlcipher3"])
        self.assertEqual(len(backend.poll_events(None)), 2)
        self.assertEqual(len(backend.poll_events("1")), 1)

    def test_optional_external_sqlcipher_cli(self):
        bad_db = self.dir / "encrypted.db"
        bad_db.write_text("not a sqlite database")
        fake_cli = self.dir / "sqlcipher-fake"
        fake_cli.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' '[{\"rowid\":7,\"account\":\"a\",\"msg_id\":\"m7\"}]'\n"
        )
        fake_cli.chmod(0o755)
        backend = LocalSQLiteReadBackend(
            self.dir, table="messages", db_key="unit-key", sqlcipher=str(fake_cli))
        events = backend.poll_events(None)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].msg_id, "m7")
        self.assertEqual(events[0].payload["via"], "sqlcipher_cli")

    def test_multishard_msg_table_autodiscovery_reconfigure_and_unconfigured_health(self):
        unconfigured = LocalSQLiteReadBackend(None)
        uh = unconfigured.health()
        self.assertFalse(uh["available"])
        self.assertFalse(uh["configured"])
        self.assertEqual(uh["status"], "unconfigured")
        self.assertEqual(uh["dbDir"], "")

        # Multi-shard DBs with WeChat-style MSG table & per-DB independent rowid cursors
        for idx, (dbname, text_val) in enumerate((("msg_0.db", "第一条"), ("msg_1.db", "第二条")), start=1):
            db_path = self.dir / dbname
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE MSG (MsgSvrID TEXT, StrTalker TEXT, StrContent TEXT, CreateTime INTEGER)")
            conn.execute(
                "INSERT INTO MSG(MsgSvrID, StrTalker, StrContent, CreateTime) VALUES (?,?,?,?)",
                (f"svr_{idx}", f"user_{idx}", text_val, 1733200000 + idx),
            )
            conn.commit()
            conn.close()

        reconf_health = unconfigured.reconfigure(self.dir, table="custom_missing")
        self.assertTrue(reconf_health["available"])
        self.assertTrue(reconf_health["configured"])
        self.assertEqual(reconf_health["status"], "ok")

        first_batch = unconfigured.poll_events(None)
        self.assertEqual(len(first_batch), 2)
        self.assertEqual([e.payload["text"] for e in first_batch], ["第一条", "第二条"])
        # Second poll with no new rows returns empty (per-DB cursors advanced)
        self.assertEqual(unconfigured.poll_events(None), [])

        # Append a new row to msg_1.db -> only the new row is returned
        conn2 = sqlite3.connect(str(self.dir / "msg_1.db"))
        conn2.execute(
            "INSERT INTO MSG(MsgSvrID, StrTalker, StrContent, CreateTime) VALUES (?,?,?,?)",
            ("svr_3", "user_2", "第三条", 1733200009),
        )
        conn2.commit()
        conn2.close()
        second_batch = unconfigured.poll_events(None)
        self.assertEqual(len(second_batch), 1)
        self.assertEqual(second_batch[0].payload["text"], "第三条")
        recent = unconfigured.recent_messages(limit=5)
        self.assertEqual(recent[0]["text"], "第三条")
        self.assertEqual(recent[0]["source"], "local_sqlite")


class DaemonClientTest(unittest.TestCase):
    def test_cli_args_include_inline_color_and_region(self):
        args = NativeDaemonClient._cli_args(
            "capture-ocr",
            {"window-title": "微信", "region": "chat_pane", "no-activate": "1", "inline-colors": "1"},
            ["no-activate", "inline-colors"],
        )
        self.assertIn("--region", args)
        self.assertIn("chat_pane", args)
        self.assertEqual(args.count("--no-activate"), 1)
        self.assertEqual(args.count("--inline-colors"), 1)

    def test_timeout_restarts_and_falls_back_to_cli(self):
        class FakeProc:
            pid = 12345
            stdin = io.StringIO()
            stdout = io.StringIO()

            def poll(self):
                return None

        client = NativeDaemonClient(binary_path=Path("/nonexistent/wechat-vision-ax"), timeout=0.01)
        client._proc = FakeProc()
        restarts = []
        client._start = lambda: True  # type: ignore[assignment]
        client._stop = lambda: None  # type: ignore[assignment]
        original_restart = client._restart

        def counted_restart():
            restarts.append(1)
            client._proc = FakeProc()
            return True

        client._restart = counted_restart  # type: ignore[assignment]
        with patch("wechat_control.read_plane.select.select", return_value=([], [], [])):
            with patch.object(client, "_cli", return_value={
                "ok": True, "daemonFallback": True, "elements": [],
            }):
                result = client.request("status")
        self.assertTrue(result["daemonFallback"])
        self.assertEqual(client._last_error, "daemon_timeout")
        self.assertEqual(len(restarts), 1)
        self.assertEqual(client.stats()["cliFallbacks"], 1)

    def test_rss_rotation_defaults_and_threshold(self):
        default_client = NativeDaemonClient(binary_path=Path("/nonexistent"))
        self.assertEqual(default_client.rss_delta_restart_mb, 128.0)
        self.assertEqual(default_client.rss_high_water_mb, 420.0)

        client = NativeDaemonClient(binary_path=Path("/nonexistent"), rss_delta_restart_mb=30.0)
        self.assertEqual(client.rss_delta_restart_mb, 30.0)
        self.assertEqual(client.rss_high_water_mb, 420.0)
        self.assertEqual(client.max_requests_before_restart, 200)
        client._baseline_rss_kb = 100000
        client._requests = 5
        client._rss_kb = lambda: 100000 + 40 * 1024  # type: ignore[assignment]
        restarts = []
        client._restart = lambda: restarts.append(1)  # type: ignore[assignment]
        client._maybe_rotate()
        self.assertEqual(len(restarts), 1)

    def test_cli_parses_multiline_pretty_json_and_errors(self):
        client = NativeDaemonClient(binary_path=Path("/nonexistent/wechat-vision-ax"))
        pretty_stdout = json.dumps(
            {"ok": True, "elements": [{"text": "你好", "center": {"x": 10, "y": 20}}]},
            ensure_ascii=False,
            indent=2,
        )
        completed = Mock(stdout=f"debug prefix\n{pretty_stdout}\ntrailing log\n")
        with patch("wechat_control.read_plane.subprocess.run", return_value=completed):
            res = client._cli("capture-ocr", {"window-title": "微信"}, ["no-activate"])
        self.assertTrue(res["ok"])
        self.assertTrue(res["daemonFallback"])
        self.assertEqual(res["elements"][0]["text"], "你好")

        ndjson = Mock(stdout='{"ok": false, "step": 1}\n{"ok": true, "step": 2}\n')
        with patch("wechat_control.read_plane.subprocess.run", return_value=ndjson):
            res_ndjson = client._cli("status", {}, [])
        self.assertTrue(res_ndjson["ok"])
        self.assertEqual(res_ndjson["step"], 2)

        with patch("wechat_control.read_plane.subprocess.run", return_value=Mock(stdout="{\nbad json\n")):
            bad = client._cli("status", {}, [])
        self.assertEqual(bad["error_code"], "cli_bad_json")

        with patch("wechat_control.read_plane.subprocess.run", return_value=Mock(stdout="no braces here")):
            empty = client._cli("status", {}, [])
        self.assertEqual(empty["error_code"], "cli_no_output")


class VisionBackendTest(unittest.TestCase):
    def _client(self, elements=None, status=None):
        client = Mock()
        client.request.side_effect = lambda command, *a, **kw: (
            {"ok": True, "screen_capture_ok": True, "ax_ok": True} if command == "status"
            else {"ok": True, "elements": elements or []}
        )
        client.stats.return_value = {"running": True}
        return client

    def test_inline_capture_and_signature_dedup(self):
        elements = [{"text": "你好", "bubbleGreen": True}]
        backend = VisionDaemonReadBackend(client=self._client(elements), lease=FakeLease(False))
        first = backend.poll_events(None)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].payload["text"], "你好")
        self.assertEqual(backend.poll_events("1"), [])
        health = backend.health()
        self.assertTrue(health["available"])
        self.assertFalse(health["fastOcr"])
        self.assertIn("vision.accurate", health["nativeOcr"])

    def test_write_lease_skips_capture(self):
        backend = VisionDaemonReadBackend(client=self._client(), lease=FakeLease(True))
        self.assertEqual(backend.poll_events(None), [])
        self.assertEqual(backend.capture_ocr()["error_code"], "write_lease_active")

    def test_standalone_backend_without_inspector_uses_daemon_client(self):
        client = self._client([{"text": "daemon"}])
        backend = VisionDaemonReadBackend(client=client, inspector=None, lease=FakeLease(False))
        res = backend.capture_ocr()
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("daemonCapture"))
        self.assertEqual(res["elements"], [{"text": "daemon"}])
        client.request.assert_called_once_with(
            "capture-ocr",
            {
                "window-title": "微信",
                "region": "chat_pane",
                "no-activate": "1",
                "inline-colors": "1",
            },
            ["no-activate", "inline-colors"],
        )

    def test_vision_backend_uses_inspector_inline_ocr_and_falls_back_to_daemon(self):
        inspector = Mock()
        inspector.capture_inline_ocr.return_value = {"ok": True, "elements": [{"text": "cli"}]}
        client = self._client([{"text": "daemon"}])
        backend = VisionDaemonReadBackend(client=client, inspector=inspector, lease=FakeLease(False))
        res = backend.capture_ocr(region="full")
        self.assertTrue(res["ok"])
        self.assertEqual(res["elements"], [{"text": "cli"}])
        self.assertFalse(res.get("daemonCapture", False))
        inspector.capture_inline_ocr.assert_called_once_with(
            window_title="微信", region="full", timeout=30.0
        )
        client.request.assert_not_called()

        failing_inspector = Mock()
        failing_inspector.capture_inline_ocr.return_value = {"ok": False, "error_code": "inline_failed"}
        client2 = self._client([{"text": "daemon_fallback"}])
        backend2 = VisionDaemonReadBackend(client=client2, inspector=failing_inspector, lease=FakeLease(False))
        res2 = backend2.capture_ocr()
        self.assertTrue(res2["ok"])
        self.assertTrue(res2.get("daemonCapture"))
        self.assertEqual(res2["elements"], [{"text": "daemon_fallback"}])
        failing_inspector.capture_inline_ocr.assert_called_once_with(
            window_title="微信", region="chat_pane", timeout=30.0
        )
        client2.request.assert_called_once_with(
            "capture-ocr",
            {
                "window-title": "微信",
                "region": "chat_pane",
                "no-activate": "1",
                "inline-colors": "1",
            },
            ["no-activate", "inline-colors"],
        )


class RouterTest(unittest.TestCase):
    def test_priority_messages_and_control_events(self):
        control = ReadEvent(source="wal_watcher", cursor="wal:1", kind="wal_trigger", control=True)
        high = ReadEvent(source="webhook", cursor="1", kind="message")
        low = ReadEvent(source="vision", cursor="2", kind="ocr_line")
        watcher = DummyBackend([control])
        router = ReadPlaneRouter(account_guard=Mock())
        router.register(0, watcher, name="wal")
        router.register(1, DummyBackend([high]), name="webhook")
        router.register(2, DummyBackend([low]), name="vision")
        events = router.poll_events(None)
        self.assertEqual([e.source for e in events if not e.control], ["webhook"])
        self.assertTrue(any(e.control for e in events))

    def test_layer2_gated_without_wal_trigger(self):
        watcher = DummyBackend([])
        vision = DummyBackend([ReadEvent(source="vision", cursor="9", kind="ocr_line")])
        router = ReadPlaneRouter()
        router.register(0, watcher, name="wal")
        router.register(2, vision, name="vision")
        router.poll_events(None)  # first poll allowed
        self.assertEqual(vision.polls, 1)
        router.poll_events("wal:0")  # no trigger -> skipped
        self.assertEqual(vision.polls, 1)

    def test_degraded_backend_surfaces_control_event(self):
        router = ReadPlaneRouter()
        router.register(1, DummyBackend([], available=False), name="down")
        events = router.poll_events(None)
        self.assertTrue(any(e.kind == "backend_degraded" for e in events))

    def test_multi_message_layer1_batch_and_unconfigured_skip(self):
        l1_events = [
            ReadEvent(source="whale_webhook", cursor="1", kind="message", payload={"text": "a"}),
            ReadEvent(source="whale_webhook", cursor="2", kind="message", payload={"text": "b"}),
            ReadEvent(source="whale_webhook", cursor="3", kind="message", payload={"text": "c"}),
        ]
        router = ReadPlaneRouter()
        router.register(0, DummyBackend([]), name="wal")
        router.register(1, DummyBackend(l1_events), name="whale_webhook")
        router.register(1, LocalSQLiteReadBackend(None), name="local_sqlite")
        router.register(2, DummyBackend([ReadEvent(source="vision", cursor="4", kind="ocr_line")]), name="vision")

        events = router.poll_events(None)
        msgs = [e for e in events if not e.control]
        self.assertEqual([e.cursor for e in msgs], ["1", "2", "3"])
        self.assertFalse(any(e.kind == "backend_degraded" for e in events))

    def test_poll_control_events_never_drains_layer1_and_per_backend_cursors(self):
        from wechat_control.read_plane import WhaleWebhookReadBackend

        watcher = DummyBackend([ReadEvent(source="wal_watcher", cursor="wal:1", kind="wal_trigger", control=True)])
        webhook = WhaleWebhookReadBackend()
        webhook.enqueue({"account": "user_1", "msg_id": "m1", "text": "第一句"})
        webhook.enqueue({"account": "user_1", "msg_id": "m2", "text": "第二句"})
        webhook.enqueue({"account": "user_1", "msg_id": "m3", "text": "第三句"})

        router = ReadPlaneRouter()
        router.register(0, watcher, name="wal_watcher")
        router.register(1, webhook, name="whale_webhook")

        # poll_control_events only polls Layer 0 -> must NOT drain Layer 1 queue
        ctrls = router.poll_control_events(None)
        self.assertEqual([e.kind for e in ctrls], ["wal_trigger"])
        self.assertEqual(webhook.health()["pending"], 3)

        # poll_layer1_messages reads all 3 and isolates Layer 1 cursor from Layer 0 wal:1
        l1_msgs = router.poll_layer1_messages()
        self.assertEqual([e.msg_id for e in l1_msgs], ["m1", "m2", "m3"])
        self.assertEqual(router._backend_cursors["wal_watcher"], "wal:1")
        self.assertEqual(router._backend_cursors["whale_webhook"], "3")
        self.assertEqual(router.poll_layer1_messages(), [])

        # New message after cursor "3" arrives cleanly
        webhook.enqueue({"account": "user_1", "msg_id": "m4", "text": "第四句"})
        next_msgs = router.poll_layer1_messages()
        self.assertEqual([e.msg_id for e in next_msgs], ["m4"])


class WriteFuseTest(unittest.TestCase):
    def test_account_guard_fuse_blocks_then_expires(self):
        clock = {"now": 100.0}
        lease = WritePlaneLease(cooldown_seconds=0.0, now_fn=lambda: clock["now"])
        lease.fuse(seconds=5.0, account="wxid_new")
        self.assertTrue(lease.is_fused)
        with self.assertRaises(WritePlaneFusedError):
            lease.acquire()
        clock["now"] += 5.1
        self.assertFalse(lease.is_fused)
        token = lease.acquire()
        self.assertTrue(lease.release(token))

    def test_build_default_router_picks_up_engine_binary_path(self):
        from wechat_control.read_plane import build_default_router, close_shared_daemon_clients

        with tempfile.TemporaryDirectory() as tmp:
            custom_bin = Path(tmp) / "Contents" / "MacOS" / "wechat-vision-ax"
            custom_bin.parent.mkdir(parents=True)
            custom_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_engine = Mock()
            fake_engine.binary_path = custom_bin
            fake_engine.write_lease = None
            fake_engine.inspector = None
            try:
                router = build_default_router(engine=fake_engine, wal_root=Path(tmp))
                vision_backend = next(b for layer, _, b in router.backends if layer == 2)
                wal_backend = next(b for layer, _, b in router.backends if layer == 0)
                self.assertEqual(vision_backend.client.binary_path.resolve(), custom_bin.resolve())
                self.assertEqual(wal_backend.client.binary_path.resolve(), custom_bin.resolve())
            finally:
                close_shared_daemon_clients()


if __name__ == "__main__":
    unittest.main()
