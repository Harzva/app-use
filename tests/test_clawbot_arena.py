"""Unit tests for ClawBot Adversarial Arena (`wechat_control/clawbot_arena.py`)."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.clawbot_arena import (  # noqa: E402
    ARENA_MODALITIES,
    ARENA_SCENARIOS,
    ClawBotAdversarialArena,
    ensure_sample_video,
    probe_clawbot_bridge,
    start_clawbot_bridge,
)
from wechat_control.coevolution_engine import DualProductCoevolutionEngine  # noqa: E402
from wechat_control.whalegirl_humanizer import HumanizerStudioStore  # noqa: E402


class _FakeBindings:
    def __init__(self, targets=None):
        self._targets = list(targets or ["微信 ClawBot"])

    def bound_targets(self):
        return list(self._targets)


def _make_mock_engine(tmp: Path):
    stickers = tmp / "stickers"
    (stickers / "开心").mkdir(parents=True)
    (stickers / "开心" / "happy1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

    engine = Mock()
    engine.bindings = _FakeBindings(["微信 ClawBot"])
    engine.humanizer_studio = HumanizerStudioStore(tmp / "humanizer.json", stickers_dir=stickers)
    engine.coevolution = DualProductCoevolutionEngine(
        state_path=tmp / "coev_state.json",
        corpus_path=tmp / "coev_corpus.jsonl",
        sync_path=tmp / "coev_sync.json",
        botstudio_work_dir=tmp / "missing_work_dir",
    )
    engine.kf = Mock()
    engine.kf.generate_reply.side_effect = [
        {"replyText": f"第{i}轮真话直说，先把重点摆出来 [旺柴]"} for i in range(1, 30)
    ]
    engine.send_humanized_bubbles.side_effect = lambda target, bubbles, **kw: {
        "ok": True,
        "status": "sent" if not kw.get("dry_run") else "dry_run",
        "bubbles": bubbles,
        "sentCount": len(bubbles),
    }
    engine.send_image.side_effect = lambda target, path, **kw: {
        "ok": True,
        "status": "sent" if not kw.get("dry_run") else "dry_run_ok",
        "imagePath": path,
    }
    engine.send_voice_attachment.side_effect = lambda target, text, **kw: {
        "ok": True,
        "status": "sent" if not kw.get("dry_run") else "dry_run_ok",
        "draft": text,
    }
    engine.send_video.side_effect = lambda target, path, **kw: {
        "ok": True,
        "status": "sent" if not kw.get("dry_run") else "dry_run_ok",
        "videoPath": path,
    }
    return engine


class BridgeAndMediaTests(unittest.TestCase):
    def test_probe_redacts_account_and_strips_logs(self):
        fake_out = (
            "Running (PID 4321)\n"
            "WeChat Bound: true (accountId=abcd1234efgh@im.bot, userId=o9secret999@im.wechat, savedAt=2026-12-03T00:00:00Z)\n"
            "Active Route: mode=openbot, primary=true, bot=HarvisBrain\n"
            "--- Recent Logs ---\n"
            "[00:01] Message from o9secret999@im.wechat: private chat line\n"
        )
        with patch("wechat_control.clawbot_arena._resolve_tool_path", return_value="/usr/local/bin/clawbot-agy"):
            with patch("wechat_control.clawbot_arena.subprocess.run", return_value=Mock(stdout=fake_out, stderr="")):
                info = probe_clawbot_bridge()
        self.assertTrue(info["cliFound"])
        self.assertTrue(info["running"])
        self.assertEqual(info["pid"], 4321)
        self.assertTrue(info["bound"])
        self.assertEqual(info["accountRedacted"], "abcd***@im.bot")
        self.assertIn("HarvisBrain", info["route"])
        self.assertNotIn("o9secret999", info["rawStatus"])
        self.assertNotIn("private chat line", info["rawStatus"])

    def test_start_bridge_and_sample_video_creation(self):
        with patch("wechat_control.clawbot_arena._resolve_tool_path", return_value="/usr/local/bin/clawbot-agy"):
            with patch(
                "wechat_control.clawbot_arena.probe_clawbot_bridge",
                side_effect=[
                    {"cliFound": True, "running": False, "pid": None, "bound": True, "route": "", "accountRedacted": "", "rawStatus": "Not running"},
                    {"cliFound": True, "running": True, "pid": 999, "bound": True, "route": "", "accountRedacted": "", "rawStatus": "Running (PID 999)"},
                ],
            ):
                with patch("wechat_control.clawbot_arena.subprocess.Popen") as popen_mock:
                    res = start_clawbot_bridge(wait_seconds=1.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["started"])
        self.assertEqual(res["pid"], 999)
        popen_mock.assert_called_once()

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)

            def fake_ffmpeg(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 512)
                return Mock(returncode=0)

            with patch("wechat_control.clawbot_arena._resolve_tool_path", return_value="/usr/local/bin/ffmpeg"):
                with patch("wechat_control.clawbot_arena.subprocess.run", side_effect=fake_ffmpeg) as run_mock:
                    clip = ensure_sample_video(out_dir)
                    self.assertIsNotNone(clip)
                    self.assertTrue(clip.is_file())
                    # Second call reuses cached valid clip
                    clip2 = ensure_sample_video(out_dir)
                    self.assertEqual(clip, clip2)
                    self.assertEqual(run_mock.call_count, 1)


class AdversarialArenaTests(unittest.TestCase):
    def test_scenarios_and_live_requires_confirm_send(self):
        self.assertEqual(
            [s["id"] for s in ARENA_SCENARIOS],
            ["living_human_banter", "multimodal_full_stack", "anti_ai_stress", "business_sales_drill"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            arena = ClawBotAdversarialArena(
                _make_mock_engine(tdir),
                tdir / "arena.json",
                bridge_prober=lambda: {"running": True, "pid": 1, "bound": True, "route": "openbot", "accountRedacted": "a***@im.bot", "cliFound": True, "rawStatus": "Running"},
            )
            denied = arena.run_session(mode="live", confirm_send=False)
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["error_code"], "live_confirm_required")

            status = arena.get_status()
            self.assertTrue(status["ok"])
            self.assertTrue(status["targetBound"])
            self.assertEqual(status["modalities"], list(ARENA_MODALITIES))
            self.assertEqual(len(status["scenarios"]), 4)

    def test_simulated_all_four_modalities_and_coevolution_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            video_file = tdir / "demo.mp4"
            video_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"1" * 512)
            arena = ClawBotAdversarialArena(
                engine,
                tdir / "arena.json",
                bridge_prober=lambda: {"running": False, "pid": None, "bound": True, "route": "", "accountRedacted": "", "cliFound": True, "rawStatus": "Not running"},
            )
            res = arena.run_session(
                mode="simulated",
                max_rounds=4,
                cooldown_seconds=0.0,
                scenario_id="multimodal_full_stack",
                modalities=["text", "sticker", "voice", "video"],
                video_path=str(video_file),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["stopReason"], "completed")
            self.assertEqual(res["roundsCompleted"], 4)
            self.assertEqual(res["modalitiesCovered"], ["text", "sticker", "voice", "video"])
            self.assertGreater(res["wechatBotAvgScore"], 0.0)
            self.assertGreater(res["clawBotAvgScore"], 0.0)
            engine.send_humanized_bubbles.assert_called_once()
            engine.send_image.assert_called_once()
            engine.send_voice_attachment.assert_called_once()
            engine.send_video.assert_called_once()
            self.assertEqual(engine.coevolution.get_summary()["vlseBotLayer"]["totalTurns"], 4)

            # Persistence across reload
            reloaded = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            self.assertEqual(len(reloaded.get_status()["recentRuns"]), 1)

    def test_max_rounds_clamped_and_consecutive_errors_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            arena = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            clamped = arena.run_session(
                mode="simulated",
                max_rounds=50,
                cooldown_seconds=0.0,
                modalities=["text"],
            )
            self.assertEqual(clamped["roundsRequested"], 20)
            self.assertEqual(clamped["roundsCompleted"], 20)

            engine.send_humanized_bubbles.side_effect = lambda *a, **kw: {"ok": False, "status": "send_failed", "error": "boom"}
            err_res = arena.run_session(
                mode="simulated",
                max_rounds=5,
                cooldown_seconds=0.0,
                modalities=["text"],
            )
            self.assertEqual(err_res["stopReason"], "consecutive_errors")
            self.assertEqual(err_res["roundsCompleted"], 2)

    def test_mocked_live_echo_filter_and_duplicate_peer_loop_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            engine.inspector = None
            sent_texts = []

            def fake_bubbles(target, bubbles, **kw):
                for b in bubbles:
                    sent_texts.append(b["text"])
                return {"ok": True, "status": "sent", "bubbles": bubbles, "sentCount": len(bubbles)}

            engine.send_humanized_bubbles.side_effect = fake_bubbles
            # Snapshot 1 (before r1): []
            # Poll 1a (echo of our r1 text -> must ignore), Poll 1b (peer sends "你好呀")
            # Snapshot 2 (before r2): ["你好呀"]
            # Poll 2a (peer sends "你好呀" AGAIN -> duplicate_peer_loop!)
            poll_seq = iter([
                [],
                [{"direction": "peer", "text": "第1轮真话直说，先把重点摆出来 [旺柴]"}],
                [{"direction": "peer", "text": "第1轮真话直说，先把重点摆出来 [旺柴]"}, {"direction": "peer", "text": "你好呀"}],
                [{"direction": "peer", "text": "你好呀"}],
                [{"direction": "peer", "text": "你好呀"}, {"direction": "peer", "text": "你好呀"}],
            ])
            engine.read_messages.side_effect = lambda *a, **kw: {"ok": True, "messages": next(poll_seq)}

            arena = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            with patch.object(arena._stop_event, "wait", return_value=False):
                res = arena.run_session(
                    mode="live",
                    confirm_send=True,
                    max_rounds=5,
                    cooldown_seconds=0.1,  # clamped >= 2.0 in live mode
                    reply_timeout_seconds=5.0,
                    modalities=["text"],
                )
            self.assertEqual(res["stopReason"], "duplicate_peer_loop")
            self.assertEqual(res["roundsCompleted"], 2)
            self.assertEqual(res["turns"][0]["peerReply"], "你好呀")
            self.assertEqual(res["turns"][1]["peerReply"], "你好呀")
            self.assertTrue(len(sent_texts) >= 2)

    def test_async_stop_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            entered = threading.Event()

            def slow_send(*a, **kw):
                entered.set()
                time.sleep(0.05)
                return {"ok": True, "status": "dry_run", "bubbles": [], "sentCount": 1}

            engine.send_humanized_bubbles.side_effect = slow_send
            arena = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            started = arena.run_session(
                mode="simulated",
                max_rounds=10,
                cooldown_seconds=2.0,
                modalities=["text"],
                async_run=True,
            )
            self.assertTrue(started["ok"])
            self.assertTrue(started["started"])
            self.assertTrue(entered.wait(timeout=2.0))
            stop_res = arena.stop()
            self.assertTrue(stop_res["ok"])
            if arena._worker is not None:
                arena._worker.join(timeout=3.0)
            recent = arena.get_status()["recentRuns"]
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["stopReason"], "stopped_by_user")
            self.assertEqual(recent[0]["status"], "stopped")

    def test_exception_persists_partial_run_and_clears_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            calls = {"n": 0}

            def flaky_send(*a, **kw):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise TimeoutError("write lease timeout after 30s")
                return {"ok": True, "status": "dry_run", "bubbles": [], "sentCount": 1}

            engine.send_humanized_bubbles.side_effect = flaky_send
            store_file = tdir / "arena.json"
            arena = ClawBotAdversarialArena(engine, store_file, bridge_prober=lambda: {})
            res = arena.run_session(
                mode="simulated",
                max_rounds=3,
                cooldown_seconds=0.0,
                modalities=["text"],
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["stopReason"], "exception:TimeoutError")
            self.assertIn("write lease timeout", res["error"])
            self.assertEqual(res["roundsCompleted"], 1)
            status = arena.get_status()
            self.assertIsNone(status["activeRun"])
            self.assertEqual(len(status["recentRuns"]), 1)
            self.assertEqual(status["recentRuns"][0]["stopReason"], "exception:TimeoutError")
            persisted = json.loads(store_file.read_text(encoding="utf-8"))
            self.assertEqual(len(persisted["recentRuns"]), 1)

    def test_snapshot_peer_messages_ignores_untagged_read_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            engine.inspector = None
            engine.read_messages.return_value = {
                "ok": True,
                "messages": [
                    "bare ocr string",
                    {"text": "missing direction ocr line"},
                    {"direction": "", "text": "empty direction"},
                    {"direction": "self", "text": "我发出的消息"},
                    {"direction": "peer", "text": "对方真实回复"},
                ],
            }
            arena = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            peers = arena._snapshot_peer_messages("微信 ClawBot")
            self.assertEqual(peers, ["对方真实回复"])

    def test_round1_explicit_opening_text_bypasses_kf_and_forwards_live_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            engine.inspector = None
            seen_kwargs = []

            def strict_send(target, bubbles, *, confirm_send=False, dry_run=True, mood="happy",
                            send_sticker=False, source="clawbot_arena", is_test_contact=False,
                            manual_trigger=False):
                seen_kwargs.append({
                    "bubbles": bubbles,
                    "is_test_contact": is_test_contact,
                    "manual_trigger": manual_trigger,
                })
                return {"ok": True, "status": "sent", "bubbles": bubbles, "sentCount": len(bubbles)}

            engine.send_humanized_bubbles = strict_send
            poll_seq = iter([
                [],
                [{"direction": "peer", "text": "收到你的第一轮开场白了"}],
            ])
            engine.read_messages.side_effect = lambda *a, **kw: {"ok": True, "messages": next(poll_seq)}

            arena = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            res = arena.run_session(
                mode="live",
                confirm_send=True,
                max_rounds=1,
                cooldown_seconds=2.0,
                reply_timeout_seconds=5.0,
                modalities=["text"],
                opening_text="自定义开场白：直接测这一句",
            )
            self.assertTrue(res["ok"])
            engine.kf.generate_reply.assert_not_called()
            self.assertEqual(res["turns"][0]["outboundText"], "自定义开场白：直接测这一句")
            self.assertEqual(seen_kwargs[0]["is_test_contact"], True)
            self.assertEqual(seen_kwargs[0]["manual_trigger"], True)

            # Narrow-signature mock without is_test_contact/manual_trigger still works cleanly
            def narrow_send(target, bubbles, dry_run=True, confirm_send=False, mood="happy",
                            send_sticker=False, source="clawbot_arena"):
                return {"ok": True, "status": "dry_run", "bubbles": bubbles, "sentCount": len(bubbles)}

            engine.send_humanized_bubbles = narrow_send
            sim_res = arena.run_session(
                mode="simulated",
                max_rounds=1,
                cooldown_seconds=0.0,
                modalities=["text"],
                opening_text="窄签名测试",
            )
            self.assertTrue(sim_res["ok"])
            self.assertEqual(sim_res["turns"][0]["outboundText"], "窄签名测试")

    def test_live_sticker_and_video_forward_manual_trigger_and_support_narrow_mocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine = _make_mock_engine(tdir)
            engine.inspector = None
            video_file = tdir / "clip.mp4"
            video_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"1" * 512)

            seen_img = []
            seen_vid = []

            def strict_img(target, image_path, *, dry_run=False, confirm_send=True, manual_trigger=False):
                seen_img.append({"path": image_path, "manual_trigger": manual_trigger})
                return {"ok": True, "status": "sent", "imagePath": image_path}

            def strict_vid(target, video_path, *, dry_run=True, confirm_send=False, manual_trigger=False):
                seen_vid.append({"path": video_path, "manual_trigger": manual_trigger})
                return {"ok": True, "status": "sent", "videoPath": video_path}

            engine.send_image = strict_img
            engine.send_video = strict_vid
            poll_seq = iter([
                [],
                [{"direction": "peer", "text": "表情包收到啦"}],
                [{"direction": "peer", "text": "表情包收到啦"}],
                [{"direction": "peer", "text": "表情包收到啦"}, {"direction": "peer", "text": "视频也收到啦"}],
            ])
            engine.read_messages.side_effect = lambda *a, **kw: {"ok": True, "messages": next(poll_seq)}

            arena = ClawBotAdversarialArena(engine, tdir / "arena.json", bridge_prober=lambda: {})
            with patch.object(arena._stop_event, "wait", return_value=False):
                res = arena.run_session(
                    mode="live",
                    confirm_send=True,
                    max_rounds=2,
                    cooldown_seconds=2.0,
                    reply_timeout_seconds=5.0,
                    modalities=["sticker", "video"],
                    video_path=str(video_file),
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["roundsCompleted"], 2)
            self.assertEqual(seen_img[0]["manual_trigger"], True)
            self.assertEqual(seen_vid[0]["manual_trigger"], True)

            # Narrow-signature mocks without manual_trigger also succeed
            def narrow_img(target, image_path, dry_run=False, confirm_send=True):
                return {"ok": True, "status": "dry_run_ok", "imagePath": image_path}

            def narrow_vid(target, video_path, dry_run=True, confirm_send=False):
                return {"ok": True, "status": "dry_run_ok", "videoPath": video_path}

            engine.send_image = narrow_img
            engine.send_video = narrow_vid
            sim_res = arena.run_session(
                mode="simulated",
                max_rounds=2,
                cooldown_seconds=0.0,
                modalities=["sticker", "video"],
                video_path=str(video_file),
            )
            self.assertTrue(sim_res["ok"])
            self.assertEqual(sim_res["roundsCompleted"], 2)


def _offline_http_requester(method, url, **kwargs):
    raise ConnectionRefusedError("offline in unit tests")


class ClawBotArenaBackendIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        stickers = self.root / "stickers"
        (stickers / "开心").mkdir(parents=True)
        (stickers / "开心" / "joy.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        self.voice_key = self.root / "voice.key"
        self.voice_key.write_text("dummy-voice-key", encoding="utf-8")

        from wechat_control.auth_gate import ALL_CAPABILITIES
        from wechat_control.engine import WeChatControlEngine

        self._env_patch = patch.dict(
            "os.environ",
            {
                "WECHAT_STICKERS_DIR": str(stickers),
                "BOT_STUDIO_VOICE_API_KEY_FILE": str(self.voice_key),
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(self._tmp.cleanup)

        self.engine = WeChatControlEngine(
            audit_log_path=self.root / "audit.jsonl",
            auth_file_path=self.root / "studio_auth.json",
            bindings_file_path=self.root / "bindings.json",
            models_config_path=self.root / "models.json",
            model_http_requester=_offline_http_requester,
            knowledge_db_path=self.root / "kb.sqlite",
            personas_file_path=self.root / "personas.json",
            snapshots_dir=self.root / "snapshots",
            reports_dir=self.root / "reports",
            allowed_groups=["微信 ClawBot"],
        )
        self.engine.auth_grant(ALL_CAPABILITIES, authorized_by="arena-test")

    def test_engine_send_video_dry_run_and_allowlist(self) -> None:
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"1" * 128)

        with patch.object(
            self.engine,
            "_run_native",
            return_value={"ok": True, "sent": False, "dryRun": True, "mediaKind": "video", "sizeBytes": 136},
        ) as native_mock:
            res = self.engine.send_video("微信 ClawBot", str(clip), dry_run=True, confirm_send=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dry_run_ok")
        self.assertEqual(res["native"]["mediaKind"], "video")
        paste_calls = [c[0][0] for c in native_mock.call_args_list if c[0][0] and c[0][0][0] == "paste-file"]
        self.assertEqual(len(paste_calls), 1)
        self.assertEqual(paste_calls[0][:3], ["paste-file", "--file", str(clip)])

        blocked = self.engine.send_video("不在白名单联系人", str(clip), dry_run=True)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], "blocked_allowlist")

    def test_bind_and_status_modalities_readiness_shape(self) -> None:
        with patch(
            "wechat_control.engine.start_clawbot_bridge",
            return_value={"ok": True, "running": True, "started": True, "pid": 4242},
        ) as start_mock, patch.object(
            self.engine.clawbot_arena,
            "_bridge_prober",
            return_value={
                "running": True,
                "pid": 4242,
                "bound": True,
                "route": "mode=openbot, bot=HarvisBrain",
                "accountRedacted": "d546***@im.bot",
                "cliFound": True,
                "rawStatus": "Running (PID 4242)",
            },
        ):
            bound = self.engine.bind_clawbot_arena(target="微信 ClawBot", start_bridge=True)
            status = self.engine.get_clawbot_arena_status()

        start_mock.assert_called_once()
        self.assertTrue(bound["ok"])
        self.assertTrue(bound["targetBound"])
        self.assertTrue(bound["bridgeStartResult"]["ok"])
        self.assertTrue(status["targetBound"])
        mods = status["modalities"]
        self.assertIsInstance(mods, dict)
        self.assertTrue(mods["text"])
        self.assertEqual(mods["sticker"], {"ready": True, "count": 1})
        self.assertEqual(mods["voice"], {"ready": True, "provider": "doubao"})
        self.assertIn("ready", mods["video"])
        self.assertEqual(mods["video"]["driver"], "paste-file")
        self.assertIn("coevolution", status)

    def test_http_clawbot_arena_and_send_video_security_gate(self) -> None:
        from wechat_control.mcp_server import create_http_server

        clip = self.root / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"2" * 128)

        server = create_http_server(self.engine, "127.0.0.1", 0, bot_token="unit-secret")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        def req(method: str, path: str, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                raw = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = dict(headers or {})
                if body is not None and "Content-Type" not in hdrs:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=raw, headers=hdrs)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        with patch(
            "wechat_control.engine.start_clawbot_bridge",
            return_value={"ok": True, "running": True, "started": False, "alreadyRunning": True},
        ), patch.object(
            self.engine.clawbot_arena,
            "_bridge_prober",
            return_value={"running": True, "pid": 111, "bound": True, "route": "HarvisBrain", "cliFound": True},
        ), patch.object(
            self.engine,
            "_run_native",
            return_value={"ok": True, "sent": False, "dryRun": True, "mediaKind": "video", "sizeBytes": 136},
        ):
            st_get, doc_get = req("GET", "/api/clawbot-arena")
            self.assertEqual(st_get, 200)
            self.assertTrue(doc_get["ok"])
            self.assertIsInstance(doc_get["modalities"], dict)

            st_bind, doc_bind = req("POST", "/api/clawbot-arena/bind", {"target": "微信 ClawBot", "startBridge": True})
            self.assertEqual(st_bind, 200)
            self.assertTrue(doc_bind["targetBound"])

            st_start, doc_start = req(
                "POST",
                "/api/clawbot-arena/start",
                {
                    "target": "微信 ClawBot",
                    "mode": "simulated",
                    "maxRounds": 2,
                    "cooldownSeconds": 0.0,
                    "scenarioId": "living_human_banter",
                    "modalities": ["text"],
                    "asyncRun": False,
                },
            )
            self.assertEqual(st_start, 200)
            self.assertTrue(doc_start["ok"])
            self.assertEqual(doc_start["roundsCompleted"], 2)

            st_stop, doc_stop = req("POST", "/api/clawbot-arena/stop", {})
            self.assertEqual(st_stop, 200)
            self.assertTrue(doc_stop["ok"])

            local_origin = f"http://127.0.0.1:{server.server_port}"
            st_vid_dry, doc_vid_dry = req(
                "POST",
                "/api/send-video",
                {"target": "微信 ClawBot", "videoPath": str(clip), "dryRun": True},
                headers={"Origin": local_origin},
            )
            self.assertEqual(st_vid_dry, 200)
            self.assertTrue(doc_vid_dry["ok"])

            # Missing Origin on /api/send-video must be rejected by _workbench_allowed(post=True)
            st_vid_no_orig, doc_vid_no_orig = req(
                "POST",
                "/api/send-video",
                {"target": "微信 ClawBot", "videoPath": str(clip), "dryRun": True},
            )
            self.assertEqual(st_vid_no_orig, 403)
            self.assertEqual(doc_vid_no_orig.get("error_code"), "local_origin_required")

            # Live send-video without confirmSend=True must be rejected with 400
            st_vid_live_denied, doc_vid_live_denied = req(
                "POST",
                "/api/send-video",
                {"target": "微信 ClawBot", "videoPath": str(clip), "dryRun": False, "confirmSend": False},
                headers={"Origin": local_origin},
            )
            self.assertEqual(st_vid_live_denied, 400)
            self.assertEqual(doc_vid_live_denied.get("error_code"), "live_confirm_required")

        # Forged Host / Origin must be blocked (403 local_origin_required)
        for method, path, payload in (
            ("GET", "/api/clawbot-arena", None),
            ("POST", "/api/clawbot-arena/bind", {"target": "微信 ClawBot"}),
            ("POST", "/api/clawbot-arena/start", {"mode": "simulated"}),
            ("POST", "/api/clawbot-arena/stop", {}),
            ("POST", "/api/send-video", {"target": "微信 ClawBot", "videoPath": str(clip)}),
        ):
            st_host, err_host = req(method, path, payload, headers={"Host": "evil.com"})
            self.assertEqual(st_host, 403)
            self.assertEqual(err_host.get("error_code"), "local_origin_required")

            st_orig, err_orig = req(
                method,
                path,
                payload,
                headers={"Host": f"127.0.0.1:{server.server_port}", "Origin": "https://evil.com"},
            )
            self.assertEqual(st_orig, 403)
            self.assertEqual(err_orig.get("error_code"), "local_origin_required")

    def test_simulated_rollback_prevents_live_blocked_duplicate(self) -> None:
        from wechat_control.clawbot_arena import resolve_ffmpeg_bin

        ffmpeg_bin = resolve_ffmpeg_bin()
        self.assertTrue(ffmpeg_bin is None or Path(ffmpeg_bin).is_file())

        shared_opening = "帮我看下本地部署进展 [旺柴]"
        with patch.object(
            self.engine.clawbot_arena,
            "_generate_outbound_text",
            return_value=shared_opening,
        ):
            sim_res = self.engine.start_clawbot_arena(
                target="微信 ClawBot",
                mode="simulated",
                max_rounds=1,
                cooldown_seconds=0.0,
                modalities=["text"],
                opening_text=shared_opening,
                async_run=False,
            )
            self.assertTrue(sim_res["ok"])
            self.assertEqual(sim_res["roundsCompleted"], 1)

            with patch.object(
                self.engine,
                "send_text",
                wraps=self.engine.send_text,
            ), patch.object(
                self.engine,
                "_run_native",
                return_value={"ok": True, "sent": True, "readback": shared_opening},
            ), patch.object(
                self.engine.inspector,
                "select_session",
                return_value={"ok": True, "matchedTitle": "微信 ClawBot"},
            ), patch.object(
                self.engine.inspector,
                "find_popout_window",
                return_value=None,
            ), patch.object(
                self.engine.inspector,
                "inspect_messages",
                side_effect=[
                    {"ok": True, "bubbles": []},
                    {"ok": True, "bubbles": [{"direction": "peer", "text": "收到啦，没问题"}]},
                ],
            ), patch.object(
                self.engine.clawbot_arena._stop_event,
                "wait",
                return_value=False,
            ):
                live_res = self.engine.start_clawbot_arena(
                    target="微信 ClawBot",
                    mode="live",
                    confirm_send=True,
                    max_rounds=1,
                    cooldown_seconds=2.0,
                    reply_timeout_seconds=5.0,
                    modalities=["text"],
                    opening_text=shared_opening,
                    async_run=False,
                )
        self.assertTrue(live_res["ok"])
        self.assertEqual(live_res["roundsCompleted"], 1)
        receipt = live_res["turns"][0]["sendReceipt"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertNotEqual(receipt.get("status"), "blocked_duplicate")
        self.assertEqual(live_res["turns"][0]["peerReply"], "收到啦，没问题")


if __name__ == "__main__":
    unittest.main()
