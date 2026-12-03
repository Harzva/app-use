import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wechat_control.auth_gate import StudioPluginUnauthorizedError
from wechat_control.wecom_bot import (
    FALLBACK_TEXT,
    WeComReplyService,
    _credentials,
    _pair_credentials,
    _save_credentials,
)


def callback(chat_id, sender_id, message_id, content="@小助手 你好"):
    return {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": message_id},
        "body": {
            "aibotid": "robot",
            "chattype": "group",
            "chatid": chat_id,
            "msgid": message_id,
            "msgtype": "text",
            "from": {"userid": sender_id},
            "text": {"content": content},
        },
    }


class WeComReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.rendered = []
        self.client = AsyncMock()
        self.client.reply_stream.return_value = {"errcode": 0}

    def service(self, *, observe=False, authorize=lambda: None, allowed_chats=None, observe_marker=""):
        def render(message, recent, topic):
            self.rendered.append((message.text, recent, topic))
            return "请参考说明 <@all>"

        service = WeComReplyService(
            bot_id="robot",
            bot_name="小助手",
            allowed_chats=frozenset({"test-group", "other-test-group"} if allowed_chats is None else allowed_chats),
            render=None if observe else render,
            authorize=authorize,
            observe_marker=observe_marker,
            emit=lambda event, **fields: self.events.append((event, fields)),
        )
        self.addCleanup(service.close)
        return service

    async def test_callback_dedup_and_group_scope(self):
        service = self.service()
        allowed = callback("test-group", "user1", "m1")
        wrong_bot = callback("test-group", "user1", "m3")
        wrong_bot["body"]["aibotid"] = "another-bot"
        for frame in (allowed, allowed, wrong_bot, callback("unlisted", "user1", "m2")):
            await service.handle_message(self.client, frame)

        self.assertEqual([entry[0] for entry in self.rendered], ["你好"])
        self.assertEqual(self.client.reply_stream.await_count, 2)
        initial, final = self.client.reply_stream.await_args_list
        self.assertIs(initial.args[0], allowed)
        self.assertEqual(initial.args[1], final.args[1])
        self.assertFalse(initial.args[3])
        self.assertTrue(final.args[3])
        self.assertNotIn("<@all>", final.args[2])

    async def test_concurrent_followups_and_isolation(self):
        service = self.service()

        async def out_of_order_ack(frame, stream_id, content, finish):
            if frame["headers"]["req_id"] == "m1" and not finish:
                await asyncio.sleep(0.01)
            return {"errcode": 0}

        self.client.reply_stream.side_effect = out_of_order_ack
        await asyncio.gather(
            service.handle_message(self.client, callback("test-group", "user1", "m1", "有部署说明吗")),
            service.handle_message(self.client, callback("test-group", "user1", "m2", "那怎么用")),
        )
        await service.handle_message(self.client, callback("test-group", "user2", "m3", "那怎么用"))
        await service.handle_message(self.client, callback("other-test-group", "user1", "m4", "那怎么用"))

        self.assertEqual(self.rendered[1][2], "有部署说明吗")
        self.assertTrue(self.rendered[1][1])
        self.assertEqual([record[1:] for record in self.rendered[2:]], [([], ""), ([], "")])

    async def test_observe_reports_group_without_sending(self):
        service = self.service(observe=True, allowed_chats=set())
        await service.handle_message(self.client, callback("unlisted", "user", "m1", "private content"))
        self.assertEqual(self.events, [("group_message_observed", {"chatId": "unlisted"})])
        self.client.reply_stream.assert_not_called()

    async def test_observe_respects_an_explicit_group_filter(self):
        service = self.service(observe=True)
        await service.handle_message(self.client, callback("unlisted", "user", "m1"))
        self.assertEqual(self.events, [("group_not_allowed", {})])
        self.client.reply_stream.assert_not_called()

    async def test_observe_marker_identifies_the_test_group(self):
        service = self.service(observe=True, allowed_chats=set(), observe_marker="连通测试123")
        await service.handle_message(self.client, callback("other", "user", "m1", "你好"))
        await service.handle_message(self.client, callback("expected", "user", "m2", "@小助手 连通测试123"))
        self.assertEqual(self.events, [("group_message_observed", {"chatId": "expected"})])
        self.client.reply_stream.assert_not_called()

    async def test_authorization_is_rechecked_before_final_reply(self):
        checks = iter([True, True, False])

        def authorize():
            if not next(checks):
                raise StudioPluginUnauthorizedError("revoked")

        service = self.service(authorize=authorize)
        await service.handle_message(self.client, callback("test-group", "user", "m1"))
        self.assertEqual(self.client.reply_stream.await_count, 1)
        self.assertIn(("reply_not_authorized", {}), self.events)

    async def test_generation_error_finishes_with_fallback(self):
        service = self.service()

        def raise_error(*args):
            raise RuntimeError("generation error")

        service.render = raise_error
        await service.handle_message(self.client, callback("test-group", "user", "m1"))
        self.assertEqual(self.client.reply_stream.await_args.args[2:], (FALLBACK_TEXT, True))
        self.assertFalse(service.contexts)

    def test_local_credentials_are_private_and_environment_takes_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            with patch.dict("os.environ", {"WECOM_BOT_ID": "", "WECOM_BOT_SECRET": ""}):
                _save_credentials(path, "local-id", "local-secret")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(_credentials(path), ("local-id", "local-secret"))
            with patch.dict("os.environ", {"WECOM_BOT_ID": "env-id", "WECOM_BOT_SECRET": "env-secret"}):
                self.assertEqual(_credentials(path), ("env-id", "env-secret"))

    def test_pairing_stores_only_the_authorized_credentials(self):
        states = [
            {"scode": "fixture-session"},
            {},
            {"status": "success", "bot_info": {"botid": "paired-id", "secret": "paired-secret"}},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            with patch.dict("os.environ", {"WECOM_BOT_ID": "", "WECOM_BOT_SECRET": ""}), \
                    patch("wechat_control.wecom_bot._pairing_request", side_effect=states), \
                    patch("wechat_control.wecom_bot.webbrowser.open", return_value=True) as browser, \
                    patch("wechat_control.wecom_bot._emit") as emit, \
                    patch("wechat_control.wecom_bot.time.sleep"):
                self.assertEqual(_pair_credentials(path, open_browser=True), 0)
                self.assertEqual(_credentials(path), ("paired-id", "paired-secret"))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertTrue(browser.call_args.args[0].startswith("https://work.weixin.qq.com/ai/qc/gen?"))
                self.assertNotIn("paired-secret", str(emit.call_args_list))
                self.assertEqual(_pair_credentials(path, open_browser=True), 1)

    def test_pairing_cannot_replace_a_credential_written_concurrently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            _save_credentials(path, "first-id", "first-secret")
            with self.assertRaises(FileExistsError):
                _save_credentials(path, "other-id", "other-secret", replace=False)
