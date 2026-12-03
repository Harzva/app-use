"""ClawBot Adversarial Arena — automated multi-modal sparring & co-evolution loop.

Imports ONLY stdlib + ``.io_utils.atomic_write_json`` + ``.coevolution_engine.evaluate_turn_human_likeness``
to keep module layering cycle-free.
"""

from __future__ import annotations

import copy
import inspect
import json
import os
import pwd
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .coevolution_engine import evaluate_turn_human_likeness
from .io_utils import atomic_write_json

ARENA_MODALITIES: Tuple[str, ...] = ("text", "sticker", "voice", "video")
DEFAULT_TARGET = "微信 ClawBot"
MAX_RECENT_RUNS = 20

ARENA_SCENARIOS: List[Dict[str, Any]] = [
    {
        "id": "living_human_banter",
        "name": "活人感攻防",
        "description": "多气泡快节奏 + 情绪表情包 + 追问反差，专门检验嘴硬心软与自然节奏。",
        "modalities": ["text", "sticker"],
        "recommendedRounds": 5,
        "openingText": "行吧，今天这波活人感测试你先接招——刚加班完脑子有点浆糊，吐槽两句？",
    },
    {
        "id": "multimodal_full_stack",
        "name": "全模态联调",
        "description": "依次实测文字多气泡、情绪表情包、豆包语音与短视频 (.mp4) 四模态闭环。",
        "modalities": ["text", "sticker", "voice", "video"],
        "recommendedRounds": 4,
        "openingText": "来走一轮全模态联调：文字、表情包、语音和短视频挨个过一遍，看哪环掉链子。",
    },
    {
        "id": "anti_ai_stress",
        "name": "反 AI 压力测试",
        "description": "专查客服腔、一二三点枚举、句末书面句号与上下文遗忘。",
        "modalities": ["text"],
        "recommendedRounds": 5,
        "openingText": "别拿客服套话糊弄我啊，说人话：你觉得写代码熬夜最坑的点是啥？",
    },
    {
        "id": "business_sales_drill",
        "name": "业务咨询与追问演练",
        "description": "模拟真实客户追问报价、部署与私有化细节，检验专业度与接梗分寸。",
        "modalities": ["text", "voice"],
        "recommendedRounds": 4,
        "openingText": "问下你们这套本地化部署方案大概怎么起步？顺便聊聊日常群托管稳不稳。",
    },
]

_SCENARIO_MAP: Dict[str, Dict[str, Any]] = {s["id"]: s for s in ARENA_SCENARIOS}

_SIMULATED_PEER_REPLIES: Tuple[str, ...] = (
    "哈哈这波吐槽有点东西，不过说实话你刚才那句差点像客服模板了，换个更皮的说法呗 [旺柴]",
    "收到你发的素材了！节奏还行，就是第二句有点长，拆两段发更像真人~",
    "有一说一这个点踩得准，顺便问一句你们本地 OCR 和语音延迟现在压到多少了？",
    "笑死，刚差点被你带偏，不过这方案确实比纯云端稳不少，继续下一轮！",
    "稳了，这轮情绪和接地气程度拉满，没测出 AI 味 [捂脸]",
)


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _real_user_home() -> Path:
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            return Path(pw_dir)
    except Exception:
        pass
    return Path.home()


def _candidate_home_dirs() -> List[Path]:
    homes = [Path.home()]
    real = _real_user_home()
    if real not in homes:
        homes.append(real)
    return homes


def _resolve_tool_path(name: str, explicit: Optional[Path | str] = None) -> Optional[str]:
    if explicit is not None:
        p = Path(explicit).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    candidates: List[Path] = []
    for home_dir in _candidate_home_dirs():
        candidates.append(home_dir / ".local" / "bin" / name)
    candidates.extend([
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ])
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _redact_identifier(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "@" in raw:
        head, tail = raw.split("@", 1)
        prefix = head[:4] if len(head) > 4 else head[:2]
        return f"{prefix}***@{tail}"
    if len(raw) <= 4:
        return "***"
    return f"{raw[:3]}***{raw[-2:]}"


def _redact_status_text(raw: str) -> str:
    kept: List[str] = []
    for line in str(raw or "").splitlines():
        if line.strip().startswith("--- Recent Logs ---"):
            break
        cleaned = re.sub(r"(userId|accountId)=([^\s,)]+)", lambda m: f"{m.group(1)}={_redact_identifier(m.group(2))}", line)
        cleaned = re.sub(r"(?:/Users/[A-Za-z0-9._-]+|/Volumes/[A-Za-z0-9._-]+)[^\s]*", "<redacted-path>", cleaned)
        if cleaned.strip():
            kept.append(cleaned.strip())
    return "\n".join(kept[:8])


def probe_clawbot_bridge(cli_path: Optional[Path | str] = None) -> Dict[str, Any]:
    """Query `clawbot-agy status` safely and return redacted bridge state."""
    cli = _resolve_tool_path("clawbot-agy", cli_path)
    if not cli:
        return {
            "running": False,
            "pid": None,
            "bound": False,
            "route": "",
            "accountRedacted": "",
            "cliFound": False,
            "rawStatus": "clawbot-agy CLI not found",
        }
    try:
        proc = subprocess.run(
            [cli, "status"],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "running": False,
            "pid": None,
            "bound": False,
            "route": "",
            "accountRedacted": "",
            "cliFound": True,
            "rawStatus": f"status_error: {type(exc).__name__}",
        }

    running = False
    pid: Optional[int] = None
    pid_match = re.search(r"(?im)^Running\s*\(PID\s*(\d+)\)", out)
    if pid_match:
        running = True
        pid = int(pid_match.group(1))
    elif re.search(r"(?im)^Running\b", out):
        running = True

    bound = bool(re.search(r"(?im)^WeChat Bound:\s*true\b", out))
    acc_match = re.search(r"accountId=([^\s,)]+)", out)
    account_redacted = _redact_identifier(acc_match.group(1)) if acc_match else ""
    route_match = re.search(r"(?im)^Active Route:\s*(.+)$", out)
    route = route_match.group(1).strip() if route_match else ""

    return {
        "running": running,
        "pid": pid,
        "bound": bound,
        "route": route,
        "accountRedacted": account_redacted,
        "cliFound": True,
        "rawStatus": _redact_status_text(out),
    }


def start_clawbot_bridge(cli_path: Optional[Path | str] = None, *, wait_seconds: float = 5.0) -> Dict[str, Any]:
    """Start `clawbot-agy start` detached if not already running and wait up to `wait_seconds`."""
    status = probe_clawbot_bridge(cli_path)
    if not status.get("cliFound"):
        return {**status, "ok": False, "started": False, "error": "clawbot-agy CLI not found"}
    if status.get("running"):
        return {**status, "ok": True, "started": False, "alreadyRunning": True}

    cli = _resolve_tool_path("clawbot-agy", cli_path)
    assert cli is not None
    try:
        subprocess.Popen(
            [cli, "start"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return {**status, "ok": False, "started": False, "error": f"start_failed: {type(exc).__name__}"}

    deadline = time.monotonic() + max(0.5, float(wait_seconds))
    latest = status
    while time.monotonic() < deadline:
        time.sleep(0.25)
        latest = probe_clawbot_bridge(cli)
        if latest.get("running"):
            return {**latest, "ok": True, "started": True}
    return {**latest, "ok": bool(latest.get("running")), "started": bool(latest.get("running"))}


def resolve_ffmpeg_bin(ffmpeg_path: Optional[Path | str] = None) -> Optional[str]:
    """Locate ffmpeg across PATH, ~/.local/bin, /opt/homebrew/bin, and /usr/local/bin."""
    return _resolve_tool_path("ffmpeg", ffmpeg_path)


def ensure_sample_video(output_dir: Path | str, *, ffmpeg_path: Optional[Path | str] = None) -> Optional[Path]:
    """Create or reuse a tiny valid 1-second H.264 `.mp4` sample clip via ffmpeg."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "arena_sample_1s.mp4"
    if target.is_file() and target.stat().st_size > 256:
        return target

    ffmpeg_bin = resolve_ffmpeg_bin(ffmpeg_path)
    if not ffmpeg_bin:
        return None

    commands = [
        [
            ffmpeg_bin, "-y",
            "-f", "lavfi", "-i", "color=c=0x1aad19:s=320x240:d=1",
            "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
            "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(target),
        ],
        [
            ffmpeg_bin, "-y",
            "-f", "lavfi", "-i", "color=c=0x1aad19:s=320x240:d=1",
            "-t", "1", "-c:v", "mpeg4", "-pix_fmt", "yuv420p",
            str(target),
        ],
    ]
    for cmd in commands:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15.0, check=False)
            if proc.returncode == 0 and target.is_file() and target.stat().st_size > 256:
                return target
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def _norm_msg(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).casefold()


def _normalize_modalities(modalities: Optional[Iterable[str]], scenario: Dict[str, Any]) -> List[str]:
    if modalities is None:
        raw = list(scenario.get("modalities") or ["text"])
    else:
        raw = [str(m).strip().lower() for m in modalities if str(m).strip()]
    out = [m for m in raw if m in ARENA_MODALITIES]
    return out or ["text"]


class ClawBotAdversarialArena:
    """Thread-safe multi-modal sparring orchestrator with strict anti-loop circuit breakers."""

    MAX_CONSECUTIVE_ERRORS = 2

    def __init__(
        self,
        engine: Any,
        store_path: Path | str,
        *,
        now_fn: Callable[[], float] = time.time,
        bridge_prober: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.engine = engine
        self.store_path = Path(store_path)
        self._now = now_fn
        self._bridge_prober = bridge_prober or probe_clawbot_bridge
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._active_run: Optional[Dict[str, Any]] = None
        self._worker: Optional[threading.Thread] = None
        self._recent_runs: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.store_path.is_file():
            return
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(raw, dict) and isinstance(raw.get("recentRuns"), list):
            self._recent_runs = [r for r in raw["recentRuns"] if isinstance(r, dict)][-MAX_RECENT_RUNS:]

    def _save(self) -> None:
        payload = {
            "version": 1,
            "updatedAt": _utc_iso_now(),
            "recentRuns": self._recent_runs[-MAX_RECENT_RUNS:],
        }
        try:
            atomic_write_json(self.store_path, payload)
        except OSError:
            pass

    def _is_target_bound(self, target: str) -> bool:
        bindings = getattr(self.engine, "bindings", None)
        if bindings is None or not hasattr(bindings, "bound_targets"):
            return False
        try:
            bound = [str(b or "").strip().casefold() for b in bindings.bound_targets()]
        except Exception:
            return False
        needle = str(target or "").strip().casefold()
        return any(needle == b or "clawbot" in b for b in bound if b)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            bridge = self._bridge_prober()
            coevolution: Dict[str, Any] = {}
            coev_obj = getattr(self.engine, "coevolution", None)
            if coev_obj is not None and hasattr(coev_obj, "get_summary"):
                try:
                    coevolution = coev_obj.get_summary()
                except Exception:
                    coevolution = {}
            return {
                "ok": True,
                "bridge": bridge,
                "target": DEFAULT_TARGET,
                "targetBound": self._is_target_bound(DEFAULT_TARGET),
                "modalities": list(ARENA_MODALITIES),
                "scenarios": copy.deepcopy(ARENA_SCENARIOS),
                "activeRun": copy.deepcopy(self._active_run),
                "recentRuns": copy.deepcopy(self._recent_runs[-MAX_RECENT_RUNS:]),
                "coevolution": coevolution,
            }

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            if self._active_run is not None:
                self._active_run["stopRequested"] = True
            return {
                "ok": True,
                "stopping": self._active_run is not None,
                "activeRun": copy.deepcopy(self._active_run),
            }

    def _snapshot_peer_messages(self, target: str) -> List[str]:
        inspector = getattr(self.engine, "inspector", None)
        if inspector is not None and hasattr(inspector, "inspect_messages"):
            try:
                res = inspector.inspect_messages(target)
                if isinstance(res, dict) and res.get("ok"):
                    bubbles = res.get("bubbles") or []
                    out = [
                        str(b.get("text") or "").strip()
                        for b in bubbles
                        if isinstance(b, dict)
                        and str(b.get("direction") or "").strip() == "peer"
                        and str(b.get("text") or "").strip()
                    ]
                    if out:
                        return out
            except Exception:
                pass
        reader = getattr(self.engine, "read_messages", None)
        if callable(reader):
            try:
                try:
                    res = reader(target, limit=15)
                except TypeError:
                    res = reader(limit=15)
                if isinstance(res, dict) and res.get("ok"):
                    items = res.get("messages") or res.get("bubbles") or []
                    out: List[str] = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        if "direction" not in item or not item.get("direction"):
                            continue
                        if str(item["direction"]).strip() == "self":
                            continue
                        txt = str(item.get("text") or "").strip()
                        if txt:
                            out.append(txt)
                    return out
            except Exception:
                pass
        return []

    def _poll_live_peer_reply(
        self,
        target: str,
        *,
        baseline: List[str],
        sent_echoes: List[str],
        timeout_seconds: float,
    ) -> Tuple[Optional[str], bool]:
        """Poll until a new non-echo peer message arrives, timeout expires, or stop_event sets."""
        echo_norm = {_norm_msg(m) for m in sent_echoes if _norm_msg(m)}
        deadline = time.monotonic() + max(0.2, float(timeout_seconds))
        while time.monotonic() <= deadline:
            if self._stop_event.is_set():
                return None, True
            current = self._snapshot_peer_messages(target)
            remaining_baseline = Counter(_norm_msg(m) for m in baseline if _norm_msg(m))
            new_msgs: List[str] = []
            for msg in current:
                norm = _norm_msg(msg)
                if not norm:
                    continue
                if remaining_baseline[norm] > 0:
                    remaining_baseline[norm] -= 1
                    continue
                if norm in echo_norm:
                    continue
                new_msgs.append(msg)
            if new_msgs:
                return new_msgs[-1], False
            if self._stop_event.wait(0.8):
                return None, True
        return None, False

    def _generate_outbound_text(
        self,
        target: str,
        incoming_text: str,
        scenario: Dict[str, Any],
        round_idx: int,
        explicit_opening: str = "",
    ) -> str:
        clean_opening = str(explicit_opening or "").strip()
        if round_idx == 1 and clean_opening:
            return clean_opening

        if round_idx == 1 and incoming_text:
            base_in = incoming_text
        else:
            base_in = incoming_text or str(scenario.get("openingText") or "聊聊近况")

        # Try engine.generate_smart_reply / engine.kf / engine.personas / engine.humanizer_studio
        kf = getattr(self.engine, "kf", None)
        if kf is not None and hasattr(kf, "generate_reply"):
            try:
                res = kf.generate_reply(target, base_in)
                txt = str((res or {}).get("replyText") or "").strip()
                if txt:
                    return txt
            except Exception:
                pass

        if hasattr(self.engine, "generate_smart_reply"):
            try:
                res = self.engine.generate_smart_reply(target, base_in, use_llm=False)
                txt = str((res or {}).get("replyText") or "").strip()
                if txt:
                    return txt
            except Exception:
                pass

        hs = getattr(self.engine, "humanizer_studio", None)
        if hs is not None and hasattr(hs, "preview_reply"):
            try:
                res = hs.preview_reply(incoming_text=base_in, target=target, is_group=False)
                txt = str((res or {}).get("replyText") or "").strip()
                if txt:
                    return txt
            except Exception:
                pass

        return f"第{round_idx}轮接招：{base_in[:28]}，先别端着，直接聊核心问题 [旺柴]"

    def _rollback_simulated_dedup(self, receipt: Any) -> None:
        dedup = getattr(self.engine, "dedup", None)
        rollback = getattr(dedup, "rollback", None)
        if not callable(rollback) or not isinstance(receipt, dict):
            return
        fingerprints: List[str] = []

        def _collect(obj: Any) -> None:
            if not isinstance(obj, dict):
                return
            fp = obj.get("fingerprint")
            if isinstance(fp, str) and fp.strip():
                fingerprints.append(fp.strip())

        _collect(receipt)
        for item in receipt.get("results") or []:
            _collect(item)
        _collect(receipt.get("stickerResult"))
        for fp in fingerprints:
            try:
                rollback(fp)
            except Exception:
                pass

    def _dispatch_round_modality(
        self,
        *,
        modality: str,
        target: str,
        norm_mode: str,
        confirm_send: bool,
        outbound_text: str,
        video_path: str,
        round_idx: int,
    ) -> Tuple[Dict[str, Any], List[str], Optional[Dict[str, str]]]:
        receipt, sent_echoes, sticker_used = self._dispatch_round_modality_inner(
            modality=modality,
            target=target,
            norm_mode=norm_mode,
            confirm_send=confirm_send,
            outbound_text=outbound_text,
            video_path=video_path,
            round_idx=round_idx,
        )
        if norm_mode != "live":
            self._rollback_simulated_dedup(receipt)
        return receipt, sent_echoes, sticker_used

    @staticmethod
    def _call_with_supported_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            filtered = kwargs if accepts_varkw else {k: v for k, v in kwargs.items() if k in params}
        except (TypeError, ValueError):
            filtered = kwargs
        try:
            return fn(*args, **filtered)
        except TypeError:
            # Defensive fallback for proxies/mocks that reject optional extra kwargs at call time.
            minimal = {k: v for k, v in filtered.items() if k not in {"is_test_contact", "manual_trigger"}}
            return fn(*args, **minimal)

    def _dispatch_round_modality_inner(
        self,
        *,
        modality: str,
        target: str,
        norm_mode: str,
        confirm_send: bool,
        outbound_text: str,
        video_path: str,
        round_idx: int,
    ) -> Tuple[Dict[str, Any], List[str], Optional[Dict[str, str]]]:
        is_live = norm_mode == "live"
        dry_run = not is_live
        sent_echoes: List[str] = []
        sticker_used: Optional[Dict[str, str]] = None

        if modality == "text":
            hs = getattr(self.engine, "humanizer_studio", None)
            bubbles = hs.format_reply_bubbles(outbound_text) if hs and hasattr(hs, "format_reply_bubbles") else [
                {"text": outbound_text, "delayMs": 0}
            ]
            sent_echoes = [str(b.get("text") or "") for b in bubbles if str(b.get("text") or "").strip()]
            sender = getattr(self.engine, "send_humanized_bubbles", None)
            if callable(sender):
                receipt = self._call_with_supported_kwargs(
                    sender,
                    target,
                    bubbles,
                    confirm_send=confirm_send and is_live,
                    dry_run=dry_run,
                    mood="happy",
                    send_sticker=False,
                    source="clawbot_arena",
                    is_test_contact=True,
                    manual_trigger=bool(confirm_send and is_live),
                )
            else:
                text_sender = getattr(self.engine, "send_text", None)
                if callable(text_sender):
                    receipt = self._call_with_supported_kwargs(
                        text_sender,
                        target,
                        outbound_text,
                        dry_run=dry_run,
                        silent_mode=dry_run,
                        confirm_send=confirm_send and is_live,
                        is_test_contact=True,
                        manual_trigger=bool(confirm_send and is_live),
                    )
                else:
                    receipt = {"ok": True, "status": "dry_run", "bubbles": bubbles, "sentCount": len(bubbles)}
            return receipt, sent_echoes, sticker_used

        if modality == "sticker":
            hs = getattr(self.engine, "humanizer_studio", None)
            matcher = getattr(hs, "stickers", None) if hs is not None else None
            if matcher is not None:
                mood = matcher.detect_mood(outbound_text) if hasattr(matcher, "detect_mood") else "happy"
                sticker_used = matcher.select(mood, chat_id=target, cooldown_seconds=0.0, record_use=is_live)
                if sticker_used is None:
                    sticker_used = matcher.select("happy", chat_id=target, cooldown_seconds=0.0, record_use=is_live)
            if sticker_used and Path(sticker_used["path"]).is_file():
                send_img = getattr(self.engine, "send_image", None)
                if callable(send_img):
                    receipt = self._call_with_supported_kwargs(
                        send_img,
                        target,
                        sticker_used["path"],
                        dry_run=dry_run,
                        confirm_send=confirm_send and is_live,
                        manual_trigger=bool(confirm_send and is_live),
                    )
                else:
                    receipt = {"ok": True, "status": "dry_run_ok", "imagePath": sticker_used["path"]}
            else:
                if is_live:
                    receipt = {"ok": False, "status": "sticker_missing", "error": "No sticker asset available"}
                else:
                    receipt = {"ok": True, "status": "simulated_sticker_empty", "simulatedFallback": True}
            return receipt, sent_echoes, sticker_used

        if modality == "voice":
            voice_draft = outbound_text[:180]
            sent_echoes = [voice_draft]
            send_voice = getattr(self.engine, "send_voice_attachment", None)
            if callable(send_voice):
                receipt = send_voice(
                    target,
                    voice_draft,
                    dry_run=dry_run,
                    confirm_send=confirm_send and is_live,
                )
                if (not is_live) and (not receipt.get("ok")) and receipt.get("status") in {
                    "doubao_voice_not_configured",
                    "unsupported_audio_driver",
                }:
                    receipt = {
                        "ok": True,
                        "status": "simulated_voice_dry_run",
                        "simulatedFallback": True,
                        "upstreamStatus": receipt.get("status"),
                        "draft": voice_draft,
                    }
            else:
                receipt = {"ok": True, "status": "simulated_voice_dry_run", "draft": voice_draft}
            return receipt, sent_echoes, sticker_used

        # modality == "video"
        resolved_video: Optional[Path] = Path(video_path).expanduser() if str(video_path or "").strip() else None
        if resolved_video is None or not resolved_video.is_file():
            resolved_video = ensure_sample_video(self.store_path.parent / "arena_media")
        if resolved_video is None or not resolved_video.is_file():
            if is_live:
                return {"ok": False, "status": "video_missing", "error": "No sample or supplied mp4 video"}, sent_echoes, sticker_used
            return {"ok": True, "status": "simulated_video_no_ffmpeg", "simulatedFallback": True}, sent_echoes, sticker_used

        send_vid = getattr(self.engine, "send_video", None)
        if callable(send_vid):
            receipt = self._call_with_supported_kwargs(
                send_vid,
                target,
                str(resolved_video),
                dry_run=dry_run,
                confirm_send=confirm_send and is_live,
                manual_trigger=bool(confirm_send and is_live),
            )
        else:
            send_img = getattr(self.engine, "send_image", None)
            if callable(send_img):
                receipt = self._call_with_supported_kwargs(
                    send_img,
                    target,
                    str(resolved_video),
                    dry_run=dry_run,
                    confirm_send=confirm_send and is_live,
                    manual_trigger=bool(confirm_send and is_live),
                )
            else:
                receipt = {"ok": True, "status": "dry_run_ok", "videoPath": str(resolved_video)}
        return receipt, sent_echoes, sticker_used

    @staticmethod
    def _build_upgrade_suggestions(turns: List[Dict[str, Any]], stop_reason: str) -> List[str]:
        suggestions: List[str] = []
        issue_counts: Dict[str, int] = {}
        for t in turns:
            for side in ("wechatBotEval", "clawBotEval"):
                ev = t.get(side) or {}
                for issue in ev.get("issues") or []:
                    issue_counts[issue] = issue_counts.get(issue, 0) + 1
        if issue_counts.get("contains_list_enumeration"):
            suggestions.append("检测到枚举/一二三点句式，建议开启口语短气泡拆分并减少结构化列点。")
        if issue_counts.get("contains_ai_modal_slop"):
            suggestions.append("检测到客服套话/AI语气词，建议强化刀子嘴或老友预设并提高上下文引用。")
        if issue_counts.get("stiff_punctuation_or_trailing_period"):
            suggestions.append("句末书面句号偏多，可改用自然断句或微信表情收尾提升活人感。")
        if stop_reason == "duplicate_peer_loop":
            suggestions.append("对方连续两轮复读相同回复，熔断器已自动止损，建议切换场景或重置会话上下文。")
        elif stop_reason == "consecutive_errors":
            suggestions.append("连续两轮发送/读取异常，建议检查微信窗口焦点、Bridge 在线状态或语音配置。")
        if not suggestions:
            suggestions.append("本轮多模态与活人感指标整体稳定，可继续用反 AI 压力测试压测边界。")
        return suggestions

    def _execute_session(
        self,
        *,
        run_id: str,
        target: str,
        norm_mode: str,
        confirm_send: bool,
        clamped_rounds: int,
        eff_cooldown: float,
        reply_timeout_seconds: float,
        scenario: Dict[str, Any],
        eff_modalities: List[str],
        video_path: str,
        opening_text: str,
    ) -> Dict[str, Any]:
        started_at = _utc_iso_now()
        turns: List[Dict[str, Any]] = []
        consecutive_errors = 0
        last_peer_norm = ""
        explicit_opening = str(opening_text or "").strip()
        last_peer_text = explicit_opening or str(scenario.get("openingText") or "你好，我们来对练一轮。")
        stop_reason = "completed"
        modalities_covered: List[str] = []
        error_text = ""
        ok_flag = True
        try:
            for round_idx in range(1, clamped_rounds + 1):
                if self._stop_event.is_set():
                    stop_reason = "stopped_by_user"
                    break

                modality = eff_modalities[(round_idx - 1) % len(eff_modalities)]
                outbound_text = self._generate_outbound_text(
                    target,
                    last_peer_text,
                    scenario,
                    round_idx,
                    explicit_opening=explicit_opening,
                )
                baseline_peer = self._snapshot_peer_messages(target) if norm_mode == "live" else []

                receipt, sent_echoes, sticker_used = self._dispatch_round_modality(
                    modality=modality,
                    target=target,
                    norm_mode=norm_mode,
                    confirm_send=confirm_send,
                    outbound_text=outbound_text,
                    video_path=video_path,
                    round_idx=round_idx,
                )

                send_ok = bool(receipt.get("ok"))
                if not send_ok:
                    consecutive_errors += 1
                    turns.append({
                        "round": round_idx,
                        "modality": modality,
                        "outboundText": outbound_text,
                        "sendReceipt": receipt,
                        "peerReply": "",
                        "error": str(receipt.get("error") or receipt.get("status") or "dispatch_failed"),
                    })
                    if consecutive_errors >= self.MAX_CONSECUTIVE_ERRORS:
                        stop_reason = "consecutive_errors"
                        break
                    continue

                if modality not in modalities_covered:
                    modalities_covered.append(modality)

                if norm_mode == "live":
                    peer_reply, stopped = self._poll_live_peer_reply(
                        target,
                        baseline=baseline_peer,
                        sent_echoes=sent_echoes,
                        timeout_seconds=reply_timeout_seconds,
                    )
                    if stopped:
                        stop_reason = "stopped_by_user"
                        break
                    if not peer_reply:
                        consecutive_errors += 1
                        turns.append({
                            "round": round_idx,
                            "modality": modality,
                            "outboundText": outbound_text,
                            "sendReceipt": receipt,
                            "sticker": sticker_used,
                            "peerReply": "",
                            "error": "peer_reply_timeout",
                        })
                        if consecutive_errors >= self.MAX_CONSECUTIVE_ERRORS:
                            stop_reason = "consecutive_errors"
                            break
                        continue
                else:
                    peer_reply = _SIMULATED_PEER_REPLIES[(round_idx - 1) % len(_SIMULATED_PEER_REPLIES)]

                consecutive_errors = 0
                wechat_eval = evaluate_turn_human_likeness(outbound_text, last_peer_text)
                claw_eval = evaluate_turn_human_likeness(peer_reply, outbound_text)

                coev = getattr(self.engine, "coevolution", None)
                if coev is not None and hasattr(coev, "record_sparring_turn"):
                    try:
                        coev.record_sparring_turn(
                            target=target,
                            incoming_text=peer_reply,
                            reply_text=outbound_text,
                            generation_mode=f"arena_{norm_mode}_{modality}",
                            send_receipt=receipt,
                        )
                    except Exception:
                        pass

                turn_entry = {
                    "round": round_idx,
                    "modality": modality,
                    "outboundText": outbound_text,
                    "sendReceipt": receipt,
                    "sticker": sticker_used,
                    "peerReply": peer_reply,
                    "wechatBotEval": wechat_eval,
                    "clawBotEval": claw_eval,
                }
                turns.append(turn_entry)

                with self._lock:
                    if self._active_run and self._active_run.get("runId") == run_id:
                        self._active_run["roundsCompleted"] = len(turns)
                        self._active_run["turns"] = copy.deepcopy(turns)

                peer_norm = _norm_msg(peer_reply)
                if peer_norm and peer_norm == last_peer_norm:
                    stop_reason = "duplicate_peer_loop"
                    break
                last_peer_norm = peer_norm
                last_peer_text = peer_reply

                if round_idx < clamped_rounds and eff_cooldown > 0.0:
                    if self._stop_event.wait(eff_cooldown):
                        stop_reason = "stopped_by_user"
                        break

        except Exception as exc:
            ok_flag = False
            stop_reason = f"exception:{type(exc).__name__}"
            error_text = str(exc)[:300]
        finally:
            w_scores = [t["wechatBotEval"]["humanLikenessScore"] for t in turns if "wechatBotEval" in t]
            c_scores = [t["clawBotEval"]["humanLikenessScore"] for t in turns if "clawBotEval" in t]
            run_status = "error" if not ok_flag else ("stopped" if stop_reason == "stopped_by_user" else "completed")
            summary = {
                "ok": ok_flag,
                "runId": run_id,
                "target": target,
                "mode": norm_mode,
                "scenarioId": scenario["id"],
                "status": run_status,
                "stopReason": stop_reason,
                **({"error": error_text} if error_text else {}),
                "roundsRequested": clamped_rounds,
                "roundsCompleted": len(turns),
                "wechatBotAvgScore": round(sum(w_scores) / len(w_scores), 1) if w_scores else 0.0,
                "clawBotAvgScore": round(sum(c_scores) / len(c_scores), 1) if c_scores else 0.0,
                "modalitiesCovered": modalities_covered,
                "upgradeSuggestions": self._build_upgrade_suggestions(turns, stop_reason),
                "turns": turns,
                "startedAt": started_at,
                "finishedAt": _utc_iso_now(),
            }
            with self._lock:
                self._recent_runs.append(summary)
                self._recent_runs = self._recent_runs[-MAX_RECENT_RUNS:]
                self._save()
                if self._active_run and self._active_run.get("runId") == run_id:
                    self._active_run = None
        return summary

    def run_session(
        self,
        *,
        target: str = DEFAULT_TARGET,
        mode: str = "simulated",
        confirm_send: bool = False,
        max_rounds: int = 5,
        cooldown_seconds: float = 3.0,
        reply_timeout_seconds: float = 35.0,
        scenario_id: str = "living_human_banter",
        modalities: Optional[List[str]] = None,
        video_path: str = "",
        opening_text: str = "",
        async_run: bool = False,
    ) -> Dict[str, Any]:
        norm_mode = "live" if str(mode or "").strip().lower() == "live" else "simulated"
        if norm_mode == "live" and confirm_send is not True:
            return {
                "ok": False,
                "error_code": "live_confirm_required",
                "error": "Live arena sparring requires confirm_send=True.",
            }

        clean_target = str(target or DEFAULT_TARGET).strip() or DEFAULT_TARGET
        scenario = _SCENARIO_MAP.get(str(scenario_id or "").strip(), ARENA_SCENARIOS[0])
        eff_modalities = _normalize_modalities(modalities, scenario)
        clamped_rounds = max(1, min(20, int(max_rounds if max_rounds is not None else 5)))
        raw_cooldown = max(0.0, float(cooldown_seconds if cooldown_seconds is not None else 3.0))
        eff_cooldown = max(2.0, raw_cooldown) if norm_mode == "live" else raw_cooldown

        with self._lock:
            if self._active_run is not None:
                return {
                    "ok": False,
                    "error_code": "arena_already_running",
                    "error": "An arena sparring session is already running.",
                    "activeRun": copy.deepcopy(self._active_run),
                }
            self._stop_event.clear()
            run_id = f"arena_{uuid.uuid4().hex[:10]}"
            self._active_run = {
                "runId": run_id,
                "target": clean_target,
                "mode": norm_mode,
                "scenarioId": scenario["id"],
                "status": "running",
                "roundsRequested": clamped_rounds,
                "roundsCompleted": 0,
                "modalities": eff_modalities,
                "startedAt": _utc_iso_now(),
                "stopRequested": False,
                "turns": [],
            }

        kwargs = {
            "run_id": run_id,
            "target": clean_target,
            "norm_mode": norm_mode,
            "confirm_send": bool(confirm_send),
            "clamped_rounds": clamped_rounds,
            "eff_cooldown": eff_cooldown,
            "reply_timeout_seconds": float(reply_timeout_seconds or 35.0),
            "scenario": scenario,
            "eff_modalities": eff_modalities,
            "video_path": str(video_path or ""),
            "opening_text": str(opening_text or ""),
        }
        if async_run:
            thread = threading.Thread(target=self._execute_session, kwargs=kwargs, daemon=True)
            with self._lock:
                self._worker = thread
            thread.start()
            return {
                "ok": True,
                "started": True,
                "runId": run_id,
                "activeRun": copy.deepcopy(self._active_run),
            }
        return self._execute_session(**kwargs)


__all__ = [
    "ARENA_MODALITIES",
    "ARENA_SCENARIOS",
    "ClawBotAdversarialArena",
    "DEFAULT_TARGET",
    "ensure_sample_video",
    "probe_clawbot_bridge",
    "resolve_ffmpeg_bin",
    "start_clawbot_bridge",
]
