"""Step 1 P0 hardening tests: HTTP gate, write plane, plugin/auth integrity."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.app_use_studio import (  # noqa: E402
    build_plugin_runner_env,
    truncate_runner_output,
)
from wechat_control.auth_gate import ALL_CAPABILITIES, StudioAuthGate  # noqa: E402
from wechat_control.engine import WeChatControlEngine, WritePlaneLease  # noqa: E402
from wechat_control.http_security import (  # noqa: E402
    DEFAULT_MAX_BODY_BYTES,
    check_http_request,
    is_allowed_ocr_path,
    sanitize_error_message,
)
from wechat_control.live_inspector import _matches_target  # noqa: E402
from wechat_control.mcp_server import create_http_server  # noqa: E402
from wechat_control.workflow_market import WorkflowPluginMarket  # noqa: E402


def _offline_model_requester(method, url, **kwargs):
    raise ConnectionRefusedError("offline in unit tests")


def _headers(**values) -> Message:
    msg = Message()
    for key, value in values.items():
        msg[key] = value
    return msg


class HttpGateUnitTest(unittest.TestCase):
    BASE = dict(
        method="POST",
        path="/send",
        client_ip="127.0.0.1",
        server_port=18788,
        bot_token="unit-secret",
    )

    def _check(self, headers: Message, **overrides):
        payload = dict(self.BASE)
        payload.update(overrides)
        payload["headers"] = headers
        return check_http_request(**payload)

    def test_host_origin_and_simple_writes_are_blocked(self):
        cases = [
            ("evil host", _headers(Host="evil.com", **{"Content-Type": "application/json"}), 403),
            ("cross-site origin", _headers(
                Host="127.0.0.1:18788", Origin="https://evil.example",
                **{"Content-Type": "application/json"}), 403),
            ("origin null form", _headers(
                Host="127.0.0.1:18788", Origin="null",
                **{"Content-Type": "application/x-www-form-urlencoded"}), 403),
            ("text plain", _headers(
                Host="127.0.0.1:18788", **{"Content-Type": "text/plain"}), 403),
            ("multipart", _headers(
                Host="127.0.0.1:18788", Origin="null",
                **{"Content-Type": "multipart/form-data"}), 403),
            ("cross-site referer", _headers(
                Host="127.0.0.1:18788", Referer="https://evil.example/p",
                **{"Content-Type": "application/json"}), 403),
        ]
        for name, headers, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(self._check(headers).status, expected)
        ok = self._check(_headers(
            Host="127.0.0.1:18788", **{"Content-Type": "application/json"}))
        self.assertTrue(ok.ok)

    def test_wkwebview_json_allowed_but_simple_write_denied(self):
        allowed = self._check(_headers(
            Host="127.0.0.1:18788", Origin="file://",
            **{"Content-Type": "application/json"}))
        self.assertTrue(allowed.ok)
        denied = self._check(_headers(
            Host="127.0.0.1:18788", Origin="capacitor://",
            **{"Content-Type": "text/plain"}))
        self.assertEqual(denied.status, 403)

    def test_non_loopback_requires_token(self):
        missing = self._check(
            _headers(Host="127.0.0.1:18788", **{"Content-Type": "application/json"}),
            client_ip="203.0.113.9")
        self.assertEqual(missing.status, 401)
        wrong = self._check(
            _headers(Host="127.0.0.1:18788", **{
                "Content-Type": "application/json", "X-Bot-Token": "wrong"}),
            client_ip="203.0.113.9")
        self.assertEqual(wrong.status, 403)
        good = self._check(
            _headers(Host="127.0.0.1:18788", **{
                "Content-Type": "application/json", "X-Bot-Token": "unit-secret"}),
            client_ip="203.0.113.9")
        self.assertTrue(good.ok)

    def test_body_limit_default_and_market_import(self):
        too_big = self._check(_headers(
            Host="127.0.0.1:18788",
            **{"Content-Type": "application/json", "Content-Length": str(DEFAULT_MAX_BODY_BYTES + 1)}))
        self.assertEqual(too_big.status, 413)
        market = self._check(_headers(
            Host="127.0.0.1:18788",
            **{"Content-Type": "application/json", "Content-Length": str(DEFAULT_MAX_BODY_BYTES + 1)}),
            path="/api/market/install")
        self.assertTrue(market.ok)
        self.assertTrue(self._check(_headers(
            Host="127.0.0.1:18788", **{"Content-Type": "application/json"}),
            path="/ocr").ok)

    def test_webhook_always_requires_token(self):
        unconfigured = check_http_request(
            method="POST", path="/webhook/wechat",
            headers=_headers(Host="127.0.0.1:18788", **{"Content-Type": "application/json"}),
            client_ip="127.0.0.1", server_port=18788)
        self.assertEqual(unconfigured.status, 503)
        missing = check_http_request(
            method="POST", path="/webhook/wechat",
            headers=_headers(Host="127.0.0.1:18788", **{"Content-Type": "application/json"}),
            client_ip="127.0.0.1", server_port=18788, bot_token="unit-secret")
        self.assertEqual(missing.status, 401)
        good = check_http_request(
            method="POST", path="/webhook/wechat",
            headers=_headers(Host="127.0.0.1:18788", **{
                "Content-Type": "application/json", "X-Bot-Token": "unit-secret"}),
            client_ip="127.0.0.1", server_port=18788, bot_token="unit-secret")
        self.assertTrue(good.ok)

    def test_error_redaction_single_line_and_length(self):
        message = "failed sk-abcdefghijkl ghp_abcdefghijk AIza123456789012345 AKIAABCDEFGHIJKLMNOP\nsecond\n" + "x" * 400
        clean = sanitize_error_message(message)
        self.assertNotIn("\n", clean)
        self.assertLessEqual(len(clean), 200)
        for marker in ("sk-abcdefghijkl", "ghp_abcdefghijk", "AIza123456789012345", "AKIAABCDEFGHIJKLMNOP"):
            self.assertNotIn(marker, clean)

    def test_ocr_path_containment(self):
        roots = [Path(tempfile.gettempdir()) / "snapshot-root"]
        self.assertTrue(is_allowed_ocr_path(
            str(roots[0] / "shot.png"), allowed_roots=roots))
        self.assertFalse(is_allowed_ocr_path("/etc/hosts", allowed_roots=roots))
        self.assertFalse(is_allowed_ocr_path("/etc/passwd.png", allowed_roots=roots))
        self.assertFalse(is_allowed_ocr_path(
            str(roots[0] / ".." / "outside.png"), allowed_roots=roots))


class HttpServerRedTeamTest(unittest.TestCase):
    """Exercise the real mounted gate through create_http_server."""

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
        self.engine.auth_grant(ALL_CAPABILITIES, authorized_by="step1-test")

    def tearDown(self):
        self.tmp.cleanup()

    def _start(self, token="unit-secret"):
        server = create_http_server(self.engine, "127.0.0.1", 0, bot_token=token)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server

    def request(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def test_real_server_red_team_matrix(self):
        server = self._start()
        port = server.server_port
        payload = json.dumps({"target": "测试群", "text": "hi"}).encode()
        json_headers = {"Content-Type": "application/json"}
        cases = [
            ("host", {"Host": "evil.com", **json_headers}, payload, 403),
            ("origin", {**json_headers, "Origin": "https://evil.example"}, payload, 403),
            ("origin null form", {**json_headers, "Origin": "null",
                                  "Content-Type": "application/x-www-form-urlencoded"}, payload, 403),
            ("text plain", {"Content-Type": "text/plain"}, payload, 403),
        ]
        for name, headers, body, expected in cases:
            with self.subTest(case=name):
                status, _, _ = self.request(port, "POST", "/send", body, headers)
                self.assertEqual(status, expected)
        status, _, response_headers = self.request(port, "GET", "/status", headers={})
        self.assertEqual(status, 200)
        self.assertEqual(response_headers.get("X-Content-Type-Options"), "nosniff")

    def test_webhook_without_configured_token_fails_closed(self):
        with patch.dict(os.environ, {"WECHAT_BOT_TOKEN": ""}):
            server = self._start(token=None)
            status, raw, _ = self.request(
                server.server_port, "POST", "/webhook/wechat", b"{}",
                {"Content-Type": "application/json"})
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(raw)["error_code"], "webhook_token_not_configured")

    def test_ocr_out_of_bounds_path_is_403(self):
        server = self._start()
        payload = json.dumps({"image_path": "/etc/hosts"}).encode()
        status, raw, _ = self.request(
            server.server_port, "POST", "/ocr", payload, {"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error_code"], "ocr_path_not_allowed")

    def test_send_sticker_defaults_to_dry_run(self):
        engine = self.engine
        engine.send_wechat_sticker = Mock(return_value={"ok": True, "status": "dry_run_ok"})
        with patch("http.server.ThreadingHTTPServer.__init__", return_value=None) as init:
            create_http_server(engine, "127.0.0.1", 19001)
        handler_type = init.call_args.args[1]
        body = json.dumps({"target": "测试群"}).encode()
        handler = handler_type.__new__(handler_type)
        handler.command = "POST"
        handler.path = "/api/send-sticker"
        handler.server = SimpleNamespace(server_port=19001)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = _headers(
            Host="localhost:19001", Origin="http://localhost:19001",
            **{"Content-Type": "application/json", "Content-Length": str(len(body))})
        handler.rfile = io.BytesIO(body)
        handler._send_json = Mock()
        handler.do_POST()
        kwargs = engine.send_wechat_sticker.call_args.kwargs
        self.assertTrue(kwargs["dry_run"])
        self.assertFalse(kwargs["confirm_send"])


class TargetMatchingTest(unittest.TestCase):
    def test_short_substring_and_two_char_ellipsis_rejected(self):
        self.assertFalse(_matches_target("心安", "心"))
        self.assertFalse(_matches_target("openbot", "Op..."))
        self.assertFalse(_matches_target("项目一组", "一组"))
        self.assertFalse(_matches_target("项目一组", "项目..."))

    def test_exact_and_roster_multiset_allowed(self):
        self.assertTrue(_matches_target("心安", "心安 星期二"))
        self.assertTrue(_matches_target("张三、李四、王五", "王五、张三、李四"))

    def test_unique_long_ellipsis_prefix_and_ambiguity_fail_closed(self):
        self.assertTrue(_matches_target("张三李四王五", "张三李四…"))
        # Prefix appears twice in target -> ambiguous -> fail closed.
        self.assertFalse(_matches_target("abababab", "abab..."))
        # Two different ellipsis prefixes both match -> fail closed.
        self.assertFalse(_matches_target("张三李四王五", "张三…李四…"))


class WritePlaneTest(unittest.TestCase):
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
        self.engine.auth_grant(ALL_CAPABILITIES, authorized_by="step1-test")
        self.engine.write_lease.cooldown_seconds = 0.0
        self.engine.antiban.global_daily = 999
        self.engine.antiban.global_hourly = 999
        self.engine.antiban.per_contact_hourly = 999
        self.engine.antiban.min_reply_gap_seconds = 0

    def tearDown(self):
        self.tmp.cleanup()

    def test_lease_cooldown_and_self_echo(self):
        clock = {"now": 1000.0}
        lease = WritePlaneLease(cooldown_seconds=0.5, now_fn=lambda: clock["now"])
        token = lease.acquire()
        self.assertTrue(lease.active)
        lease.release(token, target="测试群", text="hello", record_echo=True)
        self.assertFalse(lease.active)
        self.assertTrue(lease.is_self_echo("测试群", "hello"))
        self.assertFalse(lease.is_self_echo("测试群", "other"))
        clock["now"] += 0.6
        token2 = lease.acquire()
        lease.release(token2, target="测试群", text="hello", record_echo=False)
        self.assertFalse(lease.release("bogus"))

    def test_native_timeout_is_unconfirmed_and_force_retry_breaks_lock(self):
        self.engine._run_native = Mock(return_value={
            "ok": False, "error_code": "native_timeout", "error": "timed out",
        })
        kwargs = dict(
            target="测试群", text="需要确认的消息", dry_run=False,
            confirm_send=True, silent_mode=False, skip_navigation=True,
            manual_trigger=True,
        )
        first = self.engine.send_text(**kwargs)
        self.assertEqual(first["status"], "unconfirmed")
        self.assertFalse(first["retryable"])
        self.assertTrue(self.dedup_held())
        second = self.engine.send_text(**kwargs)
        self.assertEqual(second["status"], "blocked_unconfirmed")
        third = self.engine.send_text(**kwargs, force_retry=True)
        self.assertEqual(third["status"], "unconfirmed")
        self.assertTrue(third.get("forceRetry"))
        self.assertTrue(third["retryable"])

    def dedup_held(self) -> bool:
        return self.engine.dedup.is_unconfirmed("测试群", "需要确认的消息")

    def test_system_account_send_is_blocked(self):
        self.engine._run_native = Mock(return_value={"ok": True})
        for target in ("服务通知", "微信团队", "订阅号消息", "gh_abc123", "weixin://dl/business"):
            with self.subTest(target=target):
                result = self.engine.send_text(
                    target, "hi", dry_run=False, confirm_send=True, silent_mode=False)
                self.assertEqual(result["status"], "blocked_system_account")
        self.engine._run_native.assert_not_called()

    def test_antiban_blocks_automatic_but_audits_manual(self):
        self.engine.antiban.check_can_send = Mock(return_value=(False, "contact_gap:0s<90s"))
        self.engine._run_native = Mock(return_value={"ok": True, "sent": True})
        automatic = self.engine.send_text(
            "测试群", "自动消息", dry_run=False, confirm_send=True,
            silent_mode=False, skip_navigation=True)
        self.assertEqual(automatic["status"], "blocked_antiban")
        sent_calls = [c for c in self.engine._run_native.call_args_list
                      if c.args and "paste-and-verify" in c.args[0]]
        self.assertEqual(sent_calls, [])
        manual = self.engine.send_text(
            "测试群", "手动消息", dry_run=False, confirm_send=True,
            silent_mode=False, skip_navigation=True, manual_trigger=True)
        self.assertTrue(manual["ok"])


class AuthAndPluginIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_digest_tamper_fails_closed_and_legacy_is_compatible(self):
        path = self.root / "auth.json"
        gate = StudioAuthGate(path)
        gate.grant()
        self.assertEqual(gate.get_state()["digestStatus"], "verified")
        self.assertTrue(gate.is_allowed("ocr"))
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["capabilities"] = ["send_text_live"]
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(gate.get_state()["digestStatus"], "mismatch")
        self.assertFalse(gate.is_allowed("ocr"))
        legacy_path = self.root / "legacy.json"
        legacy_path.write_text(json.dumps({"authorized": True, "capabilities": ["ocr"]}), encoding="utf-8")
        with self.assertWarns(RuntimeWarning):
            legacy_state = StudioAuthGate(legacy_path).get_state()
        self.assertEqual(legacy_state["digestStatus"], "legacy_without_digest")
        self.assertTrue(StudioAuthGate(legacy_path).is_allowed("ocr"))

    def _zip_bytes(self, manifest: dict) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
            zf.writestr("runner.js", "console.log('ok')")
            zf.writestr("workflows/wf.json", json.dumps({
                "id": "wf-runner", "name": "Runner", "steps": [],
            }))
        return buf.getvalue()

    def test_install_records_integrity_metadata(self):
        market = WorkflowPluginMarket(data_dir=self.root / "market")
        manifest = {
            "schema": "wechatbot.workflow-plugin/1",
            "id": "runner-pack", "name": "Runner Pack", "version": "1.0.0",
            "permissions": ["cli:test"], "trustTier": "community",
            "runners": {"demo": {"entry": "runner.js", "runtime": "node"}},
            "workflows": ["workflows/wf.json"],
        }
        zip_path = self.root / "plugin.zip"
        zip_path.write_bytes(self._zip_bytes(manifest))
        result = market.install_plugin(zip_path=str(zip_path), approve_permissions=True)
        self.assertTrue(result["ok"], result)
        record = market._state["installed"]["runner-pack"]
        self.assertIn("demo", record["runnerFileHashes"])
        self.assertIsInstance(record["pluginEpoch"], int)
        self.assertIn("authRevision", record)
        self.assertTrue(record["runnerExecutionApproved"])
        resolved = market.resolve_runner("runner-pack", "demo")
        self.assertTrue(resolved["ok"], resolved)

        # Tampering with the runner file on disk must be detected before execution.
        runner = Path(record["installPath"]) / "runner.js"
        runner.write_text("console.log('evil')", encoding="utf-8")
        self.assertEqual(
            market.resolve_runner("runner-pack", "demo")["error_code"],
            "PLUGIN_RUNNER_HASH_MISMATCH")

    def test_empty_permissions_with_runners_no_longer_skips_gate(self):
        market = WorkflowPluginMarket(data_dir=self.root / "market2")
        install_dir = self.root / "installed"
        install_dir.mkdir()
        (install_dir / "runner.js").write_text("console.log('x')", encoding="utf-8")
        with market._lock:
            market._state["installed"]["rogue"] = {
                "id": "rogue", "enabled": True,
                "installPath": str(install_dir),
                "grantedPermissions": [], "permissions": [],
                "runnerExecutionApproved": False,
                "pluginEpoch": 1, "authRevision": "unavailable",
                "runnerFileHashes": {"demo": hashlib.sha256(b"console.log('x')").hexdigest()},
                "manifest": {
                    "permissions": [],
                    "runners": {"demo": {"entry": "runner.js", "runtime": "node"}},
                },
            }
        denied = market.resolve_runner("rogue", "demo")
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "PLUGIN_PERMISSION_DENIED")

    def test_plugin_runner_env_does_not_leak_host_secrets(self):
        secrets = {
            "OPENAI_API_KEY": "sk-leak-me",
            "GITHUB_TOKEN": "ghp-leak-me",
            "GOOGLE_API_KEY": "AIzaLeakMe1234567890",
            "AWS_SECRET_ACCESS_KEY": "secret-value",
            "X_BOT_TOKEN": "bot-secret",
        }
        with patch.dict(os.environ, secrets):
            env = build_plugin_runner_env()
        self.assertEqual(set(env), {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ"})
        self.assertEqual(env["HOME"], str(Path.home()))
        for value in secrets.values():
            self.assertNotIn(value, env.values())
        import inspect
        self.assertNotIn("/Users/mac", inspect.getsource(build_plugin_runner_env))

    def test_plugin_runner_output_truncation(self):
        text, truncated = truncate_runner_output("z" * (600 * 1024))
        self.assertTrue(truncated)
        self.assertEqual(len(text.encode("utf-8")), 512 * 1024)
        short, truncated_short = truncate_runner_output("ok")
        self.assertFalse(truncated_short)
        self.assertEqual(short, "ok")


if __name__ == "__main__":
    unittest.main()
