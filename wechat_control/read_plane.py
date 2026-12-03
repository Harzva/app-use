"""Step 3 — independent three-layer read plane for WeChatBot.

Layer 0  WeChatWalWatcher          WAL stat triggers + non-blocking tail-edge dhash confirmation
Layer 1  WhaleWebhookReadBackend   POST /webhook/wechat -> process-local queue (idempotent)
         LocalSQLiteReadBackend    stdlib sqlite3 read-only decrypted mirror
Layer 2  VisionDaemonReadBackend   resident Swift JSONL daemon + in-memory RGB/.accurate OCR

Design contract: synthesis.md section 1 + section 5 Step 3. This module is pure Python and
never touches the WeChat process, SIP, or credentials. OCR stays native Retina + Vision
``.accurate`` + ``["zh-Hans", "en-US"]``; no ``.fast`` and no PNG/sips on the hot path.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import re
import select
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Tuple, runtime_checkable
from urllib.parse import quote

DEFAULT_BINARY = Path(
    os.environ.get("WECHAT_VISION_BINARY")
    or str(Path(__file__).resolve().parent.parent / "bin" / "wechat-vision-ax")
)
DEFAULT_WAL_ROOT = Path(
    os.environ.get("WECHAT_WAL_ROOT")
    or str(Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files")
)
_decrypted_db_dir = os.environ.get("WECHAT_DECRYPTED_DB_DIR")
DEFAULT_DECRYPTED_DB_DIR: Optional[Path] = Path(_decrypted_db_dir) if _decrypted_db_dir else None

_READ_PLANE_DISABLED = frozenset({"0", "off", "false", "no", "disabled"})

# NativeDaemonClient rotation defaults (Step 2 receipt measured +93.45 MB warm->final,
# oscillating high water 390 MB; first Vision OCR load adds ~85 MB). Overridable via env.
DEFAULT_DAEMON_RSS_DELTA_RESTART_MB = 128.0
DEFAULT_DAEMON_RSS_HIGH_WATER_MB = 420.0
DEFAULT_DAEMON_MAX_REQUESTS_BEFORE_RESTART = 200
DEFAULT_DAEMON_REQUEST_TIMEOUT_SECONDS = 3.0
# Warm-up RSS settles over the first few calls; do not rotate on early cold-start growth.
MIN_REQUESTS_BEFORE_ROTATION = 5
WEBHOOK_DEDUP_TTL_SECONDS = 24 * 60 * 60


def read_plane_enabled() -> bool:
    """WECHAT_READ_PLANE=0/off/false/no disables the new read plane (legacy path)."""
    return str(os.environ.get("WECHAT_READ_PLANE", "1")).strip().lower() not in _READ_PLANE_DISABLED


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


def _first(payload: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _cursor_number(cursor: Optional[str]) -> int:
    try:
        return int(str(cursor))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class ReadEvent:
    """Normalized event flowing out of any read backend."""

    source: str
    cursor: str
    account: str = ""
    msg_id: str = ""
    layer: int = 0
    kind: str = "message"
    control: bool = False
    timestamp: float = field(default_factory=time.time)
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "cursor": self.cursor,
            "account": self.account,
            "msgId": self.msg_id,
            "layer": self.layer,
            "kind": self.kind,
            "control": self.control,
            "timestamp": self.timestamp,
            "payload": self.payload,
        }


@runtime_checkable
class ReadBackend(Protocol):
    def poll_events(self, since_cursor: Optional[str]) -> List[ReadEvent]:
        ...

    def health(self) -> Dict[str, Any]:
        ...


# ---------------------------------------------------------------------------
# Layer 1 — Whale webhook (process-local singleton, idempotent watermark)
# ---------------------------------------------------------------------------

class WhaleWebhookReadBackend:
    """First-class receiver for ``POST /webhook/wechat``.

    Authentication is *never* handled here: ``mcp_server._security_gate()`` has already
    enforced ``X-Bot-Token`` with ``hmac.compare_digest`` (503 when unconfigured, 401 when
    missing). This class only does business logic: normalize, dedupe by
    ``(account, msg_id)``, enqueue into a thread-safe queue and expose via ``poll_events``.
    """

    MAX_REPLAY = 512

    def __init__(self, *, dedup_ttl_seconds: float = WEBHOOK_DEDUP_TTL_SECONDS,
                 now_fn: Callable[[], float] = time.time,
                 store_path: Optional[Path] = None) -> None:
        self._queue: "queue.Queue[ReadEvent]" = queue.Queue(maxsize=4096)
        self._recent: deque = deque(maxlen=self.MAX_REPLAY)
        self._seen: Dict[Tuple[str, str], Tuple[float, str]] = {}
        self._watermarks: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._next_cursor = 0
        self._now = now_fn
        self.dedup_ttl_seconds = max(0.0, float(dedup_ttl_seconds))
        self._counters = {"accepted": 0, "duplicate": 0, "ignored": 0, "invalid": 0}
        self._last_enqueue_at = 0.0
        self.store_path: Optional[Path] = Path(store_path) if store_path else None
        if self.store_path is not None:
            self._load_store()

    def _load_store(self) -> None:
        if self.store_path is None or not self.store_path.is_file():
            return
        try:
            lines = [ln.strip() for ln in self.store_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            return
        for ln in lines[-self.MAX_REPLAY:]:
            try:
                raw = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(raw, dict):
                continue
            cursor = str(raw.get("cursor") or "")
            account = str(raw.get("account") or "")
            msg_id = str(raw.get("msgId") or raw.get("msg_id") or "")
            payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
            ts = float(raw.get("timestamp") or 0.0)
            if not cursor or not account or not msg_id:
                continue
            ev = ReadEvent(
                source=str(raw.get("source") or "whale_webhook"),
                cursor=cursor,
                account=account,
                msg_id=msg_id,
                layer=int(raw.get("layer") or 1),
                kind=str(raw.get("kind") or "message"),
                control=bool(raw.get("control", False)),
                timestamp=ts or self._now(),
                payload=payload,
            )
            self._recent.append(ev)
            self._seen[(account, msg_id)] = (ev.timestamp, cursor)
            self._watermarks[account] = cursor
            self._next_cursor = max(self._next_cursor, _cursor_number(cursor))
            self._last_enqueue_at = max(self._last_enqueue_at, ev.timestamp)

    def _persist_event(self, event: ReadEvent) -> None:
        if self.store_path is None:
            return
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            existing_count = 0
            if self.store_path.is_file():
                try:
                    existing_count = sum(
                        1 for ln in self.store_path.read_text(encoding="utf-8").splitlines() if ln.strip()
                    )
                except OSError:
                    existing_count = 0
            if existing_count >= self.MAX_REPLAY:
                tmp = self.store_path.with_name(f".{self.store_path.name}.{os.getpid()}.tmp")
                lines = [json.dumps(ev.to_dict(), ensure_ascii=False) for ev in self._recent]
                tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
                os.replace(tmp, self.store_path)
            else:
                with self.store_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
        except OSError:
            pass

    @staticmethod
    def _event_to_feed_item(event: ReadEvent) -> Dict[str, Any]:
        payload = event.payload if isinstance(event.payload, dict) else {}
        chat_title = str(payload.get("chatTitle") or "")
        sender = str(payload.get("sender") or "")
        account = str(event.account or payload.get("account") or "")
        return {
            "ts": float(event.timestamp),
            "who": sender or account,
            "target": chat_title or account,
            "chatTitle": chat_title,
            "account": account,
            "text": str(payload.get("text") or ""),
            "role": "user",
            "chatType": str(payload.get("chatType") or ""),
            "source": "whale_webhook",
            "layer": 1,
            "msgId": str(event.msg_id or ""),
            "atMe": bool(payload.get("atMe", False)),
        }

    def recent_messages(self, limit: int = 30) -> List[Dict[str, Any]]:
        cap = max(1, int(limit))
        with self._lock:
            items = [self._event_to_feed_item(ev) for ev in reversed(self._recent)]
        return items[:cap]

    def enqueue(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Accept one webhook body. Duplicate msg_ids return an explicit idempotent result."""
        if not isinstance(payload, dict):
            return {"ok": False, "status": "invalid_payload", "error_code": "json_object_required",
                    "duplicate": False}
        account = _first(payload, "account", "wxid", "account_id", "accountId", "from",
                         "talker", "chat", "chatroom", "room",
                         "chat_id", "chatId", "user_id", "sender_id", "senderId")
        msg_id = _first(payload, "msg_id", "msgId", "message_id", "messageId", "id", "eventId")
        if not account or not msg_id:
            with self._lock:
                self._counters["invalid"] += 1
            return {"ok": False, "status": "invalid_payload", "error_code": "account_and_msg_id_required",
                    "duplicate": False}
        text = _first(payload, "text", "content", "message", "body", "preview", "snippet")
        if not text:
            with self._lock:
                self._counters["ignored"] += 1
            return {"ok": True, "status": "ignored_empty", "duplicate": False,
                    "account": account, "msgId": msg_id}

        key = (account, msg_id)
        now = self._now()
        with self._lock:
            existing = self._seen.get(key)
            if existing is not None and now - existing[0] <= self.dedup_ttl_seconds:
                self._counters["duplicate"] += 1
                return {"ok": True, "status": "duplicate", "duplicate": True,
                        "account": account, "msgId": msg_id, "cursor": existing[1],
                        "error": "Idempotent watermark: message already accepted."}
            if len(self._seen) > 4096:
                self._seen = {k: v for k, v in self._seen.items()
                              if now - v[0] <= self.dedup_ttl_seconds}
            self._next_cursor += 1
            cursor = str(self._next_cursor)
            event = ReadEvent(
                source="whale_webhook", cursor=cursor, account=account, msg_id=msg_id,
                layer=1, kind="message", payload={
                    "text": text,
                    "sender": _first(payload, "sender", "from_user", "fromUser",
                                     "senderName", "nickname", "sender_id", "senderId", "user_id"),
                    "account": account,
                    "chatType": _first(payload, "chat_type", "chatType"),
                    "chatTitle": _first(payload, "chat_title", "chatTitle"),
                    "atMe": bool(payload.get("at_me", payload.get("atMe", False))),
                    "raw": payload,
                },
            )
            self._seen[key] = (now, cursor)
            self._watermarks[account] = cursor
            self._counters["accepted"] += 1
            self._last_enqueue_at = now
            self._recent.append(event)
            self._persist_event(event)
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                # Queue is a notification channel; _recent still holds the event.
                pass
            return {"ok": True, "status": "accepted", "duplicate": False,
                    "account": account, "msgId": msg_id, "cursor": cursor}

    def poll_events(self, since_cursor: Optional[str] = None) -> List[ReadEvent]:
        fresh: List[ReadEvent] = []
        while True:
            try:
                fresh.append(self._queue.get_nowait())
            except queue.Empty:
                break
        with self._lock:
            fresh_cursors = {e.cursor for e in fresh}
            if since_cursor is None:
                selected = [e for e in fresh]
            else:
                threshold = _cursor_number(since_cursor)
                # Replay from the bounded recent window so a later cursor can still be
                # served even when another consumer drained the queue first.
                selected = [e for e in self._recent
                            if e.cursor not in fresh_cursors and _cursor_number(e.cursor) > threshold]
                selected.extend(e for e in fresh if _cursor_number(e.cursor) > threshold)
        seen = set()
        unique: List[ReadEvent] = []
        for event in sorted(selected, key=lambda e: _cursor_number(e.cursor)):
            if event.cursor in seen:
                continue
            seen.add(event.cursor)
            unique.append(event)
        return unique

    def health(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "available": True,
                "pending": self._queue.qsize(),
                "seen": len(self._seen),
                "watermarks": dict(self._watermarks),
                "counters": dict(self._counters),
                "dedupTtlSeconds": self.dedup_ttl_seconds,
                "lastEnqueueAt": self._last_enqueue_at,
            }


_WEBHOOK_SINGLETON: Optional[WhaleWebhookReadBackend] = None
_WEBHOOK_SINGLETON_LOCK = threading.Lock()


def get_webhook_backend() -> WhaleWebhookReadBackend:
    """Return the one process-local webhook queue (avoids competing queues)."""
    global _WEBHOOK_SINGLETON
    with _WEBHOOK_SINGLETON_LOCK:
        if _WEBHOOK_SINGLETON is None:
            _WEBHOOK_SINGLETON = WhaleWebhookReadBackend()
        return _WEBHOOK_SINGLETON


def set_webhook_backend(backend: Optional[WhaleWebhookReadBackend]) -> None:
    """Test/injection hook; passing None restores lazy default construction."""
    global _WEBHOOK_SINGLETON
    with _WEBHOOK_SINGLETON_LOCK:
        _WEBHOOK_SINGLETON = backend


# ---------------------------------------------------------------------------
# Layer 1 — local decrypted SQLite mirror (stdlib sqlite3 only)
# ---------------------------------------------------------------------------

class LocalSQLiteReadBackend:
    """Read-only mirror reader. No pysqlcipher3, no ``immutable=1``, no writes."""

    _TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    _MSG_SHARD_RE = re.compile(r"^Msg_[A-Za-z0-9_]+$")

    def __init__(self, db_dir: Optional[Path] = None, *, table: Optional[str] = None,
                 db_key: Optional[str] = None, limit: int = 200,
                 sqlcipher: Optional[str] = None) -> None:
        raw_dir = (
            db_dir
            if db_dir is not None
            else (os.environ.get("WECHAT_DECRYPTED_DB_DIR") or DEFAULT_DECRYPTED_DB_DIR)
        )
        self.db_dir = Path(raw_dir) if raw_dir else None
        self.table = str(table or os.environ.get("WECHAT_READ_SQLITE_TABLE") or "messages")
        self.db_key = db_key if db_key is not None else os.environ.get("WECHAT_DB_KEY")
        self.limit = max(1, int(limit))
        self._sqlcipher = sqlcipher
        self._last_error = ""
        self._db_cursors: Dict[str, int] = {}
        self._recent: deque = deque(maxlen=256)
        self._lock = threading.Lock()

    def reconfigure(
        self,
        db_dir: Optional[Path],
        table: Optional[str] = None,
        db_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        if table is not None and str(table).strip():
            clean_table = str(table).strip()
            if not self._TABLE_RE.fullmatch(clean_table):
                raise ValueError("invalid table name")
            self.table = clean_table
        self.db_dir = Path(db_dir) if db_dir else None
        if db_key is not None:
            self.db_key = db_key
        with self._lock:
            self._db_cursors.clear()
            self._last_error = ""
        return self.health()

    @staticmethod
    def ro_uri(path: Path) -> str:
        # Must stay exactly file:<path>?mode=ro — immutable=1 is explicitly forbidden.
        uri = "file:" + quote(str(path), safe="/") + "?mode=ro"
        if "immutable=" in uri:
            raise ValueError("immutable=1 is forbidden for the read plane")
        return uri

    def _databases(self) -> List[Path]:
        if self.db_dir is None or not self.db_dir.is_dir():
            return []
        return sorted([*self.db_dir.glob("*.db"), *self.db_dir.glob("*.sqlite")])

    def _connect(self, path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(self.ro_uri(path), uri=True, timeout=0.5)
        conn.execute("PRAGMA busy_timeout=500")
        conn.execute("PRAGMA query_only=ON")
        return conn

    def _resolve_table(self, conn: sqlite3.Connection) -> Optional[str]:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        tables = [str(r[0]) for r in rows if r and r[0] and self._TABLE_RE.fullmatch(str(r[0]))]
        if not tables:
            return None
        if self.table in tables:
            return self.table
        for candidate in ("messages", "MSG"):
            if candidate in tables:
                return candidate
        for name in sorted(tables):
            if self._MSG_SHARD_RE.fullmatch(name):
                return name
        return None

    @staticmethod
    def _extract_ts(record: Dict[str, Any]) -> float:
        for key in ("ts", "timestamp", "CreateTime", "create_time", "created_at"):
            val = record.get(key)
            if val is None or val == "":
                continue
            try:
                num = float(val)
                if num > 1e12:
                    num /= 1000.0
                if num > 0:
                    return num
            except (TypeError, ValueError):
                continue
        return time.time()

    @classmethod
    def _build_event(cls, path: Path, record: Dict[str, Any], *, via: str = "") -> ReadEvent:
        rowid = int(record.get("rowid") or 0)
        text = _first(record, "text", "content", "StrContent", "message", "body", "Des")
        sender = _first(record, "sender", "from_user", "fromUser", "StrTalker", "talker", "nickname", "account", "wxid")
        account = _first(record, "account", "wxid", "StrTalker", "talker", "chat", "chatroom")
        chat_title = _first(record, "chatTitle", "chat_title", "display_name", "remark", "StrTalker", "account")
        ts = cls._extract_ts(record)
        payload: Dict[str, Any] = {
            "db": path.name,
            "row": record,
            "text": text,
            "sender": sender,
            "account": account,
            "chatTitle": chat_title,
            "ts": ts,
        }
        if via:
            payload["via"] = via
        return ReadEvent(
            source="local_sqlite",
            cursor=str(rowid),
            layer=1,
            kind="message",
            account=account,
            msg_id=str(record.get("msg_id") or record.get("msgId") or record.get("MsgSvrID") or f"{path.stem}:{rowid}"),
            timestamp=ts,
            payload=payload,
        )

    def _rows_from_db(self, path: Path, since: int) -> List[ReadEvent]:
        if not self._TABLE_RE.fullmatch(self.table):
            raise ValueError("invalid table name")
        out: List[ReadEvent] = []
        conn = self._connect(path)
        try:
            table_name = self._resolve_table(conn)
            if not table_name:
                return []
            cur = conn.execute(
                f"SELECT rowid, * FROM {table_name} WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (since, self.limit),
            )
            columns = [d[0] for d in (cur.description or [])]
            for row in cur.fetchall():
                record = {str(columns[i]): row[i] for i in range(min(len(columns), len(row)))}
                out.append(self._build_event(path, record))
        finally:
            conn.close()
        return out

    def _rows_from_sqlcipher(self, path: Path, since: int) -> List[ReadEvent]:
        """Optional external CLI only when WECHAT_DB_KEY is configured; never import a C ext."""
        if not self.db_key:
            return []
        exe = self._sqlcipher or shutil.which("sqlcipher")
        if not exe:
            self._last_error = "sqlcipher_cli_unavailable"
            return []
        escaped_key = str(self.db_key).replace("'", "''")
        if not self._TABLE_RE.fullmatch(self.table):
            raise ValueError("invalid table name")
        script = (
            ".mode json\n"
            f"PRAGMA key = '{escaped_key}';\n"
            f"SELECT rowid, * FROM {self.table} WHERE rowid > {since} "
            f"ORDER BY rowid LIMIT {self.limit};\n"
        )
        try:
            completed = subprocess.run(
                [exe, "-batch", str(path)], input=script, capture_output=True,
                text=True, timeout=10.0, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._last_error = f"sqlcipher_cli_error: {type(exc).__name__}"
            return []
        if completed.returncode != 0:
            self._last_error = "sqlcipher_cli_failed"
            return []
        try:
            rows = json.loads(completed.stdout.strip() or "[]")
        except (ValueError, TypeError):
            self._last_error = "sqlcipher_cli_bad_json"
            return []
        out: List[ReadEvent] = []
        for record in rows if isinstance(rows, list) else []:
            out.append(self._build_event(path, record, via="sqlcipher_cli"))
        return out

    def poll_events(self, since_cursor: Optional[str] = None) -> List[ReadEvent]:
        explicit_since = _cursor_number(since_cursor) if since_cursor is not None else None
        events: List[ReadEvent] = []
        for path in self._databases():
            db_key = str(path)
            since = explicit_since if explicit_since is not None else self._db_cursors.get(db_key, 0)
            batch: List[ReadEvent] = []
            try:
                batch = self._rows_from_db(path, since)
            except sqlite3.Error as exc:
                if self.db_key:
                    batch = self._rows_from_sqlcipher(path, since)
                else:
                    self._last_error = f"sqlite_read_error: {type(exc).__name__}"
            except (ValueError, OSError) as exc:
                self._last_error = f"read_error: {type(exc).__name__}"
            if batch:
                max_rowid = max(_cursor_number(ev.cursor) for ev in batch)
                with self._lock:
                    self._db_cursors[db_key] = max(self._db_cursors.get(db_key, 0), max_rowid)
                    for ev in batch:
                        self._recent.append(ev)
                events.extend(batch)
        return events

    def recent_messages(self, limit: int = 30) -> List[Dict[str, Any]]:
        cap = max(1, int(limit))
        items: List[Dict[str, Any]] = []
        with self._lock:
            snapshot = list(reversed(self._recent))
        for ev in snapshot:
            p = ev.payload if isinstance(ev.payload, dict) else {}
            chat_title = str(p.get("chatTitle") or "")
            sender = str(p.get("sender") or "")
            account = str(ev.account or p.get("account") or "")
            items.append({
                "ts": float(p.get("ts") or ev.timestamp),
                "who": sender or account,
                "target": chat_title or account,
                "chatTitle": chat_title,
                "account": account,
                "text": str(p.get("text") or ""),
                "role": "user",
                "chatType": "",
                "source": "local_sqlite",
                "layer": 1,
                "msgId": str(ev.msg_id or ""),
                "db": str(p.get("db") or ""),
            })
            if len(items) >= cap:
                break
        return items

    def health(self) -> Dict[str, Any]:
        configured = bool(self.db_dir)
        databases = self._databases()
        probe = ""
        if databases:
            conn = None
            try:
                conn = self._connect(databases[0])
                conn.execute("SELECT 1").fetchone()
                probe = "ok"
            except sqlite3.Error as exc:
                probe = f"error:{type(exc).__name__}"
            finally:
                if conn is not None:
                    conn.close()
        available = bool(databases) and probe == "ok"
        if available:
            status = "ok"
        elif not configured or (self.db_dir is not None and not self.db_dir.is_dir()):
            status = "unconfigured"
        else:
            status = "error"
        return {
            "available": available,
            "configured": configured,
            "dbDir": str(self.db_dir) if self.db_dir else "",
            "status": status,
            "databases": [p.name for p in databases],
            "table": self.table,
            "uriMode": "file:<path>?mode=ro",
            "busyTimeoutMs": 500,
            "immutable": False,
            "pysqlcipher3": False,
            "externalSqlcipher": bool(self.db_key),
            "probe": probe,
            "lastError": self._last_error,
        }


# ---------------------------------------------------------------------------
# Layer 2 — resident Swift daemon client + vision backend
# ---------------------------------------------------------------------------

class NativeDaemonClient:
    """Serialized JSONL client with 3s hard timeout, restart and one-shot CLI fallback."""

    def __init__(self, binary_path: Optional[Path] = None, *,
                 timeout: Optional[float] = None,
                 rss_delta_restart_mb: Optional[float] = None,
                 rss_high_water_mb: Optional[float] = None,
                 max_requests_before_restart: Optional[int] = None,
                 now_fn: Callable[[], float] = time.monotonic) -> None:
        self.binary_path = Path(binary_path or DEFAULT_BINARY)
        self.timeout = float(timeout if timeout is not None else
                             _env_float("WECHAT_DAEMON_TIMEOUT_SECONDS",
                                        DEFAULT_DAEMON_REQUEST_TIMEOUT_SECONDS))
        self.rss_delta_restart_mb = float(
            rss_delta_restart_mb if rss_delta_restart_mb is not None else
            _env_float("WECHAT_DAEMON_RSS_DELTA_MB", DEFAULT_DAEMON_RSS_DELTA_RESTART_MB))
        self.rss_high_water_mb = float(
            rss_high_water_mb if rss_high_water_mb is not None else
            _env_float("WECHAT_DAEMON_RSS_HIGH_WATER_MB", DEFAULT_DAEMON_RSS_HIGH_WATER_MB))
        self.max_requests_before_restart = int(
            max_requests_before_restart if max_requests_before_restart is not None else
            _env_int("WECHAT_DAEMON_MAX_REQUESTS", DEFAULT_DAEMON_MAX_REQUESTS_BEFORE_RESTART))
        self._now = now_fn
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._baseline_rss_kb = 0
        self._requests = 0
        self._restarts = 0
        self._fallbacks = 0
        self._last_error = ""

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._proc is not None and self._proc.poll() is None,
                "pid": self._proc.pid if self._proc is not None else None,
                "requests": self._requests,
                "restarts": self._restarts,
                "cliFallbacks": self._fallbacks,
                "rssDeltaRestartMb": self.rss_delta_restart_mb,
                "rssHighWaterMb": self.rss_high_water_mb,
                "maxRequestsBeforeRestart": self.max_requests_before_restart,
                "lastError": self._last_error,
            }

    def _start(self) -> bool:
        try:
            self._proc = subprocess.Popen(
                [str(self.binary_path), "daemon"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            self._baseline_rss_kb = self._rss_kb()
            self._last_error = ""
            return True
        except OSError as exc:
            self._proc = None
            self._last_error = f"daemon_start_failed: {type(exc).__name__}"
            return False

    def _stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()  # daemon sees EOF and exits(0)
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except OSError:
                pass
        finally:
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe is not None and not getattr(pipe, "closed", True):
                        pipe.close()
                except OSError:
                    pass

    def _restart(self) -> bool:
        self._stop()
        self._restarts += 1
        return self._start()

    def _rss_kb(self) -> int:
        if self._proc is None:
            return 0
        try:
            result = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(self._proc.pid)],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            return int(result.stdout.strip().splitlines()[0].strip())
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            return 0

    def _maybe_rotate(self) -> None:
        rss = self._rss_kb()
        if rss <= 0:
            return
        if self._baseline_rss_kb <= 0:
            self._baseline_rss_kb = rss
        delta_mb = (rss - self._baseline_rss_kb) / 1024.0
        warming = self._requests < MIN_REQUESTS_BEFORE_ROTATION and rss / 1024.0 <= self.rss_high_water_mb
        if (not warming and delta_mb > self.rss_delta_restart_mb) or (
                rss / 1024.0 > self.rss_high_water_mb
                or self._requests >= self.max_requests_before_restart):
            self._restart()

    @staticmethod
    def _cli_args(command: str, options: Dict[str, Any], flags: Iterable[str]) -> List[str]:
        args = [command]
        flag_keys = {"no-activate", "inline-colors", "with-dhash", "with-chat-title"}
        for key, value in options.items():
            if key in flag_keys:
                if value:
                    args.append("--" + key)
            elif value not in (None, "", False):
                args.extend(["--" + str(key), str(value)])
        for flag in flags:
            option = "--" + str(flag)
            if option not in args:
                args.append(option)
        return args

    @staticmethod
    def _parse_cli_json(stdout: str) -> Dict[str, Any]:
        stripped = (stdout or "").strip()
        if not stripped:
            return {"ok": False, "error_code": "cli_no_output", "error": "no JSON line from CLI"}
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        decoder = json.JSONDecoder()
        lines = stdout.splitlines(keepends=True)
        offsets: List[int] = []
        pos = 0
        for line in lines:
            lstripped = line.lstrip()
            if lstripped.startswith("{"):
                offsets.append(pos + (len(line) - len(lstripped)))
            pos += len(line)
        if not offsets:
            return {"ok": False, "error_code": "cli_no_output", "error": "no JSON line from CLI"}
        last_dict: Optional[Dict[str, Any]] = None
        prev_end = 0
        for start in offsets:
            if start < prev_end:
                continue
            try:
                parsed, end = decoder.raw_decode(stdout, start)
                if isinstance(parsed, dict):
                    last_dict = parsed
                    prev_end = end
            except ValueError:
                continue
        if last_dict is not None:
            return last_dict
        return {"ok": False, "error_code": "cli_bad_json"}

    def _cli(self, command: str, options: Dict[str, Any], flags: Iterable[str]) -> Dict[str, Any]:
        args = [str(self.binary_path), *self._cli_args(command, options, flags)]
        try:
            completed = subprocess.run(
                args, capture_output=True, text=True,
                timeout=30.0 if command == "capture-ocr" else 10.0, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._last_error = f"cli_failed: {type(exc).__name__}"
            return {"ok": False, "error_code": "daemon_unavailable",
                    "error": "resident daemon unavailable and CLI fallback failed"}
        result = self._parse_cli_json(completed.stdout)
        if result.get("error_code") in {"cli_no_output", "cli_bad_json"}:
            return result
        if isinstance(result, dict):
            result["daemonFallback"] = True
        return result

    def request(self, command: str, options: Optional[Dict[str, Any]] = None,
                flags: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        options = dict(options or {})
        flag_list = list(flags or [])
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            if self._proc is not None:
                payload = {"command": command, "options": options}
                if flag_list:
                    payload["flags"] = flag_list
                try:
                    assert self._proc.stdin is not None and self._proc.stdout is not None
                    self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    self._proc.stdin.flush()
                    ready, _, _ = select.select([self._proc.stdout], [], [], self.timeout)
                    if not ready:
                        self._last_error = "daemon_timeout"
                        self._restart()
                    else:
                        raw = self._proc.stdout.readline()
                        if not raw.strip():
                            self._last_error = "daemon_eof"
                            self._restart()
                        else:
                            try:
                                result = json.loads(raw.strip())
                            except ValueError:
                                result = {"ok": False, "error_code": "daemon_bad_json"}
                            if isinstance(result, dict):
                                self._requests += 1
                                self._maybe_rotate()
                                return result
                except (BrokenPipeError, OSError, ValueError) as exc:
                    self._last_error = f"daemon_io_error: {type(exc).__name__}"
                    self._restart()
        self._fallbacks += 1
        return self._cli(command, options, flag_list)

    def close(self) -> None:
        with self._lock:
            self._stop()


_SHARED_DAEMON_LOCK = threading.Lock()
_SHARED_DAEMON_CLIENTS: Dict[str, NativeDaemonClient] = {}


def get_shared_daemon_client(binary_path: Optional[Path] = None) -> NativeDaemonClient:
    """Return a process-wide resident NativeDaemonClient keyed by resolved binary path."""
    target = Path(binary_path or DEFAULT_BINARY).expanduser()
    try:
        key = str(target.resolve())
    except OSError:
        key = str(target)
    with _SHARED_DAEMON_LOCK:
        client = _SHARED_DAEMON_CLIENTS.get(key)
        if client is None:
            client = NativeDaemonClient(target)
            _SHARED_DAEMON_CLIENTS[key] = client
        return client


def close_shared_daemon_clients() -> None:
    """Close all shared resident daemon processes cleanly on interpreter shutdown."""
    with _SHARED_DAEMON_LOCK:
        clients = list(_SHARED_DAEMON_CLIENTS.values())
        _SHARED_DAEMON_CLIENTS.clear()
    for client in clients:
        try:
            client.close()
        except Exception:
            pass


atexit.register(close_shared_daemon_clients)


class VisionDaemonReadBackend:
    """Layer 2 reader; hot path is inline RGB + native-resolution Vision ``.accurate``."""

    HEALTH_CACHE_SECONDS = 5.0

    def __init__(self, *, client: Optional[NativeDaemonClient] = None,
                 binary_path: Optional[Path] = None, lease: Any = None,
                 inspector: Any = None, capture_fn: Optional[Callable[..., Dict[str, Any]]] = None,
                 window_title: str = "微信", region: str = "chat_pane",
                 timeout: float = 30.0) -> None:
        self.client = client or get_shared_daemon_client(binary_path)
        self.lease = lease
        self.inspector = inspector
        # Explicit capture_fn takes precedence; otherwise prefer inspector.capture_inline_ocr
        # (which routes through engine._run_native -> shared resident daemon in production
        # while honoring unit-test _run_native mocks) before direct client fallback.
        self.capture_fn = capture_fn
        self.window_title = window_title
        self.region = region
        self.timeout = timeout
        self._cursor = 0
        self._last_signature = ""
        self._last_error = ""
        self._health_cache: Dict[str, Any] = {}
        self._health_at = 0.0

    def capture_ocr(self, region: Optional[str] = None) -> Dict[str, Any]:
        """Native .accurate + inline RGB, zero PNG / zero sips on the hot path."""
        if self.lease is not None and getattr(self.lease, "active", False):
            return {"ok": False, "error_code": "write_lease_active", "skipped": True,
                    "error": "WAL/UI reader yields to an active write lease."}
        effective_region = region or self.region
        result: Dict[str, Any] = {}
        provider: Optional[Callable[..., Any]] = None
        if self.capture_fn is not None:
            provider = self.capture_fn
        elif self.inspector is not None and hasattr(self.inspector, "capture_inline_ocr"):
            provider = self.inspector.capture_inline_ocr
        if provider is not None:
            try:
                candidate = provider(
                    window_title=self.window_title,
                    region=effective_region,
                    timeout=self.timeout,
                )
                if isinstance(candidate, dict):
                    result = candidate
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._last_error = f"inline_inspector_error: {type(exc).__name__}"
                result = {}
        if not result.get("ok"):
            options = {
                "window-title": self.window_title,
                "region": effective_region,
                "no-activate": "1",
                "inline-colors": "1",
            }
            daemon_result = self.client.request(
                "capture-ocr", options, ["no-activate", "inline-colors"])
            if isinstance(daemon_result, dict):
                if daemon_result.get("ok"):
                    daemon_result["daemonCapture"] = True
                    result = daemon_result
                elif daemon_result.get("error_code") or not result:
                    result = daemon_result
        if not result.get("ok"):
            self._last_error = str(result.get("error_code") or result.get("error") or "capture_failed")
        return result

    def poll_events(self, since_cursor: Optional[str] = None) -> List[ReadEvent]:
        result = self.capture_ocr()
        error_code = str(result.get("error_code") or "")
        if result.get("skipped") or not result.get("ok"):
            if error_code and error_code != "write_lease_active":
                return [ReadEvent(
                    source="vision_daemon", cursor=f"err:{error_code}", layer=2,
                    kind="window_frozen", control=True, payload={
                        "errorCode": error_code, "error": result.get("error", ""),
                    })]
            return []
        elements = result.get("elements") or []
        signature = hashlib.sha256(json.dumps(elements, ensure_ascii=False, sort_keys=True,
                                              default=str).encode("utf-8")).hexdigest()
        if signature == self._last_signature:
            return []
        self._last_signature = signature
        events: List[ReadEvent] = []
        for element in elements:
            if not isinstance(element, dict):
                continue
            self._cursor += 1
            events.append(ReadEvent(
                source="vision_daemon", cursor=str(self._cursor), layer=2, kind="ocr_line",
                payload={"text": element.get("text", ""), "element": element},
            ))
        return events

    def health(self) -> Dict[str, Any]:
        now = time.monotonic()
        if self._health_cache and now - self._health_at < self.HEALTH_CACHE_SECONDS:
            return dict(self._health_cache)
        result = self.client.request("status")
        window_code = str(result.get("error_code") or "")
        available = bool(
            result.get("ok") and result.get("screen_capture_ok") and result.get("ax_ok")
            and not result.get("window_not_renderable")
        )
        health = {
            "available": available,
            "ok": bool(result.get("ok")),
            "screenCaptureOk": bool(result.get("screen_capture_ok")),
            "axOk": bool(result.get("ax_ok")),
            "windowNotRenderable": bool(result.get("window_not_renderable"))
            or window_code == "window_not_renderable",
            "windowRenderingStatus": result.get("windowRenderingStatus", ""),
            "errorCode": window_code,
            "nativeOcr": "vision.accurate+zh-Hans,en-US",
            "fastOcr": False,
            "daemon": self.client.stats(),
            "lastError": self._last_error,
        }
        self._health_cache = health
        self._health_at = now
        return dict(health)


# ---------------------------------------------------------------------------
# Layer 0 — WAL watcher with non-blocking tail-edge confirmation
# ---------------------------------------------------------------------------

class WeChatWalWatcher:
    """Cheap ``os.stat`` trigger over active WeChat account WAL files.

    No timer threads: the t+80ms / t+250..350ms tail-edge state machine advances on each
    ``poll_events`` call. A write lease suppresses all daemon/dhash work while held.
    """

    FIRST_PROBE_DELAY = 0.080
    TAIL_MIN_DELAY = 0.250
    TAIL_MAX_DELAY = 0.350
    FROZEN_LIMIT = 2
    EXCLUDED_ACCOUNTS = frozenset({"all_users", "wmpf"})

    def __init__(self, root: Optional[Path] = None, *, client: Any = None,
                 lease: Any = None, account_guard: Optional[Callable[..., Any]] = None,
                 refresh_interval: float = 10.0, heartbeat_interval: float = 15.0,
                 now_fn: Callable[[], float] = time.monotonic) -> None:
        self.root = Path(root or DEFAULT_WAL_ROOT)
        self.client = client
        self.lease = lease
        self.account_guard = account_guard
        self.refresh_interval = max(0.1, float(refresh_interval))
        self.heartbeat_interval = max(0.1, float(heartbeat_interval))
        self._now = now_fn
        self._snapshots: Dict[str, Dict[str, Tuple[int, int, int]]] = {}
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._active_accounts: List[str] = []
        self._current_account = ""
        self._last_refresh = 0.0
        self._last_heartbeat = 0.0
        self._last_dhash = ""
        self._frozen_counts: Dict[str, int] = {}
        self._events: deque = deque(maxlen=256)
        self._last_scan_cost_ms = 0.0
        self._cursor = 0
        self._daemon_error = ""
        self._dhash_initialized = False

    def _emit(self, *, kind: str, account: str = "", control: bool = False,
              payload: Optional[Dict[str, Any]] = None) -> ReadEvent:
        self._cursor += 1
        event = ReadEvent(
            source="wal_watcher", cursor=f"wal:{self._cursor}", account=account,
            layer=0, kind=kind, control=control, payload=payload or {},
        )
        self._events.append(event)
        return event

    def _discover(self) -> List[Path]:
        if not self.root.is_dir():
            return []
        found: List[Path] = []
        try:
            children = list(self.root.iterdir())
        except OSError:
            return []
        for child in children:
            if not child.is_dir() or child.name.strip().lower() in self.EXCLUDED_ACCOUNTS:
                continue
            if not (child / "db_storage" / "session").is_dir():
                continue
            found.append(child)
        return sorted(found, key=lambda p: p.name)

    @staticmethod
    def _safe_glob(directory: Path, pattern: str) -> List[Path]:
        for attempt in range(3):
            try:
                return list(directory.glob(pattern))
            except InterruptedError:
                if attempt == 2:
                    return []
                continue
            except OSError:
                return []
        return []

    @classmethod
    def _file_specs(cls, account_dir: Path) -> List[Path]:
        db = account_dir / "db_storage"
        specs: List[Path] = []
        session = db / "session"
        for name in ("session.db", "session.db-wal"):
            path = session / name
            try:
                if path.exists():
                    specs.append(path)
            except OSError:
                pass
        message = db / "message"
        shards = [p for p in sorted(cls._safe_glob(message, "message_*.db"))
                  if not p.name.startswith("message_fts")][:10]
        for shard in shards:
            specs.append(shard)
            wal = Path(str(shard) + "-wal")
            try:
                if wal.exists():
                    specs.append(wal)
            except OSError:
                pass
        specs.extend(sorted(cls._safe_glob(message, "message_fts.db*")))
        materials = cls._safe_glob(message, "*.material")
        if materials:
            try:
                specs.append(max(materials, key=lambda p: p.stat().st_mtime_ns))
            except OSError:
                pass
        unique: List[Path] = []
        seen = set()
        for path in specs:
            key = str(path)
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return unique

    @staticmethod
    def _stat_tuple(path: Path) -> Optional[Tuple[int, int, int]]:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def _snapshot(self, account_dir: Path) -> Dict[str, Tuple[int, int, int]]:
        snap: Dict[str, Tuple[int, int, int]] = {}
        for path in self._file_specs(account_dir):
            value = self._stat_tuple(path)
            if value is not None:
                snap[str(path)] = value
        return snap

    def _refresh(self, now: float) -> None:
        started = time.monotonic()
        accounts = self._discover()
        active = [p.name for p in accounts]
        previous = set(self._active_accounts)
        current = set(active)
        switched = bool(previous) and previous != current and (
            (current - previous) or (previous - current))
        self._active_accounts = active
        self._snapshots = {p.name: self._snapshot(p) for p in accounts}
        self._last_refresh = now
        if self._last_heartbeat == 0.0:
            self._last_heartbeat = now
        self._last_scan_cost_ms = (time.monotonic() - started) * 1000.0
        self._files_scanned = sum(len(s) for s in self._snapshots.values())
        if switched:
            new_account = active[0] if active else ""
            payload = {"previousAccounts": sorted(previous), "activeAccounts": active,
                       "currentAccount": new_account,
                       "action": "suspend_auto_writes"}
            self._emit(kind="account_guard", account=new_account, control=True, payload=payload)
            if self.account_guard is not None:
                try:
                    self.account_guard(account=new_account)
                except TypeError:
                    self.account_guard()
                except Exception as exc:  # pragma: no cover - defensive boundary
                    self._daemon_error = f"account_guard_error: {type(exc).__name__}"

    def _dhash(self) -> str:
        if self.client is None:
            return "no_daemon"
        try:
            # WAL tail-edge and heartbeat probes must see the current frame. The native
            # daemon may cache duplicate ad-hoc dHash requests, while this monitor path
            # explicitly opts into a fresh capture for change detection.
            result = self.client.request("dhash-windows", {"app": "wechat", "fresh": True})
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._daemon_error = f"dhash_error: {type(exc).__name__}"
            return "dhash_error"
        if not result.get("ok"):
            code = str(result.get("error_code") or "dhash_failed")
            self._daemon_error = code
            return "err:" + code
        self._daemon_error = ""
        value = result.get("dhash")
        if value is None:
            windows = result.get("windows") or result.get("hashes") or []
            value = json.dumps(windows, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()

    def _arm(self, account: str, now: float) -> None:
        if account in self._pending:
            return
        self._pending[account] = {
            "first_at": now + self.FIRST_PROBE_DELAY,
            "tail_at": None,
            "dhash_before": self._last_dhash,
            "daemon_error": "",
        }

    def _advance(self, now: float) -> None:
        if self.lease is not None and getattr(self.lease, "active", False):
            return  # write lease held: no screenshots, defer all deadlines
        for account, state in list(self._pending.items()):
            if state["first_at"] is not None and now >= state["first_at"]:
                state["first_at"] = None
                current = self._dhash()
                if current != state["dhash_before"]:
                    self._emit(kind="wal_trigger", account=account, payload={
                        "phase": "first_probe", "dhash": current,
                    })
                    self._last_dhash = current
                    self._frozen_counts[account] = 0
                    self._pending.pop(account, None)
                    continue
                # UI frame still old: schedule the tail-edge recheck (no new thread).
                jitter = (self.TAIL_MIN_DELAY + self.TAIL_MAX_DELAY) / 2.0
                state["tail_at"] = now + jitter
            if state["tail_at"] is not None and now >= state["tail_at"]:
                current = self._dhash()
                self._last_dhash = current
                daemon_error = self._daemon_error
                self._pending.pop(account, None)
                if current != state["dhash_before"]:
                    self._frozen_counts[account] = 0
                    self._emit(kind="wal_trigger", account=account, payload={
                        "phase": "tail_edge", "dhash": current,
                    })
                    continue
                self._frozen_counts[account] = self._frozen_counts.get(account, 0) + 1
                if self._frozen_counts[account] >= self.FROZEN_LIMIT or daemon_error:
                    code = ("window_not_renderable"
                            if daemon_error == "window_not_renderable"
                            else "WINDOW_OCCLUDED_OR_FROZEN")
                    self._emit(kind="window_frozen", account=account, control=True, payload={
                        "errorCode": code, "daemonErrorCode": daemon_error,
                        "frozenChecks": self._frozen_counts[account],
                        "walAdvanced": True,
                    })

    def _heartbeat(self, now: float) -> None:
        digest = self._dhash()
        self._last_dhash = digest
        self._last_heartbeat = now
        payload = {"dhash": digest, "intervalSeconds": self.heartbeat_interval}
        if self._daemon_error:
            payload["errorCode"] = self._daemon_error
        self._emit(kind="heartbeat", control=True, payload=payload)

    def poll_events(self, since_cursor: Optional[str] = None) -> List[ReadEvent]:
        now = self._now()
        if now - self._last_refresh >= self.refresh_interval or not self._snapshots:
            self._refresh(now)
        if (not self._dhash_initialized
                and (self.lease is None or not getattr(self.lease, "active", False))):
            self._last_dhash = self._dhash()
            self._dhash_initialized = True
        for account, previous in list(self._snapshots.items()):
            current = self._snapshot(self.root / account)
            changed = any(
                previous.get(path) != value for path, value in current.items()
            ) or any(path not in current for path in previous)
            self._snapshots[account] = current
            if changed:
                newest = max((v[0] for v in current.values()), default=0)
                if newest:
                    self._current_account = account
                self._arm(account, now)
        if now - self._last_heartbeat >= self.heartbeat_interval:
            self._heartbeat(now)
        self._advance(now)
        threshold = _cursor_number(since_cursor.split(":", 1)[-1]) if since_cursor else 0
        return [event for event in self._events if _cursor_number(event.cursor.split(":", 1)[-1]) > threshold]

    def health(self) -> Dict[str, Any]:
        return {
            "available": True,
            "root": str(self.root),
            "activeAccounts": list(self._active_accounts),
            "currentAccount": self._current_account,
            "watchedFiles": int(getattr(self, "_files_scanned", sum(len(s) for s in self._snapshots.values()))),
            "pendingAccounts": sorted(self._pending),
            "frozenAccounts": {k: v for k, v in self._frozen_counts.items() if v},
            "leaseActive": bool(self.lease is not None and getattr(self.lease, "active", False)),
            "lastScanCostMs": self._last_scan_cost_ms,
            "daemonError": self._daemon_error,
        }


# ---------------------------------------------------------------------------
# Router and default wiring
# ---------------------------------------------------------------------------

class ReadPlaneRouter:
    """Priority routing: Layer 0 controls, then first healthy layer with messages.

    Control events (accountGuard / frozen window / heartbeat / errors) from every layer are
    always surfaced; message events are taken from the highest-priority healthy layer only.
    """

    def __init__(self, backends: Optional[Iterable[Tuple[int, ReadBackend]]] = None,
                 *, account_guard: Optional[Callable[..., Any]] = None) -> None:
        self._backends: List[Tuple[int, str, ReadBackend]] = []
        self._backend_cursors: Dict[str, str] = {}
        self.account_guard = account_guard
        for item in backends or []:
            self.register(*item)

    def register(self, layer: int, backend: ReadBackend, *, name: str = "") -> None:
        entry = (int(layer), name or type(backend).__name__, backend)
        self._backends.append(entry)
        self._backends.sort(key=lambda item: item[0])

    @property
    def backends(self) -> List[Tuple[int, str, ReadBackend]]:
        return list(self._backends)

    @staticmethod
    def _advance_cursor(current: Optional[str], events: List[ReadEvent]) -> Optional[str]:
        best = current
        best_num = _cursor_number(str(current).split(":", 1)[-1]) if current is not None else -1
        for ev in events:
            cur = str(ev.cursor or "")
            if not cur:
                continue
            num = _cursor_number(cur.split(":", 1)[-1])
            if best is None or num > best_num:
                best = cur
                best_num = num
        return best

    def poll_events(self, since_cursor: Optional[str] = None) -> List[ReadEvent]:
        controls: List[ReadEvent] = []
        messages: List[ReadEvent] = []
        seen = set()
        has_layer0 = any(layer == 0 for layer, _, _ in self._backends)
        wal_triggered = False
        first_poll = since_cursor is None
        winning_message_layer: Optional[int] = None
        for layer, name, backend in self._backends:
            try:
                status = backend.health()
            except Exception as exc:
                status = {"available": False, "error": type(exc).__name__}
            if status and status.get("available") is False:
                if status.get("status") != "unconfigured":
                    controls.append(ReadEvent(
                        source=name, cursor=f"health:{name}", layer=layer, kind="backend_degraded",
                        control=True, payload={"error": status.get("error", ""),
                                               "lastError": status.get("lastError", "")},
                    ))
                continue
            if layer == 2 and has_layer0 and not wal_triggered and not first_poll:
                # Layer 2 is expensive (~1s .accurate OCR): only run on a WAL trigger,
                # the 15s heartbeat, or the first poll. This is the read/write gating.
                continue
            eff_cursor = since_cursor if since_cursor is not None else self._backend_cursors.get(name)
            try:
                events = backend.poll_events(eff_cursor) or []
            except Exception as exc:
                controls.append(ReadEvent(
                    source=name, cursor=f"poll:{name}:{type(exc).__name__}",
                    layer=layer, kind="backend_error", control=True,
                    payload={"error": f"{type(exc).__name__}: {exc}"},
                ))
                continue
            if since_cursor is None and events:
                updated = self._advance_cursor(self._backend_cursors.get(name), events)
                if updated is not None:
                    self._backend_cursors[name] = updated
            if layer == 0 and any(
                e.kind in {"wal_trigger", "heartbeat"} for e in events
            ):
                wal_triggered = True
            for event in events:
                key = (event.source, event.cursor)
                if key in seen:
                    continue
                seen.add(key)
                if event.control:
                    controls.append(event)
                elif winning_message_layer is None or layer == winning_message_layer:
                    winning_message_layer = layer
                    messages.append(event)
        return sorted(controls + messages, key=lambda e: _cursor_number(e.cursor))

    def poll_control_events(self, since_cursor: Optional[str] = None) -> List[ReadEvent]:
        """Cheap Layer 0 control poll. Never drains Layer 1 webhooks or invokes Layer 2 OCR."""
        controls: List[ReadEvent] = []
        seen = set()
        for layer, name, backend in self._backends:
            if layer != 0:
                continue
            try:
                status = backend.health()
            except Exception as exc:
                status = {"available": False, "error": type(exc).__name__}
            if status and status.get("available") is False:
                continue
            eff_cursor = since_cursor if since_cursor is not None else self._backend_cursors.get(name)
            try:
                events = backend.poll_events(eff_cursor) or []
            except Exception as exc:
                controls.append(ReadEvent(
                    source=name, cursor=f"poll:{name}:{type(exc).__name__}",
                    layer=layer, kind="backend_error", control=True,
                    payload={"error": f"{type(exc).__name__}: {exc}"},
                ))
                continue
            if since_cursor is None and events:
                updated = self._advance_cursor(self._backend_cursors.get(name), events)
                if updated is not None:
                    self._backend_cursors[name] = updated
            for event in events:
                key = (event.source, event.cursor)
                if key not in seen:
                    seen.add(key)
                    controls.append(event)
        return controls

    def poll_layer1_messages(self) -> List[ReadEvent]:
        """Poll all healthy Layer 1 backends with isolated per-backend cursors."""
        messages: List[ReadEvent] = []
        seen = set()
        for layer, name, backend in self._backends:
            if layer != 1:
                continue
            try:
                status = backend.health()
            except Exception:
                continue
            if status and status.get("available") is False:
                continue
            eff_cursor = self._backend_cursors.get(name)
            try:
                events = backend.poll_events(eff_cursor) or []
            except Exception:
                continue
            if events:
                updated = self._advance_cursor(eff_cursor, events)
                if updated is not None:
                    self._backend_cursors[name] = updated
            for event in events:
                if event.control:
                    continue
                key = (event.source, event.cursor)
                if key not in seen:
                    seen.add(key)
                    messages.append(event)
        return sorted(messages, key=lambda e: _cursor_number(e.cursor))

    def recent_messages(self, limit: int = 50) -> List[Dict[str, Any]]:
        cap = max(1, int(limit))
        merged: List[Dict[str, Any]] = []
        for layer, _, backend in self._backends:
            if layer != 1 or not hasattr(backend, "recent_messages"):
                continue
            try:
                merged.extend(backend.recent_messages(cap) or [])  # type: ignore[attr-defined]
            except Exception:
                continue
        merged.sort(key=lambda item: float(item.get("ts") or 0.0), reverse=True)
        return merged[:cap]

    def capture_ocr(self, region: str = "full") -> Dict[str, Any]:
        for layer, _, backend in self._backends:
            if layer != 2 or not hasattr(backend, "capture_ocr"):
                continue
            try:
                if backend.health().get("available") is False:
                    continue
            except Exception:
                continue
            return backend.capture_ocr(region=region)  # type: ignore[attr-defined]
        return {"ok": False, "error_code": "no_vision_backend"}

    def health(self) -> Dict[str, Any]:
        layers: Dict[str, Any] = {}
        for layer, name, backend in self._backends:
            try:
                layers[f"L{layer}:{name}"] = backend.health()
            except Exception as exc:
                layers[f"L{layer}:{name}"] = {"available": False, "error": type(exc).__name__}
        return {"available": True, "layers": layers,
                "priority": [f"L{layer}:{name}" for layer, name, _ in self._backends]}


def build_default_router(
    *,
    engine: Any = None,
    wal_root: Optional[Path] = None,
    db_dir: Optional[Path] = None,
    binary_path: Optional[Path] = None,
    account_guard: Optional[Callable[..., Any]] = None,
) -> ReadPlaneRouter:
    """Wire all four readers with Layer 0/1/1/2 priority and a shared write lease."""
    lease = getattr(engine, "write_lease", None) if engine is not None else None
    guard = account_guard
    if guard is None and lease is not None and hasattr(lease, "fuse"):
        guard = lease.fuse
    resolved_binary = binary_path or (getattr(engine, "binary_path", None) if engine is not None else None)
    client = get_shared_daemon_client(resolved_binary)
    inspector = getattr(engine, "inspector", None) if engine is not None else None
    router = ReadPlaneRouter(account_guard=guard)
    router.register(0, WeChatWalWatcher(wal_root, client=client, lease=lease,
                                        account_guard=guard), name="wal_watcher")
    router.register(1, get_webhook_backend(), name="whale_webhook")
    sqlite_dir = db_dir if db_dir is not None else (os.environ.get("WECHAT_DECRYPTED_DB_DIR") or DEFAULT_DECRYPTED_DB_DIR)
    router.register(1, LocalSQLiteReadBackend(Path(sqlite_dir) if sqlite_dir else None), name="local_sqlite")
    router.register(2, VisionDaemonReadBackend(client=client, binary_path=resolved_binary,
                                               lease=lease, inspector=inspector), name="vision_daemon")
    return router


__all__ = [
    "ReadEvent", "ReadBackend", "ReadPlaneRouter", "WeChatWalWatcher",
    "WhaleWebhookReadBackend", "LocalSQLiteReadBackend", "VisionDaemonReadBackend",
    "NativeDaemonClient", "get_shared_daemon_client", "close_shared_daemon_clients",
    "get_webhook_backend", "set_webhook_backend",
    "build_default_router", "read_plane_enabled",
]
