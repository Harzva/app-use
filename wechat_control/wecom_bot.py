"""Connect WeChatBot's reply engine to the official WeCom AI Bot channel."""

from __future__ import annotations

import asyncio
import getpass
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .auth_gate import StudioAuthGate, StudioPluginUnauthorizedError
from .knowledge_kf_engine import PersonaSwitchEngine, WeChatKnowledgeStore
from .magpie_provider_hub import MagpieProviderHub


RUNTIME_ROOT = Path.home() / "Library" / "Application Support" / "WeChatBot"
DEFAULT_CREDENTIALS_FILE = RUNTIME_ROOT / "config" / "wecom_bot.json"
ACK_TEXT = "我看看。"
FALLBACK_TEXT = "这条暂时没能确认，可以换个问法再试一次。"
# The external CLI enrollment flow published by WecomTeam/wecom-cli.
PAIRING_BASE = "https://work.weixin.qq.com/ai/qc"
PAIRING_SOURCE = "wecom_cli_external"


def _emit(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def add_parser(sub: Any) -> None:
    parser = sub.add_parser("wecom-bot", help="Connect the official WeCom AI Bot over WebSocket.")
    parser.add_argument("--credentials-file", type=Path, default=DEFAULT_CREDENTIALS_FILE)
    commands = parser.add_subparsers(dest="wecom_action", required=True)
    commands.add_parser("configure", help="Save the Bot ID and Secret locally, without echoing them.")
    pair = commands.add_parser("pair", help="Create a WeCom bot by scanning the official authorization page.")
    pair.add_argument("--no-browser", action="store_true", help="Show the authorization URL in the terminal.")
    commands.add_parser("status", help="Check local credentials and SDK availability.")
    listen = commands.add_parser("listen", help="Receive group callbacks and reply in authorized chats.")
    listen.add_argument("--observe", action="store_true", help="Report group IDs without replying.")
    listen.add_argument("--match-text", default="", help="In observe mode, report only text containing this marker.")
    listen.add_argument("--chat-id", action="append", default=[], help="Exact allowed group ID, repeatable.")
    listen.add_argument("--bot-name", default="", help="Remove this exact @ name from a leading mention.")
    listen.add_argument("--persona", default="wecom-kf-pro", help="Existing WeChatBot persona ID.")
    listen.add_argument("--use-llm", action="store_true", help="Use the configured model for group replies.")


def _credentials(path: Path) -> tuple[str, str]:
    bot_id, secret = (os.environ.get(key, "").strip() for key in ("WECOM_BOT_ID", "WECOM_BOT_SECRET"))
    if bot_id or secret:
        return bot_id, secret
    try:
        with path.expanduser().open(encoding="utf-8") as file:
            config = json.load(file)
        if isinstance(config, dict):
            return str(config.get("bot_id") or "").strip(), str(config.get("secret") or "").strip()
    except FileNotFoundError:
        pass
    return "", ""


def _save_credentials(path: Path, bot_id: str, secret: str, *, replace: bool = True) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump({"bot_id": bot_id, "secret": secret}, file)
            file.flush()
            if replace:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _pairing_request(endpoint: str, **params: str) -> Dict[str, Any]:
    url = f"{PAIRING_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=8) as response:
        body = json.load(response)
    if not isinstance(body, dict) or body.get("errcode") not in (None, 0):
        raise ValueError("Invalid or unsuccessful WeCom pairing response")
    data = body.get("data")
    if endpoint == "query_result" and data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid WeCom pairing session data")
    return data


def _pair_credentials(path: Path, *, open_browser: bool) -> int:
    if path.exists() or any(_credentials(path)):
        _emit("pairing_credentials_already_present")
        return 1

    platform = {"darwin": "1", "win32": "2", "linux": "3"}.get(sys.platform, "0")
    session = _pairing_request("generate", source=PAIRING_SOURCE, plat=platform)
    scode = session.get("scode")
    if not isinstance(scode, str) or not scode.strip():
        raise ValueError("WeCom did not supply a pairing session code")
    params = urllib.parse.urlencode({"source": PAIRING_SOURCE, "scode": scode})
    page = f"{PAIRING_BASE}/gen?{params}"
    expires = time.monotonic() + 300
    if open_browser and webbrowser.open(page, new=2):
        _emit("pairing_browser_opened", expiresInSeconds=300)
    else:
        _emit("pairing_ready", url=page, expiresInSeconds=300)

    while time.monotonic() < expires:
        result = _pairing_request("query_result", scode=scode)
        if result.get("status") == "success":
            info = result.get("bot_info")
            if not isinstance(info, dict):
                raise ValueError("WeCom did not return credentials for the authorized bot")
            bot_id, secret = info.get("botid"), info.get("secret")
            if not all(isinstance(value, str) and value.strip() for value in (bot_id, secret)):
                raise ValueError("WeCom did not return credentials for the authorized bot")
            _save_credentials(path, bot_id.strip(), secret.strip(), replace=False)
            _emit("credentials_saved", path=str(path))
            return 0
        if result.get("status") in {"cancel", "cancelled", "expired", "fail", "failed"}:
            _emit("pairing_ended", status=result["status"])
            return 1
        time.sleep(3)
    _emit("pairing_timeout")
    return 1


@dataclass(frozen=True)
class GroupMessage:
    chat_id: str
    sender_id: str
    message_id: str
    text: str

    @classmethod
    def from_callback(cls, frame: Dict[str, Any], bot_id: str, bot_name: str) -> Optional[GroupMessage]:
        body = frame.get("body")
        headers = frame.get("headers")
        if not isinstance(body, dict) or not isinstance(headers, dict) or not headers.get("req_id"):
            return None
        if frame.get("cmd") != "aibot_msg_callback" or body.get("chattype") != "group":
            return None
        text = body.get("text")
        sender = body.get("from")
        if body.get("msgtype") != "text" or not isinstance(text, dict) or not isinstance(sender, dict):
            return None
        chat_id, sender_id, message_id, content = (
            body.get("chatid"), sender.get("userid"), body.get("msgid"), text.get("content"),
        )
        if not all(isinstance(value, str) and value.strip() for value in (chat_id, sender_id, message_id, content)):
            return None
        if sender_id == bot_id or body.get("aibotid") not in (None, bot_id):
            return None
        content = content.strip()
        if bot_name:
            content = re.sub(r"^[@＠]" + re.escape(bot_name) + r"(?=$|[\s:：,，])[\s:：,，]*", "", content)
        if not content.strip():
            return None
        return cls(chat_id, sender_id, message_id, content[:3000])


class WeComReplyService:
    """Use the callback's destination and keep follow-ups scoped to a sender in that group."""

    def __init__(
        self,
        *,
        bot_id: str,
        bot_name: str,
        allowed_chats: frozenset[str],
        render: Optional[Callable[[GroupMessage, list[str], str], str]],
        authorize: Callable[[], Any],
        observe_marker: str = "",
        emit: Callable[..., None] = _emit,
    ) -> None:
        self.bot_id = bot_id
        self.bot_name = bot_name.strip()
        self.allowed_chats = allowed_chats
        self.render = render
        self.authorize = authorize
        self.observe_marker = observe_marker
        self.emit = emit
        self.seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.contexts: OrderedDict[tuple[str, str], tuple[float, deque[tuple[str, str]]]] = OrderedDict()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wecom-reply") if render else None
        self.reply_lock: Optional[asyncio.Lock] = None
        self.active = 0

    def close(self) -> None:
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)

    async def handle_message(self, client: Any, frame: Dict[str, Any]) -> None:
        message = GroupMessage.from_callback(frame, self.bot_id, self.bot_name)
        if message is None:
            return
        key = (message.chat_id, message.message_id)
        if key in self.seen:
            self.emit("duplicate_ignored")
            return
        self.seen[key] = None
        if len(self.seen) > 4096:
            self.seen.popitem(last=False)

        if (self.allowed_chats or self.render is not None) and message.chat_id not in self.allowed_chats:
            self.emit("group_not_allowed")
            return
        if self.render is None:
            if not self.observe_marker or self.observe_marker in message.text:
                self.emit("group_message_observed", chatId=message.chat_id)
            return
        if self.active >= 8:
            self.emit("reply_queue_full")
            return
        self.active += 1
        try:
            await self._reply(client, frame, message)
        except StudioPluginUnauthorizedError:
            self.emit("reply_not_authorized")
        except Exception as exc:
            self.emit("reply_failed", errorType=type(exc).__name__)
        finally:
            self.active -= 1

    async def _reply(self, client: Any, frame: Dict[str, Any], message: GroupMessage) -> None:
        self.authorize()
        stream_id = "stream_" + uuid.uuid4().hex
        # WeCom expects the first reply within five seconds. Close the same stream after generating.
        if self.reply_lock is None:
            self.reply_lock = asyncio.Lock()
        initial = asyncio.create_task(client.reply_stream(frame, stream_id, ACK_TEXT, False))
        try:
            async with self.reply_lock:
                await initial
                await self._finish_reply(client, frame, stream_id, message)
        finally:
            if not initial.done():
                initial.cancel()
            await asyncio.gather(initial, return_exceptions=True)

    async def _finish_reply(
        self, client: Any, frame: Dict[str, Any], stream_id: str, message: GroupMessage,
    ) -> None:
        self.authorize()
        scope = (message.chat_id, message.sender_id)
        last_seen, turns = self.contexts.get(scope, (0.0, deque(maxlen=4)))
        if time.monotonic() - last_seen > 15 * 60:
            turns = deque(maxlen=4)
        recent = [line for question, answer in turns for line in (f"群友：{question}", f"助手：{answer}")]
        topic = turns[-1][0] if turns else ""
        try:
            loop = asyncio.get_running_loop()
            result = await asyncio.wait_for(
                loop.run_in_executor(self.executor, self.render, message, recent, topic), timeout=25,
            )
        except Exception as exc:
            self.emit("generation_failed", errorType=type(exc).__name__)
            result = ""
        reply = str(result or "").strip()
        # Prevent reply content from being interpreted as a WeCom mention directive.
        reply = re.sub(r"<@([^>\r\n]+)>", r"＠\1", reply)[:1500]
        self.authorize()
        await client.reply_stream(frame, stream_id, reply or FALLBACK_TEXT, True)
        self.emit("reply_acknowledged", chatId=message.chat_id, usedFallback=not bool(reply))
        if reply:
            turns.append((message.text, reply))
            self.contexts[scope] = (time.monotonic(), turns)
            self.contexts.move_to_end(scope)
            if len(self.contexts) > 128:
                self.contexts.popitem(last=False)


class _QuietSDKLogger:
    """The SDK's default debug logger includes the raw bodies of received messages."""

    def debug(self, _message: str, *_args: object) -> None:
        pass

    info = warn = error = debug


def _make_renderer(persona: str, use_llm: bool) -> Callable[[GroupMessage, list[str], str], str]:
    config = RUNTIME_ROOT / "config"
    kb_path = Path(os.environ.get("WECHAT_PLUGIN_KB_DB") or config / "wechat_knowledge.sqlite")
    persona_path = Path(os.environ.get("WECHAT_PLUGIN_PERSONAS_FILE") or config / "personas.json")
    model_path = Path(os.environ.get("WECHAT_PLUGIN_MODELS_CONFIG") or config / "model_providers.json")
    knowledge = WeChatKnowledgeStore(kb_path, auto_seed=False)
    model_hub = MagpieProviderHub(plugin_root=RUNTIME_ROOT, config_path=model_path) if use_llm else None
    personas = PersonaSwitchEngine(
        persona_path, model_hub=model_hub, affect_state_file=RUNTIME_ROOT / "logs" / "wecom_affect_state.json",
    )

    def render(message: GroupMessage, recent: list[str], topic: str) -> str:
        result = personas.generate_smart_reply(
            f"wecom:{message.chat_id}",
            message.text,
            knowledge_store=knowledge,
            binding={"role": "group"},
            persona_override=persona,
            recent_messages=recent,
            memory_context={"isGroupChat": True, "groupSpeaker": message.sender_id, "groupSpeakerTopic": topic},
            use_llm=use_llm,
        )
        if result.get("needsHumanReview"):
            return ""
        return str(result.get("replyText") or "")

    return render


async def _listen(bot_id: str, secret: str, service: WeComReplyService) -> int:
    from aibot import WSClient, WSClientOptions

    client = WSClient(WSClientOptions(bot_id=bot_id, secret=secret, logger=_QuietSDKLogger()))
    ready = asyncio.Event()
    stop = asyncio.Event()
    authenticated = False

    @client.on("authenticated")
    def on_auth() -> None:
        nonlocal authenticated
        authenticated = True
        ready.set()
        _emit("connected", observeOnly=service.render is None)

    @client.on("disconnected")
    def on_disconnect(_reason: str) -> None:
        nonlocal authenticated
        authenticated = False
        _emit("disconnected")

    @client.on("reconnecting")
    def on_reconnect(attempt: int) -> None:
        _emit("reconnecting", attempt=attempt)

    @client.on("error")
    def on_error(error: Exception) -> None:
        message = str(error).casefold()
        if message.startswith("authentication failed") or "max reconnect attempts" in message:
            _emit("connection_failed", authenticationRejected=message.startswith("authentication failed"))
            stop.set()
            ready.set()
        else:
            _emit("transport_error", errorType=type(error).__name__)

    @client.on("message.text")
    async def on_text(frame: Dict[str, Any]) -> None:
        if authenticated:
            await service.handle_message(client, frame)

    async def connect() -> None:
        await client.connect()
        await ready.wait()

    try:
        await asyncio.wait_for(connect(), timeout=30)
        if not authenticated and stop.is_set():
            return 1
        await stop.wait()
        return 1
    except asyncio.TimeoutError:
        _emit("connection_timeout")
        return 1
    finally:
        client.disconnect()
        service.close()


def run_command(args: Any) -> int:
    path = args.credentials_file.expanduser()
    try:
        if args.wecom_action == "pair":
            return _pair_credentials(path, open_browser=not args.no_browser)
        if args.wecom_action == "configure":
            bot_id = getpass.getpass("WeCom Bot ID: ").strip()
            secret = getpass.getpass("WeCom Secret: ").strip()
            if not bot_id or not secret:
                _emit("credentials_required")
                return 1
            _save_credentials(path, bot_id, secret)
            _emit("credentials_saved", path=str(path))
            return 0

        bot_id, secret = _credentials(path)
        sdk_available = importlib.util.find_spec("aibot") is not None
        if args.wecom_action == "status":
            _emit("local_configuration", credentialsPresent=bool(bot_id and secret), sdkAvailable=sdk_available)
            return 0
        if not bot_id or not secret:
            _emit("credentials_required")
            return 1
        if not sdk_available:
            _emit("sdk_required", install="python3 -m pip install '.[wecom]'")
            return 1
        allowed_chats = frozenset(chat.strip() for chat in args.chat_id if chat.strip())
        if args.match_text and not args.observe:
            _emit("observe_mode_required_for_match_text")
            return 1
        if not args.observe and not allowed_chats:
            _emit("chat_allowlist_required")
            return 1
        auth_file = Path(os.environ.get("WECHAT_PLUGIN_AUTH_FILE") or RUNTIME_ROOT / "config" / "studio_auth.json")
        gate = StudioAuthGate(auth_file)

        def authorize() -> None:
            gate.require_capability("send_text_live")

        render = None
        if not args.observe:
            authorize()
            render = _make_renderer(args.persona, args.use_llm)
        service = WeComReplyService(
            bot_id=bot_id, bot_name=args.bot_name, allowed_chats=allowed_chats, render=render, authorize=authorize,
            observe_marker=args.match_text.strip(),
        )
        return asyncio.run(_listen(bot_id, secret, service))
    except KeyboardInterrupt:
        return 0
    except (EOFError, ImportError, ValueError, OSError, StudioPluginUnauthorizedError) as exc:
        _emit("setup_failed", errorType=type(exc).__name__)
        return 1
