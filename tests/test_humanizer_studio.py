"""Unit tests for WhaleGirl-grade Humanizer Studio (`whalegirl_humanizer.py`)."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.whalegirl_humanizer import (  # noqa: E402
    HUMANIZER_PRESETS,
    GroupReplyDecisionEngine,
    HumanizerStudioStore,
    ProactiveCareScheduler,
    StickerMoodMatcher,
    build_expression_prompt_block,
    default_humanizer_settings,
    normalize_humanizer_settings,
    split_wechat_bubbles,
)


class PresetsAndPromptTests(unittest.TestCase):
    def test_presets_and_normalization_bounds(self):
        self.assertEqual(len(HUMANIZER_PRESETS), 5)
        ids = [p["id"] for p in HUMANIZER_PRESETS]
        self.assertEqual(
            ids,
            ["jingjing-sharp", "warm-bestie", "calm-founder", "playful-geek", "caring-assistant"],
        )
        cfg = normalize_humanizer_settings(
            {
                "presetId": "unknown-preset",
                "maxBubbles": 99,
                "emojiLevel": "invalid",
                "care": {"windows": "09:00-12:00, bad-window, 22:00-02:00", "maxPerDay": -5},
            }
        )
        self.assertEqual(cfg["presetId"], "jingjing-sharp")
        self.assertEqual(cfg["maxBubbles"], 4)
        self.assertEqual(cfg["emojiLevel"], "normal")
        self.assertEqual(cfg["care"]["windows"], ["09:00-12:00", "22:00-02:00"])
        self.assertEqual(cfg["care"]["maxPerDay"], 0)

    def test_prompt_block_switches_and_group_disambiguation(self):
        cfg = default_humanizer_settings()
        block_on = build_expression_prompt_block(
            cfg,
            incoming_text="我拍了拍你，今天咋样？",
            is_group=True,
            is_owner=True,
            slang_lines=["有一说一别端水"],
        )
        self.assertIn("刀子嘴豆腐心", block_on)
        self.assertIn("严禁编造事实", block_on)
        self.assertIn("主动延展", block_on)
        self.assertIn("鲜明态度", block_on)
        self.assertIn("表情控制（normal）", block_on)
        self.assertIn("有一说一别端水", block_on)
        self.assertIn("拍一拍互动", block_on)
        self.assertIn("当前说话人是主人", block_on)

        off_cfg = {
            **cfg,
            "roastMode": False,
            "proactiveExtend": False,
            "expressOpinions": False,
            "emojiLevel": "off",
            "slangBoost": False,
            "bubbleSplitEnabled": False,
        }
        block_off = build_expression_prompt_block(off_cfg, is_group=True, is_owner=False)
        self.assertIn("表情控制（off）", block_off)
        self.assertIn("禁止使用任何", block_off)
        self.assertIn("简洁收尾", block_off)
        self.assertIn("客观中立", block_off)
        self.assertIn("当前为群聊成员", block_off)


class BubbleSplittingTests(unittest.TestCase):
    def test_splits_sentences_and_protects_urls_versions_code_and_links(self):
        text = (
            "先看看 v3.2.0 的日志。接口地址是 https://example.com/a/b?ver=1.2.3&ok=1，"
            "文档在 [说明](https://example.com/docs/v1.0) 里！配置里记得跑 `check_layers.py`。"
        )
        bubbles = split_wechat_bubbles(text, enabled=True, max_bubbles=3, min_delay_ms=550, max_delay_ms=1400)
        self.assertGreaterEqual(len(bubbles), 2)
        self.assertLessEqual(len(bubbles), 3)
        joined = " ".join(b["text"] for b in bubbles)
        self.assertIn("v3.2.0", joined)
        self.assertIn("https://example.com/a/b?ver=1.2.3&ok=1", joined)
        self.assertIn("[说明](https://example.com/docs/v1.0)", joined)
        self.assertIn("`check_layers.py`", joined)
        self.assertEqual(bubbles[0]["delayMs"], 0)
        for b in bubbles[1:]:
            self.assertGreaterEqual(b["delayMs"], 550)
            self.assertLessEqual(b["delayMs"], 1400)

    def test_disabled_or_single_bubble_returns_single_chunk(self):
        bubbles = split_wechat_bubbles("第一句。第二句！第三句？", enabled=False, max_bubbles=3)
        self.assertEqual(len(bubbles), 1)
        self.assertEqual(bubbles[0]["delayMs"], 0)
        self.assertEqual(split_wechat_bubbles("   "), [])


class GroupDecisionEngineTests(unittest.TestCase):
    def test_transactional_draft_commit_rollback_and_policies(self):
        clock = {"t": 1000.0}
        eng = GroupReplyDecisionEngine(now_fn=lambda: clock["t"])

        # Unengaged group chatter stays silent
        d0 = eng.decide("room1", incoming_text="大家好", sender="路人甲", is_group=True, is_mentioned=False)
        self.assertEqual(d0["action"], "silent")
        self.assertEqual(d0["reason"], "not_engaged")
        eng.commit(d0["txId"])

        # Mentioned starts engaged window
        d1 = eng.decide("room1", incoming_text="@Bot 帮我看下", sender="路人甲", is_group=True, is_mentioned=True)
        self.assertEqual(d1["action"], "reply")
        eng.commit(d1["txId"])

        # Follow-up within engagedWindowMinutes replies
        clock["t"] += 60.0
        d2 = eng.decide("room1", incoming_text="就刚才那个问题", sender="路人甲", is_group=True, is_mentioned=False)
        self.assertEqual(d2["action"], "reply")
        self.assertEqual(d2["reason"], "engaged_window_active")
        eng.commit(d2["txId"])

        # Draft + rollback restores state without mutating silentUntil
        tx = eng.draft("room1")
        d_silent = eng.decide(
            "room1",
            incoming_text="闭嘴先停会儿",
            sender="路人甲",
            is_group=True,
            tx_id=tx["txId"],
        )
        self.assertEqual(d_silent["action"], "silent")
        self.assertEqual(d_silent["reason"], "explicit_quiet_command")
        self.assertGreater(eng.get_chat_state("room1")["silentUntil"], clock["t"])
        self.assertTrue(eng.rollback(tx["txId"]))
        self.assertEqual(eng.get_chat_state("room1")["silentUntil"], 0.0)

        # Commit silence & verify reset_silence clears it
        d_commit_silent = eng.decide("room1", incoming_text="别说话", sender="路人甲", is_group=True)
        eng.commit(d_commit_silent["txId"])
        d_blocked = eng.decide("room1", incoming_text="@Bot 在吗", sender="路人甲", is_group=True, is_mentioned=True)
        self.assertEqual(d_blocked["action"], "silent")
        self.assertEqual(d_blocked["reason"], "auto_quiet_active")
        eng.reset_silence("room1")

        # Heated multi-person debate avoids interrupting
        d_debate = eng.decide(
            "room2",
            incoming_text="我觉得不对",
            sender="路人乙",
            is_group=True,
            is_mentioned=False,
            unique_recent_speakers=4,
            policy={"avoidInterruptingDebate": True},
        )
        self.assertEqual(d_debate["action"], "silent")
        self.assertEqual(d_debate["reason"], "avoid_interrupting_debate")


class ProactiveCareSchedulerTests(unittest.TestCase):
    def test_midnight_wrap_and_deterministic_jitter(self):
        # Local 23:30 and 01:15 should both match "22:00-02:00", while 12:00 should not.
        ts_2330 = datetime(2026, 12, 3, 23, 30, 0).timestamp()
        ts_0115 = datetime(2026, 12, 4, 1, 15, 0).timestamp()
        ts_1200 = datetime(2026, 12, 4, 12, 0, 0).timestamp()
        self.assertTrue(ProactiveCareScheduler.in_windows(["22:00-02:00"], now=ts_2330))
        self.assertTrue(ProactiveCareScheduler.in_windows(["22:00-02:00"], now=ts_0115))
        self.assertFalse(ProactiveCareScheduler.in_windows(["22:00-02:00"], now=ts_1200))

        # Deterministic hash jitter does not flap across repeated boundary queries
        j1 = ProactiveCareScheduler.deterministic_jitter_seconds("alice", 1000.0, 25)
        j2 = ProactiveCareScheduler.deterministic_jitter_seconds("alice", 1000.0, 25)
        self.assertEqual(j1, j2)
        self.assertLessEqual(abs(j1), 25 * 60)

        care = {
            "enabled": True,
            "windows": ["22:00-02:00"],
            "everyMinutes": 120,
            "jitterMinutes": 20,
            "maxPerDay": 2,
            "quietAfterMinutes": 60,
        }
        # Recent user activity defers care
        res_quiet = ProactiveCareScheduler.check(
            care,
            target="alice",
            last_sent_ts=ts_2330 - 5 * 3600,
            last_activity_ts=ts_2330 - 600,
            sent_today=0,
            now=ts_2330,
        )
        self.assertFalse(res_quiet["shouldSend"])
        self.assertEqual(res_quiet["reason"], "recent_activity_quiet_wait")

        res_ok = ProactiveCareScheduler.check(
            care,
            target="alice",
            last_sent_ts=ts_2330 - 5 * 3600,
            last_activity_ts=ts_2330 - 7200,
            sent_today=0,
            now=ts_2330,
        )
        self.assertTrue(res_ok["shouldSend"])
        opener = ProactiveCareScheduler.generate_opener("alice", mood="happy", now=ts_2330)
        self.assertTrue(bool(opener))


class StickerMoodMatcherTests(unittest.TestCase):
    def test_scan_select_cooldown_and_empty_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_matcher = StickerMoodMatcher(root / "missing")
            self.assertEqual(empty_matcher.inventory()["total"], 0)
            self.assertIsNone(empty_matcher.select("happy"))

            (root / "开心").mkdir()
            (root / "傲娇").mkdir()
            (root / "炸毛").mkdir()
            (root / "抱抱").mkdir()
            (root / "开心" / "a.png").write_bytes(b"png")
            (root / "开心" / "b.webp").write_bytes(b"webp")
            (root / "傲娇" / "c.gif").write_bytes(b"gif")
            (root / "炸毛" / "d.jpg").write_bytes(b"jpg")
            (root / "抱抱" / "e.jpeg").write_bytes(b"jpeg")
            (root / "manifest.json").write_text("{}", encoding="utf-8")

            clock = {"t": 500.0}
            matcher = StickerMoodMatcher(root, now_fn=lambda: clock["t"])
            inv = matcher.inventory()
            self.assertEqual(inv["total"], 5)
            self.assertEqual(inv["byMood"], {"happy": 2, "tsundere": 1, "angry": 1, "empathy": 1})

            first = matcher.select("happy", chat_id="c1", cooldown_seconds=120.0)
            self.assertIsNotNone(first)
            self.assertEqual(first["filename"], "a.png")
            # Within cooldown -> suppressed
            self.assertIsNone(matcher.select("happy", chat_id="c1", cooldown_seconds=120.0))
            clock["t"] += 121.0
            second = matcher.select("happy", chat_id="c1", cooldown_seconds=120.0)
            self.assertIsNotNone(second)
            self.assertEqual(second["filename"], "b.webp")


class HumanizerStudioStoreTests(unittest.TestCase):
    def test_persistence_preset_switch_and_non_mutating_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stickers = root / "stickers"
            (stickers / "傲娇").mkdir(parents=True)
            (stickers / "傲娇" / "tsun.png").write_bytes(b"png")
            store_path = root / "humanizer_studio.json"

            store = HumanizerStudioStore(store_path, stickers_dir=stickers)
            state = store.get_state()
            self.assertTrue(state["ok"])
            self.assertEqual(state["settings"]["presetId"], "jingjing-sharp")
            self.assertEqual(state["stickers"]["byMood"]["tsundere"], 1)

            updated = store.update_settings({"applyPreset": "calm-founder", "care": {"enabled": True, "maxPerDay": 3}})
            self.assertEqual(updated["settings"]["presetId"], "calm-founder")
            self.assertEqual(updated["settings"]["emojiLevel"], "off")
            self.assertFalse(updated["settings"]["roastMode"])
            self.assertTrue(updated["settings"]["care"]["enabled"])
            self.assertEqual(updated["settings"]["care"]["maxPerDay"], 3)

            # Reload from disk to verify atomic persistence
            reloaded = HumanizerStudioStore(store_path, stickers_dir=stickers)
            self.assertEqual(reloaded.get_settings()["presetId"], "calm-founder")
            self.assertEqual(reloaded.get_settings()["care"]["maxPerDay"], 3)

            # Preview does not mutate live groupStates even when incoming_text has quiet cmd
            preview = reloaded.preview_reply(
                incoming_text="闭嘴，先别说话",
                draft_reply="好的。我先安静一下。",
                target="群聊测试",
                is_group=True,
                is_owner=False,
            )
            self.assertTrue(preview["ok"])
            self.assertEqual(preview["groupDecision"]["action"], "silent")
            self.assertEqual(preview["groupDecision"]["reason"], "explicit_quiet_command")
            self.assertEqual(reloaded.get_state()["groupStates"], {})
            self.assertGreaterEqual(len(preview["bubbles"]), 1)
            self.assertIn("冷静老板", preview["promptPreview"])


def _offline_http_requester(method, url, **kwargs):
    raise ConnectionRefusedError("offline in unit tests")


class HumanizerBackendIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        stickers = self.root / "stickers"
        (stickers / "开心").mkdir(parents=True)
        (stickers / "傲娇").mkdir(parents=True)
        (stickers / "开心" / "joy.png").write_bytes(b"png-happy")
        (stickers / "傲娇" / "tsun.png").write_bytes(b"png-tsundere")

        from wechat_control.auth_gate import ALL_CAPABILITIES
        from wechat_control.engine import WeChatControlEngine

        self._env_patch = patch.dict("os.environ", {"WECHAT_STICKERS_DIR": str(stickers)})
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
        )
        self.engine.auth_grant(ALL_CAPABILITIES, authorized_by="humanizer-test")

    def test_knowledge_kf_engine_injects_prompt_and_enriches_reply(self) -> None:
        captured_prompts = []

        class FakeHub:
            def is_llm_enabled(self) -> bool:
                return True

            def generate_chat_reply(self, messages, **_kwargs):
                captured_prompts.append(messages)
                return {
                    "ok": True,
                    "replyText": "行吧先帮你看一眼。把日志贴出来我定位！",
                    "modelId": "fake-model",
                    "providerId": "fake-provider",
                    "latencyMs": 12,
                }

        res = self.engine.personas.generate_smart_reply(
            "测试好友",
            "代码又报错了怎么办？",
            knowledge_store=self.engine.knowledge,
            model_hub=FakeHub(),
            use_llm=True,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["replyText"])
        self.assertIn("basis", res)
        self.assertEqual(len(captured_prompts), 1)
        sys_msg = captured_prompts[0][0]["content"]
        self.assertIn("刀子嘴豆腐心", sys_msg)
        self.assertIn("严禁编造事实", sys_msg)
        self.assertIsInstance(res.get("bubbles"), list)
        self.assertGreaterEqual(len(res["bubbles"]), 1)
        self.assertIsInstance(res.get("expressionSettings"), dict)
        self.assertEqual(res["expressionSettings"]["presetId"], "jingjing-sharp")

    def test_engine_send_humanized_bubbles_and_sticker(self) -> None:
        sent_texts = []
        sent_images = []

        def fake_send_text(target, text, **kwargs):
            sent_texts.append((target, text, kwargs.get("dry_run"), kwargs.get("confirm_send")))
            return {"ok": True, "status": "dry_run" if kwargs.get("dry_run") else "sent"}

        def fake_send_image(target, img_path, **kwargs):
            sent_images.append((target, img_path, kwargs.get("dry_run"), kwargs.get("confirm_send")))
            return {"ok": True, "status": "dry_run" if kwargs.get("dry_run") else "sent"}

        with patch.object(self.engine, "send_text", side_effect=fake_send_text), patch.object(
            self.engine, "send_image", side_effect=fake_send_image
        ):
            out = self.engine.send_humanized_bubbles(
                "测试好友",
                "第一条先对齐。第二条补个链接！",
                dry_run=True,
                confirm_send=False,
                mood="happy",
                send_sticker=True,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "dry_run")
        self.assertEqual(out["sentCount"], 2)
        self.assertEqual(len(sent_texts), 2)
        self.assertEqual(len(sent_images), 1)
        self.assertEqual(out["sticker"]["mood"], "happy")

        # Stops immediately on first bubble failure
        with patch.object(
            self.engine,
            "send_text",
            side_effect=[{"ok": True}, {"ok": False, "status": "blocked_account_guard", "error": "guard"}],
        ):
            fail_out = self.engine.send_humanized_bubbles(
                "测试好友",
                [{"text": "first", "delayMs": 0}, {"text": "second", "delayMs": 0}, {"text": "third", "delayMs": 0}],
                dry_run=True,
            )
        self.assertFalse(fail_out["ok"])
        self.assertEqual(fail_out["status"], "blocked_account_guard")
        self.assertEqual(fail_out["sentCount"], 1)

    def test_http_endpoints_and_security_gate(self) -> None:
        from wechat_control.mcp_server import create_http_server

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

        # GET /api/humanizer-studio
        st_get, doc_get = req("GET", "/api/humanizer-studio")
        self.assertEqual(st_get, 200)
        self.assertTrue(doc_get["ok"])
        self.assertEqual(doc_get["settings"]["presetId"], "jingjing-sharp")
        self.assertEqual(doc_get["stickers"]["total"], 2)

        # POST /api/humanizer-studio
        st_post, doc_post = req(
            "POST",
            "/api/humanizer-studio",
            {"applyPreset": "playful-geek", "maxBubbles": 2},
        )
        self.assertEqual(st_post, 200)
        self.assertEqual(doc_post["settings"]["presetId"], "playful-geek")
        self.assertEqual(doc_post["settings"]["maxBubbles"], 2)
        self.assertEqual(self.engine.get_humanizer_studio()["settings"]["presetId"], "playful-geek")

        # POST /api/humanizer-preview
        st_prev, doc_prev = req(
            "POST",
            "/api/humanizer-preview",
            {
                "incomingText": "今天又崩溃了太烦了！",
                "target": "测试好友",
                "isGroup": False,
            },
        )
        self.assertEqual(st_prev, 200)
        self.assertTrue(doc_prev["ok"])
        self.assertGreaterEqual(len(doc_prev["bubbles"]), 1)
        self.assertIn("promptPreview", doc_prev)
        self.assertIn("groupDecision", doc_prev)
        self.assertIn("careCheck", doc_prev)

        # Security gate rejections on forged Host / Origin
        for method, path, payload in (
            ("GET", "/api/humanizer-studio", None),
            ("POST", "/api/humanizer-studio", {"roastMode": False}),
            ("POST", "/api/humanizer-preview", {"incomingText": "hi"}),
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


if __name__ == "__main__":
    unittest.main()
