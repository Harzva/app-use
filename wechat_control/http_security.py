"""Single-point P0 HTTP security gate for the local Web Control Console.

All request-boundary checks live here: Host allowlist (DNS-rebinding defence),
cross-site Origin/Referer rejection, browser simple-write CSRF blocking,
X-Bot-Token enforcement, request body size limits, response security headers,
error-message redaction and OCR image path containment.

The gate is intentionally fail-closed: a rejected request is never forwarded to
an endpoint handler, and no endpoint duplicates this logic.
"""

from __future__ import annotations

import hmac
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024
LARGE_BODY_MAX_BYTES = 25 * 1024 * 1024
MAX_ERROR_MESSAGE_CHARS = 200

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]", "0:0:0:0:0:0:0:1"})
LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "0:0:0:0:0:0:0:1"})
WKWEBVIEW_ORIGINS = frozenset({"file://", "capacitor://", "null"})
SIMPLE_WRITE_CONTENT_TYPES = frozenset({
    "text/plain",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif"})

BOT_TOKEN_ENV = "WECHAT_BOT_TOKEN"
ALLOWED_HOSTS_ENV = "WECHAT_HTTP_ALLOWED_HOSTS"
WEBHOOK_PATH = "/webhook/wechat"

_IMPORT_PATHS = frozenset({
    "/import-chatlog",
    "/api/import-chatlog-file",
    "/api/history-import",
})

_REDACTIONS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}", re.IGNORECASE), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{6,}", re.IGNORECASE), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(x-bot-token|api[_-]?key|access[_-]?token|secret|password|token)(\s*[:=]\s*[\"']?)[^\s\"'&,;]+"), r"\1\2[REDACTED]"),
)


@dataclass(frozen=True)
class SecurityDecision:
    ok: bool
    status: int = 200
    error_code: str = ""
    error: str = ""

    @classmethod
    def allow(cls) -> "SecurityDecision":
        return cls(ok=True)

    @classmethod
    def deny(cls, status: int, code: str, message: str) -> "SecurityDecision":
        return cls(ok=False, status=status, error_code=code, error=sanitize_error_message(message))


def sanitize_error_message(value: Any, *, max_chars: int = MAX_ERROR_MESSAGE_CHARS) -> str:
    """Return a single-line, secret-free error string no longer than 200 chars."""
    text = "" if value is None else str(value)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    text = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    limit = max(16, int(max_chars))
    if len(text) <= limit:
        return text
    marker = "...[truncated]"
    return text[: max(0, limit - len(marker))] + marker


def configured_bot_token(explicit: Optional[str] = None) -> Optional[str]:
    """Resolve the shared X-Bot-Token from an explicit arg or the environment."""
    token = explicit if explicit is not None else os.environ.get(BOT_TOKEN_ENV)
    token = str(token or "").strip()
    return token or None


def configured_extra_hosts(explicit: Optional[Iterable[str]] = None) -> frozenset:
    raw: Sequence[str]
    if explicit is not None:
        raw = [str(item) for item in explicit]
    else:
        raw = [item.strip() for item in os.environ.get(ALLOWED_HOSTS_ENV, "").split(",") if item.strip()]
    return frozenset(item.strip().lower() for item in raw if str(item).strip())


def token_matches(provided: Any, expected: Optional[str]) -> bool:
    """Constant-time comparison; never accept an unset token."""
    if expected is None:
        return False
    if provided is None:
        return False
    try:
        return hmac.compare_digest(str(provided).encode("utf-8"), str(expected).encode("utf-8"))
    except Exception:
        return False


def apply_security_headers() -> list[Tuple[str, str]]:
    """Headers attached to every HTTP response by the handler's single send path."""
    return [
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"),
        ("Cross-Origin-Opener-Policy", "same-origin"),
        ("Content-Security-Policy",
         "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
         "img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"),
    ]


def body_size_limit(path: str) -> int:
    """2MiB default; 25MiB only for plugin-market uploads and chatlog imports."""
    if str(path or "").startswith("/api/market/") or str(path or "") in _IMPORT_PATHS:
        return LARGE_BODY_MAX_BYTES
    return DEFAULT_MAX_BODY_BYTES


def is_allowed_ocr_path(
    image_path: Any,
    *,
    allowed_roots: Iterable[Any],
    require_image_suffix: bool = True,
) -> bool:
    """Contain /ocr image_path to snapshot/report/export/temp directories."""
    raw = str(image_path or "").strip()
    if not raw or "\x00" in raw:
        return False
    candidate = Path(raw).expanduser().resolve()
    if require_image_suffix and candidate.suffix.lower() not in IMAGE_SUFFIXES:
        return False
    for root in allowed_roots:
        try:
            root_resolved = Path(root).expanduser().resolve()
        except Exception:
            continue
        try:
            candidate.relative_to(root_resolved)
            return True
        except ValueError:
            continue
    return False


def default_ocr_roots(engine: Any) -> list[Path]:
    """Build the OCR allowlist roots from the engine's own directories."""
    roots: list[Path] = []
    inspector = getattr(engine, "inspector", None)
    for attr in ("snapshots_dir", "reports_dir"):
        value = getattr(inspector, attr, None)
        if value is not None:
            roots.append(Path(value))
    plugin_root = getattr(engine, "plugin_root", None)
    if plugin_root is not None:
        roots.append(Path(plugin_root) / "logs")
    exporter = getattr(engine, "article_exporter", None)
    export_root = getattr(exporter, "export_root", None)
    if export_root is not None:
        roots.append(Path(export_root))
    roots.append(Path(tempfile.gettempdir()))
    return roots


def _header_get(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    try:
        value = getter(name, "")
    except Exception:
        return ""
    return "" if value is None else str(value)


def _parse_origin(value: str) -> Optional[Tuple[str, str]]:
    """Return (scheme, netloc) for an origin-like header, else None."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.casefold() in WKWEBVIEW_ORIGINS or raw.startswith(("file://", "capacitor://")):
        return ("wkwebview", raw.casefold())
    raw = raw.rstrip("/")
    if "://" not in raw:
        return None
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return None
    return (parsed.scheme.casefold(), parsed.netloc.casefold())


def _netloc_allowed(netloc: str, *, host_header: str, server_port: Optional[int]) -> bool:
    """Only same-origin loopback netlocs are accepted (scheme is checked by caller)."""
    host = netloc.rsplit("@", 1)[-1]
    if host.startswith("["):
        hostname, sep, tail = host.partition("]")
        hostname = hostname + "]"
        port_text = tail.lstrip(":") if sep else ""
    else:
        hostname, sep, port_text = host.partition(":")
        if not sep:
            port_text = ""
    hostname = hostname.casefold()
    if hostname not in LOOPBACK_HOSTS:
        return False
    try:
        origin_port = int(port_text) if port_text else None
    except ValueError:
        return False
    if server_port is not None:
        if origin_port is None:
            # Some WKWebView builds omit the port; require the Host header to match instead.
            return host_header.casefold() in {
                f"{hostname}:{server_port}".casefold(), hostname.casefold(),
            }
        return origin_port == int(server_port)
    return origin_port is None or origin_port in (80, 443)


def check_http_request(
    request: Any = None,
    *,
    method: Optional[str] = None,
    path: Optional[str] = None,
    headers: Optional[Mapping[str, Any]] = None,
    client_ip: Optional[str] = None,
    server_port: Optional[int] = None,
    bot_token: Optional[str] = None,
    allowed_hosts: Optional[Iterable[str]] = None,
) -> SecurityDecision:
    """Validate a request before any endpoint handler runs.

    `request` may be a BaseHTTPRequestHandler-like object; explicit keyword
    fields override it. Pure-function tests can pass keywords only.
    """
    if request is not None:
        method = method if method is not None else str(getattr(request, "command", "") or "")
        path = path if path is not None else str(getattr(request, "path", "") or "")
        headers = headers if headers is not None else getattr(request, "headers", None)
        address = getattr(request, "client_address", None)
        client_ip = client_ip if client_ip is not None else (str(address[0]) if address else None)
        server = getattr(request, "server", None)
        server_port = server_port if server_port is not None else getattr(server, "server_port", None)
    path = urlparse(str(path or "")).path or "/"
    method = str(method or "").upper()
    host_header = _header_get(headers, "Host").strip()
    origin_header = _header_get(headers, "Origin").strip()
    referer_header = _header_get(headers, "Referer").strip()
    content_type = _header_get(headers, "Content-Type").split(";", 1)[0].strip().casefold()
    fetch_site = _header_get(headers, "Sec-Fetch-Site").strip().casefold()
    provided_token = _header_get(headers, "X-Bot-Token")
    configured = configured_bot_token(bot_token)
    extra_hosts = configured_extra_hosts(allowed_hosts)
    is_write = method in WRITE_METHODS

    # Webhook is a zero-UI read plane boundary: always require a token, even on loopback.
    if path == WEBHOOK_PATH:
        if configured is None:
            return SecurityDecision.deny(503, "webhook_token_not_configured",
                                         f"Webhook disabled: set {BOT_TOKEN_ENV} before accepting messages.")
        if not provided_token:
            return SecurityDecision.deny(401, "token_required", "X-Bot-Token is required for the webhook.")
        if not token_matches(provided_token, configured):
            return SecurityDecision.deny(403, "invalid_token", "Invalid X-Bot-Token.")

    # Host allowlist: prevents DNS rebinding to a local console.
    if not host_header:
        return SecurityDecision.deny(403, "local_origin_required", "Host header is required.")
    host_name = host_header.rsplit("@", 1)[-1].casefold()
    if host_name.startswith("["):
        host_name = host_name.split("]", 1)[0] + "]"
    else:
        host_name = host_name.split(":", 1)[0]
    host_ok = host_name in LOOPBACK_HOSTS or host_header.casefold() in extra_hosts
    if server_port is not None and host_header.casefold() in {
        f"127.0.0.1:{server_port}".casefold(), f"localhost:{server_port}".casefold(),
        f"[::1]:{server_port}".casefold(),
    }:
        host_ok = True
    if not host_ok:
        return SecurityDecision.deny(403, "local_origin_required", "Host is not allowed.")

    if fetch_site in {"cross-site", "same-site"}:
        return SecurityDecision.deny(403, "local_origin_required", "Cross-site fetch is not allowed.")

    is_loopback = str(client_ip or "").strip() in LOOPBACK_IPS
    wkwebview_origin = False
    if origin_header:
        parsed = _parse_origin(origin_header)
        if parsed is None:
            return SecurityDecision.deny(403, "local_origin_required", "Malformed Origin header.")
        if parsed[0] == "wkwebview":
            wkwebview_origin = True
            if is_write and content_type != "application/json":
                return SecurityDecision.deny(403, "csrf_blocked",
                                             "WKWebView writes require application/json.")
        elif parsed[0] not in ("http", "https"):
            return SecurityDecision.deny(403, "csrf_blocked", "Unsupported Origin scheme.")
        elif not _netloc_allowed(parsed[1], host_header=host_header, server_port=server_port):
            return SecurityDecision.deny(403, "local_origin_required", "Cross-site Origin is not allowed.")

    if referer_header:
        parsed_ref = _parse_origin(referer_header)
        if parsed_ref is None:
            return SecurityDecision.deny(403, "local_origin_required", "Malformed Referer header.")
        if parsed_ref[0] == "wkwebview":
            wkwebview_origin = True
            if is_write and content_type != "application/json":
                return SecurityDecision.deny(403, "csrf_blocked",
                                             "WKWebView writes require application/json.")
        elif parsed_ref[0] not in ("http", "https"):
            return SecurityDecision.deny(403, "csrf_blocked", "Unsupported Referer scheme.")
        elif not _netloc_allowed(parsed_ref[1], host_header=host_header, server_port=server_port):
            return SecurityDecision.deny(403, "local_origin_required", "Cross-site Referer is not allowed.")

    # Browser simple requests are CSRF-vector even with Origin: null (iframe sandbox).
    if is_write and content_type in SIMPLE_WRITE_CONTENT_TYPES and not token_matches(provided_token, configured):
        return SecurityDecision.deny(403, "csrf_blocked",
                                     "Browser simple write requests require a valid X-Bot-Token.")

    if is_write and not origin_header and not wkwebview_origin and content_type != "application/json":
        return SecurityDecision.deny(403, "csrf_blocked",
                                     "JSON content type or X-Bot-Token is required for writes.")

    if provided_token and not token_matches(provided_token, configured):
        return SecurityDecision.deny(403, "invalid_token", "Invalid X-Bot-Token.")

    if not is_loopback and path != WEBHOOK_PATH:
        if configured is None:
            return SecurityDecision.deny(503, "bot_token_not_configured",
                                         f"Remote access disabled: set {BOT_TOKEN_ENV}.")
        if not token_matches(provided_token, configured):
            if not provided_token:
                return SecurityDecision.deny(401, "token_required", "X-Bot-Token is required.")
            return SecurityDecision.deny(403, "invalid_token", "Invalid X-Bot-Token.")

    if is_write and not is_loopback and not token_matches(provided_token, configured):
        return SecurityDecision.deny(401, "token_required", "X-Bot-Token is required.")

    length_header = _header_get(headers, "Content-Length").strip()
    if length_header.isdigit():
        limit = body_size_limit(path)
        if int(length_header) > limit:
            return SecurityDecision.deny(413, "payload_too_large",
                                         f"Request body exceeds the {limit} byte limit.")

    return SecurityDecision.allow()
