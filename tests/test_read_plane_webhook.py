"""Step 3 webhook receiver: HTTP enqueue, token gate preservation, idempotent watermark."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.auth_gate import ALL_CAPABILITIES  # noqa: E402
from wechat_control.engine import WeChatControlEngine  # noqa: E402
from wechat_control.mcp_server import create_http_server  # noqa: E402
from wechat_control.read_plane import (  # noqa: E402
    ReadPlaneRouter,
    WhaleWebhookReadBackend,
    get_webhook_backend,
    set_webhook_backend,
)


def _offline_model_requester(method, url, **kwargs):
    raise ConnectionRefusedError("offline in unit tests")


class WebhookBackendTest(unittest.TestCase):
    def setUp(self):
        self.backend = WhaleWebhookReadBackend(dedup_ttl_seconds=60.0)
        set_webhook_backend(self.backend)

    def tearDown(self):
        set_webhook_backend(None)

    def test_singleton_and_idempotent_watermark(self):
        self.assertIs(get_webhook_backend(), self.backend)
        payload = {"account": "wxid_abc", "msg_id": "m-100", "text": "你好，鲸鲸"}
        first = self.backend.enqueue(payload)
        self.assertEqual(first["status"], "accepted")
        second = self.backend.enqueue(payload)
        self.assertEqual(second["status"], "duplicate")
        self.assertTrue(second["duplicate"])
        third = self.backend.enqueue({"account": "wxid_abc", "msg_id": "m-101", "text": "next"})
        self.assertEqual(third["status"], "accepted")
        events = self.backend.poll_events(None)
        self.assertEqual(len(events), 2)
        self.assertEqual([e.msg_id for e in events], ["m-100", "m-101"])
        self.assertEqual(self.backend.poll_events("1"), [events[1]])
        health = self.backend.health()
        self.assertEqual(health["counters"]["duplicate"], 1)
        self.assertEqual(health["watermarks"]["wxid_abc"], "2")

    def test_invalid_and_empty_payloads(self):
        self.assertEqual(self.backend.enqueue({})["error_code"], "account_and_msg_id_required")
        self.assertEqual(self.backend.enqueue({"account": "a", "msg_id": "m"})["status"],
                         "ignored_empty")
        self.assertEqual(self.backend.poll_events(None), [])

    def test_thread_safe_concurrent_duplicates(self):
        payload = {"account": "wxid_concurrent", "msg_id": "same-id", "text": "thread safe"}
        results = []
        barrier = threading.Barrier(16)

        def worker():
            barrier.wait()
            results.append(self.backend.enqueue(dict(payload)))

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        accepted = [r for r in results if r["status"] == "accepted"]
        duplicates = [r for r in results if r["status"] == "duplicate"]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(duplicates), 15)
        self.assertEqual(len(self.backend.poll_events(None)), 1)


class WebhookHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engine = WeChatControlEngine(
            audit_log_path=self.root / "audit.jsonl",
            auth_file_path=self.root / "auth.json",
            bindings_file_path=self.root / "bindings.json",
            models_config_path=self.root / "models.json",
            model_http_requester=_offline_model_requester,
            knowledge_db_path=self.root / "kb.sqlite",
            personas_file_path=self.root / "personas.json",
            snapshots_dir=self.root / "snapshots",
            reports_dir=self.root / "reports",
            allowed_groups=["测试群"],
        )
        self.engine.auth_grant(ALL_CAPABILITIES, authorized_by="step3-test")
        self.backend = WhaleWebhookReadBackend()
        set_webhook_backend(self.backend)

    def tearDown(self):
        set_webhook_backend(None)
        self.tmp.cleanup()

    def _start(self, token="unit-secret"):
        server = create_http_server(self.engine, "127.0.0.1", 0, bot_token=token)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server

    @staticmethod
    def _request(port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_enqueue_and_duplicate_over_http_keep_security_gate(self):
        server = self._start()
        port = server.server_port
        headers = {"Content-Type": "application/json", "X-Bot-Token": "unit-secret"}
        body = json.dumps({"account": "wxid_http", "msg_id": "http-1",
                           "text": "鲸鲸推流"}).encode()
        status, response = self._request(port, "POST", "/webhook/wechat", body, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "accepted")
        status, response = self._request(port, "POST", "/webhook/wechat", body, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "duplicate")
        self.assertEqual(len(self.backend.poll_events(None)), 1)

        missing, missing_body = self._request(
            port, "POST", "/webhook/wechat", body, {"Content-Type": "application/json"})
        self.assertEqual(missing, 401)
        self.assertEqual(missing_body["error_code"], "token_required")
        bad, bad_body = self._request(
            port, "POST", "/webhook/wechat", body,
            {"Content-Type": "application/json", "X-Bot-Token": "wrong"})
        self.assertEqual(bad, 403)
        self.assertEqual(bad_body["error_code"], "invalid_token")

    def test_unconfigured_token_still_fail_closed(self):
        with patch.dict(os.environ, {"WECHAT_BOT_TOKEN": ""}):
            server = self._start(token=None)
            status, response = self._request(
                server.server_port, "POST", "/webhook/wechat", b"{}",
                {"Content-Type": "application/json"})
        self.assertEqual(status, 503)
        self.assertEqual(response["error_code"], "webhook_token_not_configured")

    def test_router_uses_same_webhook_singleton(self):
        router = ReadPlaneRouter()
        backend = get_webhook_backend()
        router.register(1, backend, name="webhook")
        backend.enqueue({"account": "wxid_router", "msg_id": "r1", "text": "hi"})
        events = router.poll_events(None)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].account, "wxid_router")

    def test_whalegirl_receiver_mixin_payload_over_http_and_router(self):
        server = self._start()
        port = server.server_port
        headers = {
            "Content-Type": "application/json",
            "x-bot-token": "unit-secret",
            "x-whale-bridge": "1",
        }
        payload = {
            "chat_id": "room_alpha@chatroom",
            "chat_type": "group",
            "user_id": "user_sender_01",
            "senderId": "user_sender_01",
            "sender_id": "user_sender_01",
            "senderName": "张三",
            "nickname": "张三昵称",
            "text": "@Bot 请帮我看一下进度",
            "msg_id": "owner01:0:98765",
            "at_me": True,
            "mentioned_names": ["Bot"],
            "self_names": ["Bot"],
            "chat_title": "项目群",
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, response = self._request(port, "POST", "/webhook/wechat", body, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "accepted")

        router = ReadPlaneRouter([(1, get_webhook_backend())])
        events = router.poll_events(None)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.account, payload["chat_id"])
        self.assertEqual(event.msg_id, payload["msg_id"])
        self.assertEqual(event.payload["sender"], payload["senderName"])
        self.assertEqual(event.payload["chatType"], "group")
        self.assertEqual(event.payload["chatTitle"], "项目群")
        self.assertTrue(event.payload["atMe"])

        dup_status, dup_response = self._request(port, "POST", "/webhook/wechat", body, headers)
        self.assertEqual(dup_status, 200)
        self.assertEqual(dup_response["status"], "duplicate")
        self.assertTrue(dup_response["duplicate"])

    def test_webhook_store_persistence_and_monitor_layer1_ingest(self):
        from wechat_control.realtime_monitor import WeChatRealtimeMonitor

        store_file = self.root / "webhook_replay.jsonl"
        b1 = WhaleWebhookReadBackend(store_path=store_file)
        r1 = b1.enqueue({"chat_id": "user_p1", "senderName": "测试好友", "msg_id": "p-1", "text": "持久消息1"})
        self.assertEqual(r1["status"], "accepted")
        self.assertTrue(store_file.is_file())

        # Reloaded backend restores recent_messages & duplicate watermark
        b2 = WhaleWebhookReadBackend(store_path=store_file)
        self.assertEqual(b2.enqueue({"chat_id": "user_p1", "msg_id": "p-1", "text": "持久消息1"})["status"], "duplicate")
        self.assertEqual(b2.recent_messages(limit=5)[0]["text"], "持久消息1")

        # RealtimeMonitor ingests Layer 1 messages without touching Layer 2 OCR
        set_webhook_backend(b2)
        b2.enqueue({"chat_id": "user_p2", "senderName": "李四", "chat_title": "李四", "msg_id": "p-2", "text": "新推流消息"})
        mon = WeChatRealtimeMonitor(
            self.engine,
            state_path=self.root / "mon_state.json",
            events_path=self.root / "mon_events.jsonl",
        )
        with patch.object(mon.read_plane, "poll_control_events") as ctrl_mock:
            mon._consume_read_plane_events(include_layer0=False)
        ctrl_mock.assert_not_called()
        state = mon.state_summary()
        self.assertEqual(len(state["layer1Recent"]), 1)
        self.assertEqual(state["layer1Recent"][0]["msgId"], "p-2")
        self.assertEqual(state["contacts"]["李四"]["lastSeenPreview"], "新推流消息")
        self.assertEqual(state["contacts"]["李四"]["lastLayer1MsgId"], "p-2")
        self.assertEqual(state["contacts"]["李四"]["lastReadSource"], "whale_webhook")

        rp_status = mon.get_read_plane_status()
        self.assertTrue(rp_status["enabled"])
        self.assertTrue(rp_status["layer1Active"])
        self.assertIn("L1:local_sqlite", rp_status["layers"])

        feed = mon.get_recent_feed(limit=10, layer="1")
        self.assertTrue(any(item["msgId"] == "p-2" and item["layer"] == 1 for item in feed))


if __name__ == "__main__":
    unittest.main()
