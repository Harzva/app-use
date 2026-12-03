"""User-controlled observation of the visible WeChat window without input events."""

from __future__ import annotations

import threading
import unicodedata
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from .auth_gate import StudioPluginUnauthorizedError
from .live_inspector import WeChatLiveInspector
from .safety import normalize_chat_name


def _chat_key(title: str) -> str:
    return "".join(normalize_chat_name(unicodedata.normalize("NFKC", title)).casefold().split())


def _window_point_elements(frame: Dict[str, Any], bounds: Dict[str, Any]) -> list:
    sx = float(bounds["width"]) / float(frame["imageWidth"])
    sy = float(bounds["height"]) / float(frame["imageHeight"])
    elements = []
    for item in frame.get("elements") or []:
        center = item["center"]
        element = {**item, "center": {"x": center["x"] * sx, "y": center["y"] * sy}}
        if item.get("bbox"):
            box = item["bbox"]
            element["bbox"] = {
                "x": box["x"] * sx, "y": box["y"] * sy,
                "width": box["width"] * sx, "height": box["height"] * sy,
            }
        elements.append(element)
    return elements


class BackgroundObserver:
    """One passive observer per server. Keep samples in memory."""

    def __init__(self, engine: Any, *, interval: float = 10.0) -> None:
        self._engine = engine
        self._interval = interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._closed = False
        self._state: Dict[str, Any] = {
            "state": "standby",
            "running": False,
            "checks": 0,
            "lastCheckedAt": None,
            "visibleSessions": None,
            "unreadSessions": None,
            "errorCode": None,
            "targets": [],
            "groups": [],
        }

    def _require_observation(self, *, group_messages: bool = False) -> None:
        capabilities = ("status", "read_sessions", "ocr")
        if group_messages:
            capabilities += ("read_messages",)
        for capability in capabilities:
            self._engine._require(capability)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return deepcopy(self._state)

    def start(self, targets: Tuple[str, ...] = ()) -> Dict[str, Any]:
        self._require_observation(group_messages=bool(targets))
        names = {_chat_key(target): target for target in targets}
        if "" in names or len(names) != len(targets):
            raise ValueError("Invalid or duplicate group names")
        with self._lock:
            if self._worker is not None or self._closed:
                return deepcopy(self._state)
            self._stop.clear()
            self._state.update(
                state="starting", running=True, errorCode=None, targets=list(targets),
                groups=[], visibleSessions=None, unreadSessions=None,
            )
            self._worker = threading.Thread(
                target=self._run, args=(targets,), name="wechat-background-observation", daemon=True,
            )
            self._worker.start()
            return deepcopy(self._state)

    def _request_stop(self) -> None:
        self._stop.set()
        self._state.update(
            state="stopping" if self._worker is not None else "standby",
            running=False, errorCode=None, visibleSessions=None, unreadSessions=None, groups=[],
        )

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._request_stop()
            return deepcopy(self._state)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._request_stop()
            worker = self._worker
        if worker is not None:
            # At most one bounded status/OCR request can remain in flight.
            worker.join(timeout=11.0)

    @staticmethod
    def _result(state: str, *, error: Optional[str] = None, visible: Optional[int] = None,
                unread: Optional[int] = None) -> Dict[str, Any]:
        return {"state": state, "errorCode": error, "visibleSessions": visible, "unreadSessions": unread}

    def _sample(self) -> Dict[str, Any]:
        self._require_observation()
        status = self._engine._run_native(["status"], timeout=3.0)
        if status.get("ok") is not True:
            return self._result("failed", error="native_status_failed")
        # Status orders the main window first. Ignore utility windows too small to show the chat list.
        window = next((w for w in (status.get("windows") or [])
                       if w.get("windowID") and (w.get("bounds") or {}).get("width", 0) >= 420
                       and (w.get("bounds") or {}).get("height", 0) >= 320), None)
        if status.get("wechatRunning") is not True or window is None:
            return self._result("waiting_no_visible_window")
        if status.get("screenCaptureTrusted") is not True:
            return self._result("failed", error="screen_capture_denied")
        self._require_observation()
        if self._stop.is_set():
            return self._result("standby")

        # Passing neither --out nor any input command keeps snapshots in native process memory.
        window_id = window["windowID"]
        frame = self._engine._run_native(
            ["capture-ocr", "--no-activate", "--window-id", str(window_id)], timeout=10.0,
        )
        if frame.get("ok") is not True:
            code = frame.get("error_code")
            if code in ("wechat_not_running", "no_window", "window_not_found"):
                return self._result("waiting_no_visible_window")
            return self._result("failed", error="screen_capture_denied" if code == "screen_capture_denied"
                                else "capture_failed")
        if frame.get("windowID") != window_id:
            return self._result("waiting_no_visible_window")
        self._require_observation()
        bounds = frame.get("windowBounds") or window["bounds"]
        width, height = float(bounds["width"]), float(bounds["height"])
        # Vision reports pixel coordinates. Both chat parsers use window points.
        elements = _window_point_elements(frame, bounds)
        rows = WeChatLiveInspector._cluster_session_rows(elements, WeChatLiveInspector._split_x(width), height)
        return self._result("running", visible=len(rows), unread=sum(bool(row["unreadBadge"]) for row in rows))

    def _sample_groups(self, targets: Tuple[str, ...], previous: Dict[str, Any]) -> Dict[str, Any]:
        self._require_observation(group_messages=True)
        status = self._engine._run_native(["status"], timeout=3.0)
        if status.get("ok") is not True:
            return self._result("failed", error="native_status_failed")
        if status.get("screenCaptureTrusted") is not True:
            return self._result("failed", error="screen_capture_denied")

        windows = status.get("windows") or []
        groups = []
        for target in targets:
            if self._stop.is_set():
                break
            last = previous.get(target, {})
            summary = {"target": target, "state": "waiting", "newMessages": last.get("newMessages", 0)}
            groups.append(summary)
            matches = [
                w for w in windows if w.get("windowID") and w.get("isMainWindow") is False
                and _chat_key(str(w.get("title") or "")) == _chat_key(target)
            ]
            if len(matches) != 1:
                previous[target] = summary
                if matches:
                    summary["state"] = "ambiguous"
                continue

            window = matches[0]
            window_id = window["windowID"]
            self._require_observation(group_messages=True)
            frame = self._engine._run_native(
                ["capture-ocr", "--no-activate", "--window-id", str(window_id)], timeout=10.0,
            )
            self._require_observation(group_messages=True)
            if self._stop.is_set():
                break
            if frame.get("ok") is not True:
                summary["state"] = {
                    "window_occluded": "not_capturable",
                    "window_not_shared": "not_shared",
                }.get(frame.get("error_code"), "unavailable")
                previous[target] = summary
                continue
            if frame.get("windowID") != window_id or _chat_key(str(frame.get("windowTitle") or "")) != _chat_key(target):
                previous[target] = summary
                continue
            if not frame.get("elements"):
                summary["state"] = "unavailable"
                previous[target] = summary
                continue

            bounds = frame.get("windowBounds") or window["bounds"]
            structured = self._engine.inspector.extract_structured_bubbles({
                **frame, "isMainWindow": False, "splitX": 0.0,
                "elements": _window_point_elements(frame, bounds),
            }, bounds=bounds)
            visible = [
                (b.get("direction"), str(b.get("sender") or "").strip(), str(b.get("text") or "").strip())
                for b in structured.get("bubbles") or [] if str(b.get("text") or "").strip()
            ]
            summary.update(state="listening", visibleMessages=len(visible))
            if last.get("windowID") == window_id:
                old = last.get("visible") or []
                overlap = next((n for n in range(min(len(visible), len(old)), 0, -1)
                                if visible[:n] == old[-n:]), 0)
                if last.get("latestMessage"):
                    summary["latestMessage"] = last["latestMessage"]
                if overlap:
                    new_messages = [(sender, text) for direction, sender, text in visible[overlap:]
                                    if direction == "peer"]
                    if new_messages:
                        sender, text = new_messages[-1]
                        summary["newMessages"] += len(new_messages)
                        summary["latestMessage"] = {"sender": sender[:80], "text": text[:240]}
            previous[target] = {**summary, "windowID": window_id, "visible": visible}

        is_readable = any(group["state"] == "listening" for group in groups)
        return {**self._result("running" if is_readable else "waiting_for_groups"), "groups": groups}

    def _run(self, targets: Tuple[str, ...]) -> None:
        previous: Dict[str, Any] = {}
        try:
            while not self._stop.is_set():
                revoked = False
                try:
                    sample = self._sample_groups(targets, previous) if targets else self._sample()
                except StudioPluginUnauthorizedError:
                    sample = self._result("failed", error="authorization_required")
                    revoked = True
                except Exception:
                    # Native output and raw exceptions can contain unrelated messages.
                    sample = self._result("failed", error="capture_failed")
                if targets and "groups" not in sample:
                    sample["groups"] = []
                    previous.clear()
                with self._lock:
                    if self._stop.is_set():
                        break
                    self._state.update(sample, checks=self._state["checks"] + 1,
                                       lastCheckedAt=datetime.now(timezone.utc).isoformat(),
                                       running=not revoked)
                if revoked or self._stop.wait(self._interval):
                    break
        finally:
            with self._lock:
                if self._stop.is_set():
                    self._state["state"] = "standby"
                self._state["running"] = False
                self._worker = None
