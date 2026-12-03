"""WhaleGirl-grade '活人感' (human-like expression, rhythm & social awareness) studio.

Pure Python (stdlib + ``.io_utils.atomic_write_json``) with zero circular dependencies.
Provides:
  - ``HUMANIZER_PRESETS`` (5 curated persona presets)
  - ``build_expression_prompt_block`` (decoupled roast/extend/opinion/emoji/slang switches)
  - ``split_wechat_bubbles`` (URL/code/version-safe 1..4 bubble splitting + typing cadence)
  - ``GroupReplyDecisionEngine`` (transactional draft/decide/commit/rollback state machine)
  - ``ProactiveCareScheduler`` (multi-window incl. midnight wrap + deterministic hash jitter)
  - ``StickerMoodMatcher`` (scans runtime stickers dir by mood with cooldown)
  - ``HumanizerStudioStore`` (atomic persistence + live sandbox preview)
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .io_utils import atomic_write_json

ALLOWED_EMOJI_LEVELS: Tuple[str, ...] = ("off", "low", "normal", "high")
STICKER_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
STICKER_MOOD_DIRS: Dict[str, str] = {
    "开心": "happy",
    "happy": "happy",
    "傲娇": "tsundere",
    "tsundere": "tsundere",
    "炸毛": "angry",
    "angry": "angry",
    "抱抱": "empathy",
    "empathy": "empathy",
}
ORDERED_MOODS: Tuple[str, ...] = ("happy", "tsundere", "angry", "empathy")

HUMANIZER_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "jingjing-sharp",
        "name": "鲸鲸 · 刀子嘴豆腐心",
        "tag": "嘴硬心软 · 先怼后帮",
        "tags": ["毒舌护短", "短句快节奏", "表情包达人"],
        "description": "先轻吐槽一两句再麻利给方案，口语短句分气泡发，有主见不端水。",
        "settings": {
            "presetId": "jingjing-sharp",
            "roastMode": True,
            "proactiveExtend": True,
            "expressOpinions": True,
            "emojiLevel": "normal",
            "bubbleSplitEnabled": True,
            "maxBubbles": 3,
            "bubbleMinDelayMs": 550,
            "bubbleMaxDelayMs": 1400,
            "slangBoost": True,
            "stickerMoodEnabled": True,
            "patReplyEnabled": True,
        },
    },
    {
        "id": "warm-bestie",
        "name": "松弛老友",
        "tag": "自然接梗 · 情绪价值",
        "tags": ["熟人感", "会接话", "不尬聊"],
        "description": "像微信里认识很久的朋友，语气轻松自然，偶尔顺嘴接一句或反问。",
        "settings": {
            "presetId": "warm-bestie",
            "roastMode": False,
            "proactiveExtend": True,
            "expressOpinions": True,
            "emojiLevel": "normal",
            "bubbleSplitEnabled": True,
            "maxBubbles": 3,
            "bubbleMinDelayMs": 600,
            "bubbleMaxDelayMs": 1450,
            "slangBoost": True,
            "stickerMoodEnabled": True,
            "patReplyEnabled": True,
        },
    },
    {
        "id": "calm-founder",
        "name": "冷静老板",
        "tag": "克制干练 · 结论先行",
        "tags": ["零废话", "直接拍板", "无表情"],
        "description": "少表情、少废话、不硬玩梗，关键判断直接给结论，最多两段话收尾。",
        "settings": {
            "presetId": "calm-founder",
            "roastMode": False,
            "proactiveExtend": False,
            "expressOpinions": True,
            "emojiLevel": "off",
            "bubbleSplitEnabled": True,
            "maxBubbles": 2,
            "bubbleMinDelayMs": 500,
            "bubbleMaxDelayMs": 1100,
            "slangBoost": False,
            "stickerMoodEnabled": False,
            "patReplyEnabled": False,
        },
    },
    {
        "id": "playful-geek",
        "name": "极客梗王",
        "tag": "技术吐槽 · 精准补刀",
        "tags": ["代码梗", "一针见血", "低频表情"],
        "description": "带点工程师式冷幽默和轻微吐槽，技术判断犀利，点到为止。",
        "settings": {
            "presetId": "playful-geek",
            "roastMode": True,
            "proactiveExtend": True,
            "expressOpinions": True,
            "emojiLevel": "low",
            "bubbleSplitEnabled": True,
            "maxBubbles": 3,
            "bubbleMinDelayMs": 500,
            "bubbleMaxDelayMs": 1300,
            "slangBoost": True,
            "stickerMoodEnabled": True,
            "patReplyEnabled": True,
        },
    },
    {
        "id": "caring-assistant",
        "name": "贴心管家",
        "tag": "温和周到 · 主动记挂",
        "tags": ["主动关怀", "细心提醒", "温和克制"],
        "description": "不怼人、不抢话，记挂重要事项并主动温和跟进，适合长期客户与日常陪伴。",
        "settings": {
            "presetId": "caring-assistant",
            "roastMode": False,
            "proactiveExtend": True,
            "expressOpinions": False,
            "emojiLevel": "low",
            "bubbleSplitEnabled": True,
            "maxBubbles": 2,
            "bubbleMinDelayMs": 650,
            "bubbleMaxDelayMs": 1400,
            "slangBoost": False,
            "stickerMoodEnabled": True,
            "patReplyEnabled": True,
            "care": {
                "enabled": True,
            },
        },
    },
]

_PRESET_MAP: Dict[str, Dict[str, Any]] = {p["id"]: p for p in HUMANIZER_PRESETS}

_DEFAULT_SLANG_HINTS: Tuple[str, ...] = (
    "行吧 / 离谱 / 有一说一 / 确实 / 懂了 / 稳了",
    "少用书面连接词（如“此外/综上所述/需要注意的是”），直接说人话",
)

_DEFAULT_CARE_OPENERS: Dict[str, Tuple[str, ...]] = {
    "happy": (
        "忙完这阵没？刚顺手把你上次提的事记着呢，进展还顺吧",
        "今天节奏咋样，有空冒泡吱一声",
    ),
    "tsundere": (
        "行吧，顺便问一句——你那边那事搞定没，可别又卡半截",
        "突然想起来你前面说的事，进度还行吧？",
    ),
    "empathy": (
        "这会儿缓过劲没？别一直硬扛着，有需要直接喊我",
        "刚看时间差不多了，提醒你喝口水歇两分钟",
    ),
    "neutral": (
        "忙完手头这一段没？有进展或者需要搭把手的随时说",
        "顺便跟进一下，前面聊的那块现在推进到哪了？",
    ),
}

_PROTECTED_SPAN_RE = re.compile(
    r"```[\s\S]*?```"
    r"|`[^`\n]+`"
    r"|\[[^\]\n]+\]\(https?://[^)\s]+\)"
    r"|https?://[^\s<>\"')]+|www\.[^\s<>\"')]+"
    r"|(?<!\d)\d+(?:\.\d+){1,3}(?!\d)"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
    r"|\[[^\][\s]{1,12}\]"
)
_SENTENCE_BREAK_RE = re.compile(r"([。！？!?；;]+)")
_CLAUSE_BREAK_RE = re.compile(r"([，,、]+)")
_SILENCE_CMD_RE = re.compile(
    r"(?:闭嘴|别说话|先停会儿|停一下|别回了|先别回|先别聊|安静点?|别吵|shut\s*up|be\s*quiet|mute)",
    re.IGNORECASE,
)
_SERIOUS_CMD_RE = re.compile(
    r"(?:严肃点|说正经的|正经聊|别开玩笑|出故障|线上报警|生产事故|紧急故障|serious)",
    re.IGNORECASE,
)
_PAT_EVENT_RE = re.compile(r"(?:拍了拍|\"拍了拍\"|patted)", re.IGNORECASE)
_TIME_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def default_stickers_dir() -> Path:
    """Return runtime stickers directory outside the git repository."""
    env_dir = os.environ.get("WECHAT_STICKERS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "Library" / "Application Support" / "WeChatBot" / "stickers"


def default_humanizer_settings() -> Dict[str, Any]:
    """Return canonical default settings matching the Web Console / MCP schema."""
    return {
        "presetId": "jingjing-sharp",
        "roastMode": True,
        "proactiveExtend": True,
        "expressOpinions": True,
        "emojiLevel": "normal",
        "bubbleSplitEnabled": True,
        "maxBubbles": 3,
        "bubbleMinDelayMs": 550,
        "bubbleMaxDelayMs": 1400,
        "slangBoost": True,
        "stickerMoodEnabled": True,
        "patReplyEnabled": True,
        "care": {
            "enabled": False,
            "windows": ["09:00-12:00", "14:00-23:00"],
            "everyMinutes": 180,
            "jitterMinutes": 25,
            "maxPerDay": 2,
            "quietAfterMinutes": 90,
        },
        "groupPolicy": {
            "autoQuietMinutes": 20,
            "engagedWindowMinutes": 6,
            "avoidInterruptingDebate": True,
        },
    }


def normalize_humanizer_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge partial/legacy settings onto canonical defaults with strict bounds."""
    base = default_humanizer_settings()
    if not isinstance(raw, dict):
        return base

    preset_id = str(raw.get("presetId") or base["presetId"]).strip()
    if preset_id in _PRESET_MAP:
        base["presetId"] = preset_id

    for key in (
        "roastMode",
        "proactiveExtend",
        "expressOpinions",
        "bubbleSplitEnabled",
        "slangBoost",
        "stickerMoodEnabled",
        "patReplyEnabled",
    ):
        if key in raw:
            base[key] = bool(raw[key])

    emoji_level = str(raw.get("emojiLevel") or base["emojiLevel"]).strip().lower()
    if emoji_level in ALLOWED_EMOJI_LEVELS:
        base["emojiLevel"] = emoji_level

    try:
        max_b = int(raw.get("maxBubbles", base["maxBubbles"]))
    except (TypeError, ValueError):
        max_b = base["maxBubbles"]
    base["maxBubbles"] = max(1, min(4, max_b))

    try:
        min_d = int(raw.get("bubbleMinDelayMs", base["bubbleMinDelayMs"]))
    except (TypeError, ValueError):
        min_d = base["bubbleMinDelayMs"]
    try:
        max_d = int(raw.get("bubbleMaxDelayMs", base["bubbleMaxDelayMs"]))
    except (TypeError, ValueError):
        max_d = base["bubbleMaxDelayMs"]
    min_d = max(100, min(5000, min_d))
    max_d = max(min_d, min(8000, max_d))
    base["bubbleMinDelayMs"] = min_d
    base["bubbleMaxDelayMs"] = max_d

    care_raw = raw.get("care")
    if isinstance(care_raw, dict):
        care = base["care"]
        if "enabled" in care_raw:
            care["enabled"] = bool(care_raw["enabled"])
        if "windows" in care_raw:
            raw_win = care_raw["windows"]
            if isinstance(raw_win, str):
                parsed = [w.strip() for w in raw_win.split(",") if w.strip()]
            elif isinstance(raw_win, (list, tuple)):
                parsed = [str(w).strip() for w in raw_win if str(w).strip()]
            else:
                parsed = []
            valid = [w for w in parsed if _TIME_WINDOW_RE.match(w)]
            if valid:
                care["windows"] = valid
        for field_name, lo, hi in (
            ("everyMinutes", 10, 1440),
            ("jitterMinutes", 0, 180),
            ("maxPerDay", 0, 20),
            ("quietAfterMinutes", 0, 1440),
        ):
            if field_name in care_raw:
                try:
                    care[field_name] = max(lo, min(hi, int(care_raw[field_name])))
                except (TypeError, ValueError):
                    pass

    gp_raw = raw.get("groupPolicy")
    if isinstance(gp_raw, dict):
        gp = base["groupPolicy"]
        for field_name, lo, hi in (
            ("autoQuietMinutes", 1, 240),
            ("engagedWindowMinutes", 1, 120),
        ):
            if field_name in gp_raw:
                try:
                    gp[field_name] = max(lo, min(hi, int(gp_raw[field_name])))
                except (TypeError, ValueError):
                    pass
        if "avoidInterruptingDebate" in gp_raw:
            gp["avoidInterruptingDebate"] = bool(gp_raw["avoidInterruptingDebate"])

    return base


def build_expression_prompt_block(
    settings: Optional[Dict[str, Any]],
    *,
    incoming_text: str = "",
    is_group: bool = False,
    is_owner: bool = False,
    slang_lines: Optional[Iterable[str]] = None,
) -> str:
    """Build decoupled WhaleGirl-style expression instructions for LLM prompts."""
    cfg = normalize_humanizer_settings(settings)
    preset = _PRESET_MAP.get(cfg["presetId"], HUMANIZER_PRESETS[0])
    lines: List[str] = [
        f"[活人感表达策略 · {preset['name']}]",
        f"- 基础风格：{preset['description']}",
        "- 微信聊天感：像真人在微信打字，短句为主，禁用 Markdown 标题/项目符号列表/公文腔总结。",
    ]

    if cfg["roastMode"]:
        lines.append(
            "- 刀子嘴豆腐心：允许先轻吐槽一句（如“又卡这儿了？”/“行吧服了你”），再立刻给出靠谱解法；"
            "严禁人身攻击、严禁编造事实或把未执行的步骤说成已完成。"
        )
    else:
        lines.append("- 语气友好：保持平实尊重，不刻意抬杠或冷嘲热讽。")

    if cfg["proactiveExtend"]:
        lines.append("- 主动延展：答完正事后顺嘴多关心一句或补一个可执行下一步，避免一句死聊。")
    else:
        lines.append("- 简洁收尾：把问题说清即可，不额外追问或拉长对话。")

    if cfg["expressOpinions"]:
        lines.append("- 鲜明态度：被问选择或好坏时直接亮明倾向并说明理由，不做两头讨好的端水机器。")
    else:
        lines.append("- 客观中立：多角度列出事实与利弊，把拍板权留给对方。")

    emoji_level = cfg["emojiLevel"]
    if emoji_level == "off":
        lines.append("- 表情控制（off）：禁止使用任何微信 [表情]、Unicode emoji 或颜文字。")
    elif emoji_level == "low":
        lines.append("- 表情控制（low）：整轮最多 1 个克制表情（如 [捂脸] 或 (・_・;)），也可不用。")
    elif emoji_level == "normal":
        lines.append("- 表情控制（normal）：适度使用微信原生 [表情]（如 [旺柴] [捂脸] [破涕为笑]）或颜文字，点缀语气。")
    else:
        lines.append("- 表情控制（high）：表达更生动，可多配合微信 [表情] 与颜文字增强情绪节奏，但勿刷屏。")

    if cfg["slangBoost"]:
        hints = [str(s).strip() for s in (slang_lines or _DEFAULT_SLANG_HINTS) if str(s).strip()]
        if hints:
            lines.append("- 口语与热梗：" + "；".join(hints[:4]) + "。")

    if cfg["patReplyEnabled"] and _PAT_EVENT_RE.search(incoming_text or ""):
        lines.append("- 拍一拍互动：对方刚拍了拍你，用一句俏皮简短的话接住互动。")

    if cfg["bubbleSplitEnabled"]:
        lines.append(
            f"- 节奏拆分：可自然分成 1~{cfg['maxBubbles']} 条短微信气泡发送，单条控制在 1~2 句话以内。"
        )

    if is_group:
        role_hint = "当前说话人是主人，优先响应但同样保持群聊简洁。" if is_owner else "当前为群聊成员，分清对话对象，不抢话、不复读。"
        lines.append(f"- 群聊分寸：{role_hint}")

    return "\n".join(lines)


def _protect_spans(text: str) -> Tuple[str, Dict[str, str]]:
    tokens: Dict[str, str] = {}

    def _repl(match: re.Match[str]) -> str:
        key = f"\x00P{len(tokens)}\x00"
        tokens[key] = match.group(0)
        return key

    return _PROTECTED_SPAN_RE.sub(_repl, text), tokens


def _restore_spans(text: str, tokens: Dict[str, str]) -> str:
    restored = text
    for key, value in tokens.items():
        restored = restored.replace(key, value)
    return restored


def _split_segment_by_pattern(segment: str, pattern: re.Pattern[str]) -> List[str]:
    parts = pattern.split(segment)
    out: List[str] = []
    idx = 0
    while idx < len(parts):
        chunk = parts[idx]
        if idx + 1 < len(parts):
            chunk += parts[idx + 1]
            idx += 2
        else:
            idx += 1
        cleaned = chunk.strip()
        if cleaned:
            out.append(cleaned)
    return out


def split_wechat_bubbles(
    text: str,
    *,
    enabled: bool = True,
    max_bubbles: int = 3,
    min_delay_ms: int = 550,
    max_delay_ms: int = 1400,
) -> List[Dict[str, Any]]:
    """Split text into 1..max_bubbles natural WeChat bubbles without breaking URLs/code/versions."""
    clean = str(text or "").strip()
    if not clean:
        return []
    limit = max(1, min(4, int(max_bubbles or 1)))
    lo_ms = max(0, int(min_delay_ms))
    hi_ms = max(lo_ms, int(max_delay_ms))

    if not enabled or limit == 1:
        return [{"text": clean, "delayMs": 0}]

    masked, tokens = _protect_spans(clean)
    chunks: List[str] = []
    for raw_line in masked.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        sentences = _split_segment_by_pattern(line, _SENTENCE_BREAK_RE)
        chunks.extend(sentences or [line])

    if len(chunks) == 1 and len(_restore_spans(chunks[0], tokens)) > 48:
        clauses = _split_segment_by_pattern(chunks[0], _CLAUSE_BREAK_RE)
        if len(clauses) > 1:
            chunks = clauses

    if not chunks:
        chunks = [masked]

    # Merge tiny orphan fragments (e.g., standalone punctuation or <=3 chars) with neighbor.
    merged: List[str] = []
    for item in chunks:
        restored_item = _restore_spans(item, tokens)
        if merged and len(restored_item) <= 3:
            merged[-1] = f"{merged[-1]} {item}".strip()
        else:
            merged.append(item)

    while len(merged) > limit:
        # Merge the shortest adjacent pair so bubble lengths stay balanced.
        best_idx = 0
        best_len = 10**9
        for i in range(len(merged) - 1):
            pair_len = len(_restore_spans(merged[i], tokens)) + len(_restore_spans(merged[i + 1], tokens))
            if pair_len < best_len:
                best_len = pair_len
                best_idx = i
        merged[best_idx] = f"{merged[best_idx]} {merged[best_idx + 1]}".strip()
        del merged[best_idx + 1]

    bubbles: List[Dict[str, Any]] = []
    for idx, chunk in enumerate(merged):
        final_text = _restore_spans(chunk, tokens).strip()
        if not final_text:
            continue
        if idx == 0:
            delay_ms = 0
        else:
            # Typing cadence proportional to bubble character length within [lo_ms, hi_ms].
            ratio = min(1.0, max(0.0, (len(final_text) - 4) / 36.0))
            delay_ms = int(round(lo_ms + (hi_ms - lo_ms) * ratio))
        bubbles.append({"text": final_text, "delayMs": delay_ms})
    return bubbles


class GroupReplyDecisionEngine:
    """Transactional draft/decide/commit/rollback group reply & silence state machine."""

    def __init__(
        self,
        initial_states: Optional[Dict[str, Dict[str, Any]]] = None,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._now = now_fn
        self._states: Dict[str, Dict[str, Any]] = {}
        self._tx_snapshots: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}
        if isinstance(initial_states, dict):
            for chat_id, st in initial_states.items():
                if isinstance(st, dict):
                    self._states[str(chat_id)] = self._normalize_chat_state(st)

    @staticmethod
    def _normalize_chat_state(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        src = raw if isinstance(raw, dict) else {}
        serious = src.get("seriousByUser")
        return {
            "silentUntil": float(src.get("silentUntil") or 0.0),
            "engagedUntil": float(src.get("engagedUntil") or 0.0),
            "engagedBy": str(src.get("engagedBy") or ""),
            "discussUntil": float(src.get("discussUntil") or 0.0),
            "seriousByUser": dict(serious) if isinstance(serious, dict) else {},
        }

    def get_chat_state(self, chat_id: str) -> Dict[str, Any]:
        key = str(chat_id or "_default")
        if key not in self._states:
            self._states[key] = self._normalize_chat_state()
        return copy.deepcopy(self._states[key])

    def all_states(self) -> Dict[str, Dict[str, Any]]:
        return copy.deepcopy(self._states)

    def reset_silence(self, chat_id: str) -> Dict[str, Any]:
        key = str(chat_id or "_default")
        st = self._states.setdefault(key, self._normalize_chat_state())
        st["silentUntil"] = 0.0
        st["discussUntil"] = 0.0
        return copy.deepcopy(st)

    def draft(self, chat_id: str, *, now: Optional[float] = None) -> Dict[str, Any]:
        key = str(chat_id or "_default")
        ts = float(now if now is not None else self._now())
        tx_id = f"tx_{uuid.uuid4().hex[:12]}"
        prev = copy.deepcopy(self._states[key]) if key in self._states else None
        self._tx_snapshots[tx_id] = (key, prev)
        if key not in self._states:
            self._states[key] = self._normalize_chat_state()
        return {"txId": tx_id, "chatId": key, "draftedAt": ts, "state": copy.deepcopy(self._states[key])}

    def commit(self, tx_id: str) -> bool:
        return self._tx_snapshots.pop(tx_id, None) is not None

    def rollback(self, tx_id: str) -> bool:
        snap = self._tx_snapshots.pop(tx_id, None)
        if snap is None:
            return False
        key, prev = snap
        if prev is None:
            self._states.pop(key, None)
        else:
            self._states[key] = prev
        return True

    def decide(
        self,
        chat_id: str,
        *,
        incoming_text: str = "",
        sender: str = "",
        is_group: bool = True,
        is_mentioned: bool = False,
        is_owner: bool = False,
        unique_recent_speakers: int = 1,
        policy: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
        tx_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = str(chat_id or "_default")
        ts = float(now if now is not None else self._now())
        if not tx_id or tx_id not in self._tx_snapshots:
            tx_id = self.draft(key, now=ts)["txId"]

        gp = normalize_humanizer_settings({"groupPolicy": policy or {}}).get("groupPolicy", {})
        auto_quiet_s = float(gp.get("autoQuietMinutes", 20)) * 60.0
        engaged_s = float(gp.get("engagedWindowMinutes", 6)) * 60.0
        avoid_debate = bool(gp.get("avoidInterruptingDebate", True))

        st = self._states.setdefault(key, self._normalize_chat_state())
        text = str(incoming_text or "").strip()
        speaker = str(sender or "").strip()

        if _SERIOUS_CMD_RE.search(text) and speaker:
            st["seriousByUser"][speaker] = ts + max(300.0, engaged_s)

        if not is_group:
            if _SILENCE_CMD_RE.search(text):
                st["silentUntil"] = ts + auto_quiet_s
                st["engagedUntil"] = 0.0
                return {
                    "action": "silent",
                    "reason": "explicit_quiet_command",
                    "txId": tx_id,
                    "seriousMode": bool(speaker and st["seriousByUser"].get(speaker, 0.0) > ts),
                    "state": copy.deepcopy(st),
                }
            st["engagedUntil"] = ts + engaged_s
            st["engagedBy"] = speaker
            return {
                "action": "reply",
                "reason": "direct_chat",
                "txId": tx_id,
                "seriousMode": bool(speaker and st["seriousByUser"].get(speaker, 0.0) > ts),
                "state": copy.deepcopy(st),
            }

        if _SILENCE_CMD_RE.search(text):
            st["silentUntil"] = ts + auto_quiet_s
            st["engagedUntil"] = 0.0
            return {
                "action": "silent",
                "reason": "explicit_quiet_command",
                "txId": tx_id,
                "seriousMode": False,
                "state": copy.deepcopy(st),
            }

        if st["silentUntil"] > ts:
            return {
                "action": "silent",
                "reason": "auto_quiet_active",
                "txId": tx_id,
                "seriousMode": False,
                "state": copy.deepcopy(st),
            }

        if avoid_debate and int(unique_recent_speakers or 1) >= 3 and not is_mentioned:
            st["discussUntil"] = ts + 300.0
            return {
                "action": "silent",
                "reason": "avoid_interrupting_debate",
                "txId": tx_id,
                "seriousMode": False,
                "state": copy.deepcopy(st),
            }

        if st["discussUntil"] > ts and not is_mentioned:
            return {
                "action": "silent",
                "reason": "debate_cooldown_active",
                "txId": tx_id,
                "seriousMode": False,
                "state": copy.deepcopy(st),
            }

        serious_active = bool(speaker and st["seriousByUser"].get(speaker, 0.0) > ts)
        if is_mentioned or is_owner and (st["engagedUntil"] > ts or is_mentioned):
            st["engagedUntil"] = ts + engaged_s
            if speaker:
                st["engagedBy"] = speaker
            return {
                "action": "reply",
                "reason": "mentioned_in_group" if is_mentioned else "owner_engaged_followup",
                "txId": tx_id,
                "seriousMode": serious_active,
                "state": copy.deepcopy(st),
            }

        if st["engagedUntil"] > ts and (not st["engagedBy"] or not speaker or st["engagedBy"] == speaker):
            st["engagedUntil"] = ts + engaged_s
            return {
                "action": "reply",
                "reason": "engaged_window_active",
                "txId": tx_id,
                "seriousMode": serious_active,
                "state": copy.deepcopy(st),
            }

        return {
            "action": "silent",
            "reason": "not_engaged",
            "txId": tx_id,
            "seriousMode": serious_active,
            "state": copy.deepcopy(st),
        }


class ProactiveCareScheduler:
    """Windowed proactive care scheduler with midnight wrap & deterministic hash jitter."""

    @staticmethod
    def parse_window(spec: str) -> Optional[Tuple[int, int]]:
        m = _TIME_WINDOW_RE.match(str(spec or ""))
        if not m:
            return None
        sh, sm, eh, em = (int(x) for x in m.groups())
        if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
            return None
        return sh * 60 + sm, eh * 60 + em

    @classmethod
    def in_windows(cls, windows: Iterable[str], *, now: Optional[float] = None) -> bool:
        ts = float(now if now is not None else time.time())
        dt = datetime.fromtimestamp(ts)
        cur_min = dt.hour * 60 + dt.minute
        for raw in windows:
            parsed = cls.parse_window(raw)
            if parsed is None:
                continue
            start_min, end_min = parsed
            if start_min == end_min:
                return True
            if start_min < end_min:
                if start_min <= cur_min < end_min:
                    return True
            else:
                # Midnight-wrapping window, e.g. 22:00-02:00
                if cur_min >= start_min or cur_min < end_min:
                    return True
        return False

    @staticmethod
    def deterministic_jitter_seconds(target: str, last_sent_ts: float, jitter_minutes: int) -> int:
        max_jitter_s = max(0, int(jitter_minutes)) * 60
        if max_jitter_s == 0:
            return 0
        seed = f"{str(target or '').strip()}:{int(last_sent_ts)}".encode("utf-8")
        digest = int.from_bytes(hashlib.sha256(seed).digest()[:4], "big")
        span = 2 * max_jitter_s + 1
        return (digest % span) - max_jitter_s

    @classmethod
    def check(
        cls,
        care_settings: Optional[Dict[str, Any]],
        *,
        target: str = "",
        last_sent_ts: float = 0.0,
        last_activity_ts: float = 0.0,
        sent_today: int = 0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now if now is not None else time.time())
        care = normalize_humanizer_settings({"care": care_settings or {}})["care"]
        if not care["enabled"]:
            return {"shouldSend": False, "reason": "care_disabled", "jitterSeconds": 0}
        if int(sent_today) >= int(care["maxPerDay"]):
            return {"shouldSend": False, "reason": "daily_cap_reached", "jitterSeconds": 0}
        if not cls.in_windows(care["windows"], now=ts):
            return {"shouldSend": False, "reason": "outside_care_windows", "jitterSeconds": 0}

        quiet_s = float(care["quietAfterMinutes"]) * 60.0
        if last_activity_ts > 0.0 and (ts - float(last_activity_ts)) < quiet_s:
            return {"shouldSend": False, "reason": "recent_activity_quiet_wait", "jitterSeconds": 0}

        jitter_s = cls.deterministic_jitter_seconds(target, float(last_sent_ts), int(care["jitterMinutes"]))
        required_s = max(60.0, float(care["everyMinutes"]) * 60.0 + float(jitter_s))
        if last_sent_ts > 0.0 and (ts - float(last_sent_ts)) < required_s:
            return {
                "shouldSend": False,
                "reason": "interval_cooldown",
                "jitterSeconds": jitter_s,
                "nextDueInSeconds": round(required_s - (ts - float(last_sent_ts)), 1),
            }
        return {"shouldSend": True, "reason": "window_and_interval_ready", "jitterSeconds": jitter_s}

    @staticmethod
    def generate_opener(target: str = "", *, mood: str = "neutral", now: Optional[float] = None) -> str:
        ts = float(now if now is not None else time.time())
        bucket = _DEFAULT_CARE_OPENERS.get(mood, _DEFAULT_CARE_OPENERS["neutral"])
        idx_seed = f"{target}:{int(ts // 3600)}:{mood}".encode("utf-8")
        idx = hashlib.sha256(idx_seed).digest()[0] % len(bucket)
        return bucket[idx]


class StickerMoodMatcher:
    """Scans local runtime sticker directories by mood and selects with cooldown."""

    def __init__(
        self,
        stickers_dir: Optional[Path | str] = None,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.stickers_dir = Path(stickers_dir).expanduser() if stickers_dir is not None else default_stickers_dir()
        self._now = now_fn
        self._last_sent_at: Dict[str, float] = {}
        self._cursor: Dict[str, int] = {}

    def scan(self) -> Dict[str, List[Path]]:
        by_mood: Dict[str, List[Path]] = {m: [] for m in ORDERED_MOODS}
        if not self.stickers_dir.is_dir():
            return by_mood
        try:
            entries = sorted(self.stickers_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return by_mood
        for child in entries:
            if not child.is_dir():
                continue
            mood = STICKER_MOOD_DIRS.get(child.name.strip().lower()) or STICKER_MOOD_DIRS.get(child.name.strip())
            if not mood:
                continue
            try:
                files = sorted(
                    p for p in child.iterdir()
                    if p.is_file() and p.suffix.lower() in STICKER_EXTENSIONS
                )
            except OSError:
                files = []
            by_mood[mood].extend(files)
        return by_mood

    def inventory(self) -> Dict[str, Any]:
        scanned = self.scan()
        counts = {mood: len(paths) for mood, paths in scanned.items()}
        return {
            "root": str(self.stickers_dir),
            "total": sum(counts.values()),
            "byMood": counts,
        }

    @staticmethod
    def detect_mood(text: str, *, roast_mode: bool = False) -> str:
        t = str(text or "").strip()
        if not t:
            return "neutral"
        if any(k in t for k in ("烦", "气死", "离谱", "崩溃", "抓狂", "炸了", "坑死", "无语")):
            return "angry"
        if any(k in t for k in ("难受", "好累", "熬夜", "生病", "抱抱", "头疼", "压力", "委屈", "加油")):
            return "empathy"
        if any(k in t for k in ("哈哈", "太棒", "搞定", "成了", "开心", "牛", "点赞", "棒棒", "太好了")):
            return "happy"
        if roast_mode or any(k in t for k in ("哼", "切", "才不是", "勉强", "行吧", "服了")):
            return "tsundere"
        return "happy"

    def select(
        self,
        mood: str,
        *,
        chat_id: str = "",
        now: Optional[float] = None,
        cooldown_seconds: float = 120.0,
        record_use: bool = True,
    ) -> Optional[Dict[str, str]]:
        norm_mood = str(mood or "").strip().lower()
        if norm_mood not in ORDERED_MOODS:
            return None
        ts = float(now if now is not None else self._now())
        cd_key = f"{chat_id}:{norm_mood}"
        last_ts = self._last_sent_at.get(cd_key, 0.0)
        if cooldown_seconds > 0 and last_ts > 0.0 and (ts - last_ts) < cooldown_seconds:
            return None

        files = self.scan().get(norm_mood) or []
        if not files:
            return None
        idx = self._cursor.get(norm_mood, 0) % len(files)
        chosen = files[idx]
        if record_use:
            self._cursor[norm_mood] = idx + 1
            self._last_sent_at[cd_key] = ts
        return {
            "mood": norm_mood,
            "filename": chosen.name,
            "path": str(chosen),
        }


class HumanizerStudioStore:
    """Persistent store + runtime preview facade for the Humanizer Studio."""

    def __init__(
        self,
        store_path: Path | str,
        *,
        stickers_dir: Optional[Path | str] = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.store_path = Path(store_path)
        self._now = now_fn
        self.stickers = StickerMoodMatcher(stickers_dir, now_fn=now_fn)
        self._settings: Dict[str, Any] = default_humanizer_settings()
        self.group_engine = GroupReplyDecisionEngine(now_fn=now_fn)
        self._load()

    def _load(self) -> None:
        if not self.store_path.is_file():
            return
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        self._settings = normalize_humanizer_settings(raw.get("settings") or raw)
        group_states = raw.get("groupStates")
        if isinstance(group_states, dict):
            self.group_engine = GroupReplyDecisionEngine(group_states, now_fn=self._now)

    def _save(self) -> None:
        payload = {
            "version": 1,
            "updatedAt": int(self._now()),
            "settings": self._settings,
            "groupStates": self.group_engine.all_states(),
        }
        atomic_write_json(self.store_path, payload)

    def get_settings(self) -> Dict[str, Any]:
        return copy.deepcopy(self._settings)

    def get_state(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "settings": copy.deepcopy(self._settings),
            "presets": copy.deepcopy(HUMANIZER_PRESETS),
            "stickers": self.stickers.inventory(),
            "groupStates": self.group_engine.all_states(),
        }

    def update_settings(self, patch: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        data = patch if isinstance(patch, dict) else {}
        merged = copy.deepcopy(self._settings)

        apply_preset = str(data.get("applyPreset") or "").strip()
        if apply_preset and apply_preset in _PRESET_MAP:
            preset_cfg = _PRESET_MAP[apply_preset].get("settings") or {}
            for k, v in preset_cfg.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k].update(v)
                else:
                    merged[k] = copy.deepcopy(v)

        for k, v in data.items():
            if k in ("applyPreset", "resetGroupSilence"):
                continue
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = copy.deepcopy(v)

        reset_chat = str(data.get("resetGroupSilence") or "").strip()
        if reset_chat:
            self.group_engine.reset_silence(reset_chat)

        self._settings = normalize_humanizer_settings(merged)
        self._save()
        return self.get_state()

    def format_reply_bubbles(
        self,
        text: str,
        settings: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        cfg = normalize_humanizer_settings(settings or self._settings)
        return split_wechat_bubbles(
            text,
            enabled=cfg["bubbleSplitEnabled"],
            max_bubbles=cfg["maxBubbles"],
            min_delay_ms=cfg["bubbleMinDelayMs"],
            max_delay_ms=cfg["bubbleMaxDelayMs"],
        )

    @staticmethod
    def _synthesize_preview_reply(
        incoming_text: str,
        cfg: Dict[str, Any],
        *,
        is_group: bool,
    ) -> str:
        incoming = str(incoming_text or "").strip() or "今天怎么这么晚还在改代码？"
        if _PAT_EVENT_RE.search(incoming) and cfg["patReplyEnabled"]:
            return "拍我干嘛，正盯着消息呢！有事直接说就行。" if not cfg["roastMode"] else "干嘛拍我，差点把键盘拍歪了。说吧，啥事？"
        if cfg["roastMode"]:
            lead = "行吧，这问题你也能卡住。" if not is_group else "先说重点，别绕弯。"
            mid = "先把复现路径和报错行贴出来，我直接帮你定位。"
            tail = "还有别的坑一并甩过来。" if cfg["proactiveExtend"] else ""
        elif cfg["presetId"] == "calm-founder":
            lead = "结论先说：按风险最小的路径先上线验证。"
            mid = "细节我列两条要点给你对齐。"
            tail = ""
        else:
            lead = "收到啦，这个其实不难处理。"
            mid = "先把关键上下文发我看一眼，我帮你顺一遍。"
            tail = "弄完还有哪里拿不准再喊我。" if cfg["proactiveExtend"] else ""
        if cfg["emojiLevel"] in ("normal", "high") and tail:
            tail = f"{tail} [旺柴]"
        parts = [p for p in (lead, mid, tail) if p]
        return " ".join(parts)

    def preview_reply(
        self,
        *,
        incoming_text: str,
        draft_reply: str = "",
        target: str = "",
        is_group: bool = False,
        is_owner: bool = False,
        settings_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cfg = normalize_humanizer_settings(
            {**self._settings, **(settings_override or {})} if settings_override else self._settings
        )
        now_ts = self._now()
        chat_id = str(target or ("preview_group" if is_group else "preview_dm"))

        # Dry-run transactional group check: always roll back so preview never mutates live state.
        tx = self.group_engine.draft(chat_id, now=now_ts)
        try:
            decision = self.group_engine.decide(
                chat_id,
                incoming_text=incoming_text,
                sender=target or "预览联系人",
                is_group=bool(is_group),
                is_mentioned=bool(is_group and ("@" in (incoming_text or "") or "鲸" in (incoming_text or ""))),
                is_owner=bool(is_owner),
                policy=cfg["groupPolicy"],
                now=now_ts,
                tx_id=tx["txId"],
            )
        finally:
            self.group_engine.rollback(tx["txId"])

        group_decision = {"action": decision["action"], "reason": decision["reason"]}
        reply_text = str(draft_reply or "").strip() or self._synthesize_preview_reply(
            incoming_text, cfg, is_group=bool(is_group)
        )
        bubbles = self.format_reply_bubbles(reply_text, cfg)
        mood = self.stickers.detect_mood(f"{incoming_text}\n{reply_text}", roast_mode=cfg["roastMode"])
        sticker: Optional[Dict[str, str]] = None
        if cfg["stickerMoodEnabled"]:
            sticker = self.stickers.select(mood, chat_id=chat_id, now=now_ts, record_use=False)
            if sticker is None and mood == "empathy":
                sticker = self.stickers.select("happy", chat_id=chat_id, now=now_ts, record_use=False)

        care_check = ProactiveCareScheduler.check(
            cfg["care"],
            target=chat_id,
            last_sent_ts=0.0,
            last_activity_ts=0.0,
            sent_today=0,
            now=now_ts,
        )
        care_summary = {"shouldSend": bool(care_check["shouldSend"]), "reason": str(care_check["reason"])}
        prompt_preview = build_expression_prompt_block(
            cfg,
            incoming_text=incoming_text,
            is_group=bool(is_group),
            is_owner=bool(is_owner),
        )
        return {
            "ok": True,
            "replyText": reply_text,
            "bubbles": bubbles,
            "mood": mood,
            "sticker": sticker,
            "groupDecision": group_decision,
            "careCheck": care_summary,
            "promptPreview": prompt_preview,
        }


__all__ = [
    "ALLOWED_EMOJI_LEVELS",
    "HUMANIZER_PRESETS",
    "ORDERED_MOODS",
    "STICKER_EXTENSIONS",
    "STICKER_MOOD_DIRS",
    "GroupReplyDecisionEngine",
    "HumanizerStudioStore",
    "ProactiveCareScheduler",
    "StickerMoodMatcher",
    "build_expression_prompt_block",
    "default_humanizer_settings",
    "default_stickers_dir",
    "normalize_humanizer_settings",
    "split_wechat_bubbles",
]
