"""Open Workflow Plugin Market Engine for WeChatBot App-Use Studio.

Supports:
- Official + community + local trust tiers (`official`, `community`, `local`)
- Built-in catalog source (`market_packs/index.json`) + custom HTTP/local sources
- Fail-closed zip validation (`ZIP_SLIP_BLOCKED`, symlink defense, manifest schema,
  workflow/runner path checks, secret/PII hygiene warnings)
- SHA-256 verification (`SHA256_MISMATCH`) & permission gate (`PERMISSION_APPROVAL_REQUIRED`)
- Atomic plugin install/upgrade, enable/disable toggling, clean uninstall
- Self-service workflow packaging into deterministic `.zip` bundles + `catalogEntry`
  + GitHub submission Markdown + optional local registry publishing
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import io
import json
import os
import posixpath
import re
import shutil
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .io_utils import atomic_write_json

PLUGIN_MANIFEST_SCHEMA = "wechatbot.workflow-plugin/1"
MARKET_INDEX_SCHEMA = "wechatbot.plugin-index/1"
MARKET_STATE_SCHEMA = "wechatbot.plugin-market-state/1"

VALID_TRUST_TIERS = ("official", "community", "local")
BUILTIN_SOURCE_ID = "official-default"
_SAFE_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SAFE_WF_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")

_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("OpenAI-style secret key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("GitHub personal access token", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    (
        "Hardcoded credential literal",
        re.compile(
            r"""(?i)(?:appsecret|api_key|apikey|access_token|secret_key)\s*[:=]\s*["'](?!\s*["'])(?!<)(?!\{\{)(?!YOUR_)(?!EXAMPLE)[^"'\s]{10,}["']"""
        ),
    ),
)

_TEXT_SCAN_EXTS = {
    ".json",
    ".md",
    ".txt",
    ".mjs",
    ".js",
    ".ts",
    ".py",
    ".yaml",
    ".yml",
    ".sh",
}

_MACHINE_STRIP_KEYS = {
    "createdAt",
    "updatedAt",
    "stats",
    "revisionHistory",
    "debugSessionId",
    "source",
    "pluginId",
    "pluginName",
    "pluginVersion",
    "readonlyTemplate",
    "storePath",
    "verificationStatus",
}


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_safe_plugin_id(value: str) -> bool:
    s = str(value or "").strip()
    return 2 <= len(s) <= 64 and bool(_SAFE_ID_RE.match(s))


def _is_safe_rel_path(rel_path: str) -> bool:
    if not isinstance(rel_path, str):
        return False
    raw = rel_path.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return False
    if raw.startswith("/") or raw.startswith("~"):
        return False
    parts = raw.split("/")
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False
    if ":" in parts[0]:
        return False
    norm = posixpath.normpath(raw)
    if norm.startswith("/") or norm == ".." or norm.startswith("../"):
        return False
    return True


def _slugify_kebab(text: str, fallback: str = "custom-plugin") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(text or "").strip().lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if len(cleaned) < 2:
        return fallback
    return cleaned[:64].strip("-") or fallback


def _default_http_fetch(url: str, timeout: float = 8.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "WeChatBot-WorkflowMarket/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _normalize_runners(raw_runners: Any) -> Tuple[Optional[Dict[str, Dict[str, Any]]], Optional[str]]:
    """Normalize manifest.runners (dict or list) into {runner_id: {id, runtime, entry, ...}}."""
    if raw_runners is None:
        return {}, None
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_runners, dict):
        for rid, item in raw_runners.items():
            rid_s = str(rid or "").strip()
            if not rid_s or not isinstance(item, dict):
                return None, f"Invalid runner entry for {rid!r}."
            entry = str(item.get("entry") or "").strip()
            runtime = str(item.get("runtime") or "node").strip().lower()
            if not _is_safe_rel_path(entry):
                return None, f"Unsafe runner entry path: {entry!r}"
            rec = dict(item)
            rec["id"] = rid_s
            rec["runtime"] = runtime
            rec["entry"] = entry
            out[rid_s] = rec
        return out, None
    if isinstance(raw_runners, list):
        for item in raw_runners:
            if not isinstance(item, dict):
                return None, "Runner list entries must be JSON objects."
            rid_s = str(item.get("id") or item.get("name") or "").strip()
            entry = str(item.get("entry") or "").strip()
            runtime = str(item.get("runtime") or "node").strip().lower()
            if not rid_s:
                return None, "Runner entry missing id."
            if not _is_safe_rel_path(entry):
                return None, f"Unsafe runner entry path: {entry!r}"
            rec = dict(item)
            rec["id"] = rid_s
            rec["runtime"] = runtime
            rec["entry"] = entry
            out[rid_s] = rec
        return out, None
    return None, "manifest.runners must be an object or array."


def _parse_version_tuple(version: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", str(version or ""))
    if not nums:
        return (0,)
    return tuple(int(x) for x in nums[:4])


def _is_update_available(catalog_version: str, installed_version: str) -> bool:
    c_ver = str(catalog_version or "").strip()
    i_ver = str(installed_version or "").strip()
    if not c_ver or not i_ver or c_ver == i_ver:
        return False
    c_tup = _parse_version_tuple(c_ver)
    i_tup = _parse_version_tuple(i_ver)
    if c_tup != i_tup:
        return c_tup > i_tup
    return c_ver != i_ver


def _strip_machine_metadata(workflow: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = copy.deepcopy(workflow)
    for k in _MACHINE_STRIP_KEYS:
        cleaned.pop(k, None)
    tapp = cleaned.get("targetApp")
    if isinstance(tapp, dict):
        app_path = str(tapp.get("appPath") or "")
        if app_path.startswith("/Users/") or app_path.startswith("/Volumes/"):
            tapp.pop("appPath", None)
    snap = cleaned.get("uiProfileSnapshot")
    if isinstance(snap, dict):
        for key in ("screenshotPath", "capturePath", "inspectFile"):
            snap.pop(key, None)
    steps = cleaned.get("steps")
    if isinstance(steps, list):
        for st in steps:
            if isinstance(st, dict):
                for key in ("screenshotPath", "lastDebugNote"):
                    st.pop(key, None)
    return cleaned


class WorkflowPluginMarket:
    """Manages discovery, validation, installation, lifecycle, and self-service packaging of workflow plugins."""

    def __init__(
        self,
        *,
        data_dir: Optional[Path] = None,
        app_use: Optional[Any] = None,
        repo_root: Optional[Path] = None,
        http_fetcher: Optional[Callable[[str, float], bytes]] = None,
    ) -> None:
        self.app_use = app_use
        if data_dir is not None:
            resolved_dir = Path(data_dir)
        elif app_use is not None and getattr(app_use, "store_path", None) is not None:
            resolved_dir = Path(app_use.store_path).parent
        else:
            resolved_dir = Path.home() / "Library" / "Application Support" / "WeChatBot" / "config"
        self.data_dir = resolved_dir
        self.plugins_dir = self.data_dir / "plugins"
        self.exports_dir = self.data_dir / "plugin_exports"
        self.state_path = self.data_dir / "plugin_market_state.json"

        if repo_root is not None:
            self.repo_root = Path(repo_root)
        else:
            self.repo_root = Path(__file__).resolve().parent.parent
        self.official_index_path = self.repo_root / "market_packs" / "index.json"
        self._http_fetcher = http_fetcher or _default_http_fetch
        self._lock = threading.RLock()
        self._state: Dict[str, Any] = self._load_state()

    # ------------------------------------------------------------------
    # Runtime Integrity (runner file hashes / epoch / authorization revision)
    # ------------------------------------------------------------------

    def _current_auth_revision(self) -> str:
        gate = getattr(getattr(self.app_use, "engine", None), "auth_gate", None)
        if gate is None:
            return "unavailable"
        try:
            state = gate.get_state()
        except Exception:
            return "unavailable"
        payload = {k: state.get(k) for k in ("authorized", "grantId", "capabilities", "updatedAt")}
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _runner_file_hashes(self, install_dir: Path, runners: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
        hashes: Dict[str, str] = {}
        for rid, runner in runners.items():
            entry = str(runner.get("entry") or "")
            if not _is_safe_rel_path(entry):
                continue
            candidate = (install_dir / entry).resolve()
            try:
                candidate.relative_to(install_dir.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                hashes[rid] = _sha256_file(candidate)
        return hashes

    def _next_plugin_epoch(self, pid: str) -> int:
        epochs = self._state.setdefault("pluginEpochs", {})
        value = int(epochs.get(pid) or 0) + 1
        epochs[pid] = value
        return value

    # ------------------------------------------------------------------
    # State Persistence
    # ------------------------------------------------------------------

    def _load_state(self) -> Dict[str, Any]:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    sources = data.get("sources") if isinstance(data.get("sources"), list) else []
                    installed = data.get("installed") if isinstance(data.get("installed"), dict) else {}
                    return {
                        "schema": MARKET_STATE_SCHEMA,
                        "sources": sources,
                        "installed": installed,
                    }
            except Exception:
                pass
        return {
            "schema": MARKET_STATE_SCHEMA,
            "sources": [],
            "installed": {},
        }

    def _save_state(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, self._state)

    def _builtin_source(self) -> Dict[str, Any]:
        return {
            "id": BUILTIN_SOURCE_ID,
            "name": "WeChatBot Official & Community Market",
            "url": str(self.official_index_path),
            "trustTier": "official",
            "builtin": True,
        }

    # ------------------------------------------------------------------
    # Registry Sources
    # ------------------------------------------------------------------

    def list_sources(self) -> Dict[str, Any]:
        with self._lock:
            custom = [dict(s) for s in (self._state.get("sources") or []) if isinstance(s, dict)]
        sources = [self._builtin_source(), *custom]
        return {"ok": True, "count": len(sources), "sources": sources}

    def add_source(
        self,
        url: str,
        *,
        name: str = "",
        source_id: str = "",
        trust_tier: str = "community",
    ) -> Dict[str, Any]:
        clean_url = str(url or "").strip()
        if not clean_url:
            return {"ok": False, "error_code": "INVALID_SOURCE_URL", "error": "Source url is required."}
        parsed = urllib.parse.urlparse(clean_url)
        is_http = parsed.scheme in ("http", "https") and bool(parsed.netloc)
        is_file_uri = parsed.scheme == "file"
        is_local = parsed.scheme == ""
        if not (is_http or is_file_uri or is_local):
            return {
                "ok": False,
                "error_code": "INVALID_SOURCE_URL",
                "error": f"Unsupported source URL scheme: {parsed.scheme}",
            }

        eff_tier = str(trust_tier or "community").strip().lower()
        if eff_tier not in VALID_TRUST_TIERS:
            return {
                "ok": False,
                "error_code": "INVALID_TRUST_TIER",
                "error": f"trust_tier must be one of {VALID_TRUST_TIERS}.",
            }

        eff_id = _slugify_kebab(source_id or name or parsed.netloc or Path(clean_url).stem, "custom-source")
        if eff_id == BUILTIN_SOURCE_ID:
            eff_id = "custom-official-mirror"

        entry = {
            "id": eff_id,
            "name": str(name or "").strip() or eff_id,
            "url": clean_url,
            "trustTier": eff_tier,
            "builtin": False,
            "addedAt": _utc_iso_now(),
        }
        with self._lock:
            existing = [
                dict(s)
                for s in (self._state.get("sources") or [])
                if isinstance(s, dict) and s.get("id") != eff_id
            ]
            existing.append(entry)
            self._state["sources"] = existing
            self._save_state()
        return {"ok": True, "source": entry, "sources": self.list_sources()["sources"]}

    def remove_source(self, source_id: str) -> Dict[str, Any]:
        sid = str(source_id or "").strip()
        if sid == BUILTIN_SOURCE_ID:
            return {
                "ok": False,
                "error_code": "CANNOT_REMOVE_BUILTIN_SOURCE",
                "error": "Cannot remove built-in official catalog source.",
            }
        with self._lock:
            before = list(self._state.get("sources") or [])
            after = [s for s in before if isinstance(s, dict) and s.get("id") != sid]
            removed = len(after) != len(before)
            self._state["sources"] = after
            self._save_state()
        return {"ok": True, "removed": removed, "sourceId": sid, "sources": self.list_sources()["sources"]}

    # ------------------------------------------------------------------
    # Catalog & Installed Listing
    # ------------------------------------------------------------------

    def _load_source_index(self, source: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        sid = str(source.get("id") or "")
        sname = str(source.get("name") or sid)
        surl = str(source.get("url") or "").strip()
        source_tier = str(source.get("trustTier") or "community").strip().lower()
        if source_tier not in VALID_TRUST_TIERS:
            source_tier = "community"

        try:
            parsed = urllib.parse.urlparse(surl)
            if parsed.scheme in ("http", "https"):
                raw_bytes = self._http_fetcher(surl, 8.0)
                data = json.loads(raw_bytes.decode("utf-8"))
                base_dir = None
            else:
                local_path = Path(urllib.parse.unquote(parsed.path)) if parsed.scheme == "file" else Path(surl)
                if local_path.is_dir():
                    local_path = local_path / "index.json"
                if not local_path.is_file():
                    if sid == BUILTIN_SOURCE_ID:
                        return [], {
                            "sourceId": sid,
                            "sourceName": sname,
                            "url": surl,
                            "message": f"Built-in market index not found at {local_path}",
                        }
                    raise FileNotFoundError(f"Catalog index not found: {local_path}")
                data = json.loads(local_path.read_text(encoding="utf-8"))
                base_dir = local_path.parent
        except Exception as exc:
            return [], {
                "sourceId": sid,
                "sourceName": sname,
                "url": surl,
                "error": str(exc),
                "message": f"Source {sid} unreachable or invalid: {exc}",
            }

        if isinstance(data, dict):
            raw_plugins = data.get("plugins")
            if raw_plugins is None:
                raw_plugins = data.get("entries")
            if not isinstance(raw_plugins, list):
                return [], {
                    "sourceId": sid,
                    "sourceName": sname,
                    "url": surl,
                    "message": f"Source {sid} index missing plugins array.",
                }
        elif isinstance(data, list):
            raw_plugins = data
        else:
            return [], {
                "sourceId": sid,
                "sourceName": sname,
                "url": surl,
                "message": f"Source {sid} index must be a JSON object or array.",
            }

        items: List[Dict[str, Any]] = []
        for entry in raw_plugins:
            if not isinstance(entry, dict):
                continue
            pid = str(entry.get("id") or "").strip()
            if not pid:
                continue
            item = dict(entry)
            entry_tier = str(item.get("trustTier") or source_tier).strip().lower()
            if entry_tier not in VALID_TRUST_TIERS:
                entry_tier = source_tier
            item["trustTier"] = entry_tier
            item["sourceId"] = sid
            item["sourceName"] = sname
            item["sourceUrl"] = surl
            dl = str(item.get("downloadUrl") or item.get("zipUrl") or "").strip()
            if dl:
                dl_parsed = urllib.parse.urlparse(dl)
                if dl_parsed.scheme in ("http", "https", "file"):
                    item["resolvedDownloadUrl"] = dl
                elif base_dir is not None:
                    item["resolvedDownloadUrl"] = str((base_dir / dl).resolve())
                elif parsed.scheme in ("http", "https"):
                    item["resolvedDownloadUrl"] = urllib.parse.urljoin(surl, dl)
                else:
                    item["resolvedDownloadUrl"] = dl
            items.append(item)
        return items, None

    def list_catalog(
        self,
        *,
        category: Optional[str] = None,
        trust_tier: Optional[str] = None,
        include_installed: bool = True,
    ) -> Dict[str, Any]:
        sources = self.list_sources()["sources"]
        with self._lock:
            installed_map = copy.deepcopy(self._state.get("installed") or {})

        warnings: List[Dict[str, Any]] = []
        merged: Dict[str, Dict[str, Any]] = {}
        for src in sources:
            entries, warn = self._load_source_index(src)
            if warn is not None:
                warnings.append(warn)
            for item in entries:
                pid = str(item.get("id") or "")
                if not pid or pid in merged:
                    continue
                merged[pid] = item

        if include_installed:
            for pid, rec in installed_map.items():
                if not isinstance(rec, dict) or pid in merged:
                    continue
                manifest = rec.get("manifest") if isinstance(rec.get("manifest"), dict) else {}
                wf_list = manifest.get("workflows") or []
                wf_names = [
                    str(w.get("name") or w.get("id") or w) if isinstance(w, dict) else str(w)
                    for w in wf_list
                ]
                merged[pid] = {
                    "id": pid,
                    "name": rec.get("name") or manifest.get("name") or pid,
                    "version": rec.get("version") or manifest.get("version") or "1.0.0",
                    "description": rec.get("description") or manifest.get("description") or "",
                    "author": rec.get("author") or manifest.get("author") or "",
                    "category": rec.get("category") or manifest.get("category") or "custom-workflow",
                    "trustTier": rec.get("trustTier") or manifest.get("trustTier") or "local",
                    "tags": manifest.get("tags") or [],
                    "permissions": rec.get("permissions") or manifest.get("permissions") or [],
                    "workflowCount": len(wf_list),
                    "workflows": wf_names,
                    "sizeBytes": rec.get("sizeBytes") or 0,
                    "sha256": rec.get("sha256") or "",
                    "sourceId": rec.get("sourceId") or "local-upload",
                    "sourceName": "Local Installed",
                }

        cat_filter = str(category or "").strip().lower()
        tier_filter = str(trust_tier or "").strip().lower()

        plugins_out: List[Dict[str, Any]] = []
        for pid, entry in merged.items():
            rec = installed_map.get(pid) if isinstance(installed_map.get(pid), dict) else None
            is_installed = rec is not None
            if not include_installed and is_installed:
                continue
            item = dict(entry)
            if rec is not None:
                inst_ver = str(rec.get("version") or "")
                cat_ver = str(item.get("version") or "")
                item["installed"] = True
                item["enabled"] = bool(rec.get("enabled", True))
                item["installedVersion"] = inst_ver
                item["updateAvailable"] = _is_update_available(cat_ver, inst_ver)
                item["grantedPermissions"] = list(rec.get("grantedPermissions") or [])
                if rec.get("trustTier") in VALID_TRUST_TIERS and not item.get("trustTier"):
                    item["trustTier"] = rec["trustTier"]
            else:
                item["installed"] = False
                item["enabled"] = False
                item["installedVersion"] = None
                item["updateAvailable"] = False
                item["grantedPermissions"] = []

            if cat_filter and cat_filter != "all":
                if str(item.get("category") or "").strip().lower() != cat_filter:
                    continue
            if tier_filter and tier_filter != "all":
                if str(item.get("trustTier") or "").strip().lower() != tier_filter:
                    continue
            plugins_out.append(item)

        return {
            "ok": True,
            "count": len(plugins_out),
            "plugins": plugins_out,
            "warnings": warnings,
            "sources": sources,
        }

    def list_installed(self) -> Dict[str, Any]:
        with self._lock:
            installed_map = copy.deepcopy(self._state.get("installed") or {})
        items = list(installed_map.values())
        return {
            "ok": True,
            "count": len(items),
            "plugins": items,
            "pluginsDir": str(self.plugins_dir),
            "statePath": str(self.state_path),
        }

    # ------------------------------------------------------------------
    # Validation & Security Gate
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_base64_zip(zip_base64: str) -> bytes:
        s = str(zip_base64 or "").strip()
        if s.startswith("data:") and ";base64," in s:
            s = s.split(";base64,", 1)[1].strip()
        return base64.b64decode(s, validate=True)

    @staticmethod
    def _zip_bytes_from_directory(src_dir: Path) -> Tuple[Optional[bytes], Optional[Dict[str, Any]]]:
        if not src_dir.is_dir():
            return None, {"ok": False, "error_code": "SOURCE_NOT_FOUND", "error": f"Directory not found: {src_dir}"}
        buf = io.BytesIO()
        files: List[Tuple[str, Path]] = []
        for root, dirs, filenames in os.walk(src_dir, followlinks=False):
            root_path = Path(root)
            for dname in list(dirs):
                dpath = root_path / dname
                if dpath.is_symlink():
                    return None, {
                        "ok": False,
                        "error_code": "ZIP_SLIP_BLOCKED",
                        "error": f"Symlink directory blocked in plugin directory: {dpath}",
                    }
                if dname in ("__pycache__", ".git", ".DS_Store"):
                    dirs.remove(dname)
            for fname in filenames:
                if fname == ".DS_Store":
                    continue
                fpath = root_path / fname
                if fpath.is_symlink():
                    return None, {
                        "ok": False,
                        "error_code": "ZIP_SLIP_BLOCKED",
                        "error": f"Symlink file blocked in plugin directory: {fpath}",
                    }
                rel = fpath.relative_to(src_dir).as_posix()
                files.append((rel, fpath))
        files.sort(key=lambda x: x[0])
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, fpath in files:
                zi = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
                zi.external_attr = (0o644 & 0xFFFF) << 16
                zf.writestr(zi, fpath.read_bytes())
        return buf.getvalue(), None

    def _validate_zip_bytes(self, raw_bytes: bytes) -> Dict[str, Any]:
        warnings: List[str] = []
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        size_bytes = len(raw_bytes)

        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "INVALID_ZIP",
                "error": f"Invalid zip archive: {exc}",
                "warnings": warnings,
            }

        with zf:
            infos = zf.infolist()
            if not infos:
                return {
                    "ok": False,
                    "error_code": "INVALID_ZIP",
                    "error": "Zip archive is empty.",
                    "warnings": warnings,
                }

            names_set = set()
            for info in infos:
                fname = info.filename
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    return {
                        "ok": False,
                        "error_code": "ZIP_SLIP_BLOCKED",
                        "error": f"Symlink entry blocked in zip: {fname}",
                        "warnings": warnings,
                    }
                if "\\" in fname or fname.startswith("/") or "\x00" in fname:
                    return {
                        "ok": False,
                        "error_code": "ZIP_SLIP_BLOCKED",
                        "error": f"Unsafe path blocked in zip: {fname}",
                        "warnings": warnings,
                    }
                stripped = fname.rstrip("/")
                if not stripped:
                    if not info.is_dir():
                        return {
                            "ok": False,
                            "error_code": "ZIP_SLIP_BLOCKED",
                            "error": f"Unsafe empty path in zip: {fname}",
                            "warnings": warnings,
                        }
                    continue
                parts = stripped.split("/")
                if ":" in parts[0] or any(p in ("..", "") for p in parts):
                    return {
                        "ok": False,
                        "error_code": "ZIP_SLIP_BLOCKED",
                        "error": f"Path traversal blocked in zip: {fname}",
                        "warnings": warnings,
                    }
                if not info.is_dir():
                    names_set.add(stripped)

            if "manifest.json" not in names_set:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": "Zip archive missing root manifest.json.",
                    "warnings": warnings,
                }

            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            except Exception as exc:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": f"Failed to parse manifest.json: {exc}",
                    "warnings": warnings,
                }

            if not isinstance(manifest, dict):
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": "manifest.json must be a JSON object.",
                    "warnings": warnings,
                }

            if manifest.get("schema") != PLUGIN_MANIFEST_SCHEMA:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": f"manifest.schema must be {PLUGIN_MANIFEST_SCHEMA!r}.",
                    "warnings": warnings,
                }

            plugin_id = str(manifest.get("id") or "").strip()
            if not _is_safe_plugin_id(plugin_id):
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": f"manifest.id must be safe kebab-case (2-64 lowercase alnum/hyphen): {plugin_id!r}.",
                    "warnings": warnings,
                }

            plugin_name = str(manifest.get("name") or "").strip()
            if not plugin_name:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": "manifest.name is required.",
                    "warnings": warnings,
                }

            version = str(manifest.get("version") or "").strip()
            if not version or "/" in version or "\\" in version or ".." in version:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": f"Invalid manifest.version: {version!r}.",
                    "warnings": warnings,
                }

            raw_tier = manifest.get("trustTier")
            if raw_tier is None:
                manifest = dict(manifest)
                manifest["trustTier"] = "community"
                warnings.append("manifest.trustTier missing; defaulted to 'community'.")
            else:
                tier_s = str(raw_tier).strip().lower()
                if tier_s not in VALID_TRUST_TIERS:
                    return {
                        "ok": False,
                        "error_code": "INVALID_MANIFEST",
                        "error": f"manifest.trustTier must be one of {VALID_TRUST_TIERS}, got {raw_tier!r}.",
                        "warnings": warnings,
                    }
                manifest = dict(manifest)
                manifest["trustTier"] = tier_s

            raw_workflows = manifest.get("workflows")
            if not isinstance(raw_workflows, list) or not raw_workflows:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": "manifest.workflows must be a non-empty array.",
                    "warnings": warnings,
                }

            parsed_workflows: List[Dict[str, Any]] = []
            seen_wf_ids = set()
            for wf_item in raw_workflows:
                if isinstance(wf_item, str):
                    wf_file = wf_item.strip()
                    declared_wf_id = ""
                elif isinstance(wf_item, dict):
                    wf_file = str(wf_item.get("file") or wf_item.get("path") or "").strip()
                    declared_wf_id = str(wf_item.get("id") or "").strip()
                else:
                    return {
                        "ok": False,
                        "error_code": "INVALID_MANIFEST",
                        "error": "Each manifest.workflows entry must be a string or object.",
                        "warnings": warnings,
                    }
                if not _is_safe_rel_path(wf_file):
                    return {
                        "ok": False,
                        "error_code": "ZIP_SLIP_BLOCKED" if ".." in wf_file or wf_file.startswith("/") else "INVALID_MANIFEST",
                        "error": f"Unsafe workflow file path in manifest: {wf_file!r}",
                        "warnings": warnings,
                    }
                if wf_file not in names_set:
                    return {
                        "ok": False,
                        "error_code": "INVALID_MANIFEST",
                        "error": f"Declared workflow file missing from archive: {wf_file}",
                        "warnings": warnings,
                    }
                try:
                    wf_obj = json.loads(zf.read(wf_file).decode("utf-8"))
                except Exception as exc:
                    return {
                        "ok": False,
                        "error_code": "INVALID_WORKFLOW_JSON",
                        "error": f"Workflow JSON parse failed ({wf_file}): {exc}",
                        "warnings": warnings,
                    }
                if not isinstance(wf_obj, dict) or not isinstance(wf_obj.get("steps"), list):
                    return {
                        "ok": False,
                        "error_code": "INVALID_WORKFLOW_JSON",
                        "error": f"Workflow {wf_file} must be a JSON object with a steps array.",
                        "warnings": warnings,
                    }
                wf_id = str(wf_obj.get("id") or declared_wf_id or "").strip()
                if not wf_id or not _SAFE_WF_ID_RE.match(wf_id):
                    return {
                        "ok": False,
                        "error_code": "INVALID_WORKFLOW_JSON",
                        "error": f"Invalid or missing workflow id in {wf_file}: {wf_id!r}",
                        "warnings": warnings,
                    }
                if wf_id in seen_wf_ids:
                    return {
                        "ok": False,
                        "error_code": "INVALID_WORKFLOW_JSON",
                        "error": f"Duplicate workflow id {wf_id!r} in plugin archive.",
                        "warnings": warnings,
                    }
                seen_wf_ids.add(wf_id)
                parsed_workflows.append(
                    {
                        "id": wf_id,
                        "name": str(wf_obj.get("name") or wf_id),
                        "file": wf_file,
                        "stepCount": len(wf_obj.get("steps") or []),
                    }
                )

            norm_runners, runner_err = _normalize_runners(manifest.get("runners"))
            if runner_err is not None or norm_runners is None:
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": runner_err or "Invalid runners specification.",
                    "warnings": warnings,
                }
            for rid, rinfo in norm_runners.items():
                entry_path = rinfo["entry"]
                if entry_path not in names_set:
                    return {
                        "ok": False,
                        "error_code": "INVALID_MANIFEST",
                        "error": f"Declared runner '{rid}' entry file missing from archive: {entry_path}",
                        "warnings": warnings,
                    }

            perms = manifest.get("permissions")
            if perms is not None and not isinstance(perms, list):
                return {
                    "ok": False,
                    "error_code": "INVALID_MANIFEST",
                    "error": "manifest.permissions must be an array of strings.",
                    "warnings": warnings,
                }
            if isinstance(perms, list):
                for p in perms:
                    if not isinstance(p, str) or not p.strip():
                        return {
                            "ok": False,
                            "error_code": "INVALID_MANIFEST",
                            "error": "manifest.permissions items must be non-empty strings.",
                            "warnings": warnings,
                        }

            # Basic secret/PII hygiene warning scan
            for arcname in sorted(names_set):
                ext = Path(arcname).suffix.lower()
                if ext not in _TEXT_SCAN_EXTS:
                    continue
                try:
                    info = zf.getinfo(arcname)
                    if info.file_size > 512 * 1024:
                        continue
                    content = zf.read(arcname).decode("utf-8", errors="ignore")
                except Exception:
                    continue
                for label, pat in _SECRET_PATTERNS:
                    if pat.search(content):
                        warnings.append(f"Potential secret/PII detected ({label}) in {arcname}")

        return {
            "ok": True,
            "manifest": manifest,
            "sha256": sha256_hex,
            "sizeBytes": size_bytes,
            "workflowCount": len(parsed_workflows),
            "workflows": parsed_workflows,
            "runners": list(norm_runners.keys()),
            "warnings": warnings,
        }

    def validate_plugin_zip(
        self,
        *,
        zip_path: Optional[str] = None,
        zip_base64: Optional[str] = None,
    ) -> Dict[str, Any]:
        raw_bytes: Optional[bytes] = None
        if zip_base64 is not None and str(zip_base64).strip():
            try:
                raw_bytes = self._decode_base64_zip(str(zip_base64))
            except Exception as exc:
                return {"ok": False, "error_code": "INVALID_BASE64", "error": f"Invalid zip_base64 payload: {exc}"}
        elif zip_path is not None and str(zip_path).strip():
            p = Path(str(zip_path).strip())
            if p.is_dir():
                raw_bytes, err = self._zip_bytes_from_directory(p)
                if err is not None:
                    return err
            elif p.is_file():
                raw_bytes = p.read_bytes()
            else:
                return {"ok": False, "error_code": "SOURCE_NOT_FOUND", "error": f"Zip path not found: {p}"}
        else:
            return {"ok": False, "error_code": "MISSING_SOURCE", "error": "Provide zip_path or zip_base64."}

        assert raw_bytes is not None
        return self._validate_zip_bytes(raw_bytes)

    # ------------------------------------------------------------------
    # Install / Upgrade / Toggle / Uninstall
    # ------------------------------------------------------------------

    def install_plugin(
        self,
        *,
        plugin_id: Optional[str] = None,
        source_id: Optional[str] = None,
        url: Optional[str] = None,
        zip_path: Optional[str] = None,
        zip_base64: Optional[str] = None,
        filename: Optional[str] = None,
        approve_permissions: bool = False,
        grant_permissions: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        del filename  # optional informational hint from UI upload
        expected_sha256 = ""
        resolved_source_id = str(source_id or "").strip() or "local-upload"
        resolved_source_url = ""
        catalog_trust_tier = ""

        raw_bytes: Optional[bytes] = None

        if zip_base64 is not None and str(zip_base64).strip():
            try:
                raw_bytes = self._decode_base64_zip(str(zip_base64))
            except Exception as exc:
                return {"ok": False, "error_code": "INVALID_BASE64", "error": f"Invalid zip_base64: {exc}"}
        elif zip_path is not None and str(zip_path).strip():
            local_p = Path(str(zip_path).strip())
            resolved_source_url = str(local_p)
            if local_p.is_dir():
                raw_bytes, err = self._zip_bytes_from_directory(local_p)
                if err is not None:
                    return err
            elif local_p.is_file():
                raw_bytes = local_p.read_bytes()
            else:
                return {"ok": False, "error_code": "SOURCE_NOT_FOUND", "error": f"Local plugin path not found: {local_p}"}
        elif url is not None and str(url).strip():
            clean_url = str(url).strip()
            resolved_source_url = clean_url
            parsed = urllib.parse.urlparse(clean_url)
            if parsed.scheme in ("http", "https"):
                try:
                    raw_bytes = self._http_fetcher(clean_url, 15.0)
                except Exception as exc:
                    return {
                        "ok": False,
                        "error_code": "DOWNLOAD_FAILED",
                        "error": f"Failed to download plugin from {clean_url}: {exc}",
                    }
            else:
                local_p = Path(urllib.parse.unquote(parsed.path)) if parsed.scheme == "file" else Path(clean_url)
                if local_p.is_dir():
                    raw_bytes, err = self._zip_bytes_from_directory(local_p)
                    if err is not None:
                        return err
                elif local_p.is_file():
                    raw_bytes = local_p.read_bytes()
                else:
                    return {"ok": False, "error_code": "SOURCE_NOT_FOUND", "error": f"Plugin URL path not found: {clean_url}"}
        elif plugin_id is not None and str(plugin_id).strip():
            target_pid = str(plugin_id).strip()
            sources = self.list_sources()["sources"]
            if source_id:
                sources = [s for s in sources if s.get("id") == source_id]
            matched_entry: Optional[Dict[str, Any]] = None
            for src in sources:
                entries, _warn = self._load_source_index(src)
                for item in entries:
                    if item.get("id") == target_pid:
                        matched_entry = item
                        break
                if matched_entry is not None:
                    break
            if matched_entry is None:
                return {
                    "ok": False,
                    "error_code": "PLUGIN_NOT_FOUND",
                    "error": f"Plugin '{target_pid}' not found in catalog sources.",
                }
            expected_sha256 = str(matched_entry.get("sha256") or "").strip().lower()
            resolved_source_id = str(matched_entry.get("sourceId") or BUILTIN_SOURCE_ID)
            catalog_trust_tier = str(matched_entry.get("trustTier") or "").strip().lower()
            dl_url = str(matched_entry.get("resolvedDownloadUrl") or matched_entry.get("downloadUrl") or "").strip()
            if not dl_url:
                return {
                    "ok": False,
                    "error_code": "DOWNLOAD_FAILED",
                    "error": f"Catalog entry '{target_pid}' is missing downloadUrl.",
                }
            resolved_source_url = dl_url
            dl_parsed = urllib.parse.urlparse(dl_url)
            if dl_parsed.scheme in ("http", "https"):
                try:
                    raw_bytes = self._http_fetcher(dl_url, 15.0)
                except Exception as exc:
                    return {
                        "ok": False,
                        "error_code": "DOWNLOAD_FAILED",
                        "error": f"Failed to fetch plugin archive {dl_url}: {exc}",
                    }
            else:
                local_dl = Path(urllib.parse.unquote(dl_parsed.path)) if dl_parsed.scheme == "file" else Path(dl_url)
                if not local_dl.is_file():
                    return {
                        "ok": False,
                        "error_code": "SOURCE_NOT_FOUND",
                        "error": f"Plugin package file not found: {local_dl}",
                    }
                raw_bytes = local_dl.read_bytes()
        else:
            return {
                "ok": False,
                "error_code": "MISSING_SOURCE",
                "error": "Provide plugin_id, url, zip_path, or zip_base64.",
            }

        assert raw_bytes is not None
        val = self._validate_zip_bytes(raw_bytes)
        if not val.get("ok"):
            return val

        manifest = dict(val["manifest"])
        actual_sha256 = str(val["sha256"]).lower()
        if expected_sha256 and actual_sha256 != expected_sha256:
            return {
                "ok": False,
                "error_code": "SHA256_MISMATCH",
                "error": f"SHA-256 mismatch for {manifest['id']}: expected {expected_sha256}, got {actual_sha256}",
                "expectedSha256": expected_sha256,
                "actualSha256": actual_sha256,
            }

        eff_tier = catalog_trust_tier if catalog_trust_tier in VALID_TRUST_TIERS else str(manifest.get("trustTier") or "community")
        if eff_tier not in VALID_TRUST_TIERS:
            eff_tier = "community"

        declared_perms = [str(p).strip() for p in (manifest.get("permissions") or []) if str(p).strip()]
        norm_runners, _ = _normalize_runners(manifest.get("runners"))
        has_runners = bool(norm_runners)

        granted_set = {str(p).strip() for p in (grant_permissions or []) if str(p).strip()}
        if declared_perms or has_runners:
            perms_satisfied = bool(approve_permissions) or (
                set(declared_perms).issubset(granted_set)
                and (not has_runners or bool(declared_perms) or "runner:execute" in granted_set or "runners" in granted_set)
            )
            if not perms_satisfied:
                return {
                    "ok": False,
                    "error_code": "PERMISSION_APPROVAL_REQUIRED",
                    "error": f"Plugin '{manifest['id']}' requires explicit permission approval before installation.",
                    "requiredPermissions": declared_perms,
                    "hasRunners": has_runners,
                    "trustTier": eff_tier,
                    "manifest": manifest,
                }
            final_granted = list(declared_perms) if approve_permissions else sorted(granted_set)
        else:
            final_granted = []

        pid = manifest["id"]
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        target_dir = self.plugins_dir / pid
        staging_dir = self.plugins_dir / f".staging_{pid}_{uuid.uuid4().hex[:8]}"
        backup_dir = self.plugins_dir / f".backup_{pid}_{uuid.uuid4().hex[:8]}"

        try:
            staging_dir.mkdir(parents=True, exist_ok=True)
            staging_resolved = staging_dir.resolve()
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel = info.filename
                    if not _is_safe_rel_path(rel):
                        raise ValueError(f"ZIP_SLIP_BLOCKED: {rel}")
                    dest = (staging_dir / rel).resolve()
                    try:
                        dest.relative_to(staging_resolved)
                    except ValueError as exc:
                        raise ValueError(f"ZIP_SLIP_BLOCKED: {rel}") from exc
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(info.filename))

            if target_dir.exists():
                os.replace(target_dir, backup_dir)
            os.replace(staging_dir, target_dir)
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception as exc:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            if not target_dir.exists() and backup_dir.exists():
                try:
                    os.replace(backup_dir, target_dir)
                except Exception:
                    pass
            return {
                "ok": False,
                "error_code": "INSTALL_EXTRACTION_FAILED",
                "error": str(exc),
            }

        runner_file_hashes = self._runner_file_hashes(target_dir, norm_runners)
        auth_revision = self._current_auth_revision()
        runner_execution_approved = bool(
            approve_permissions
            or "runner:execute" in granted_set
            or "runners" in granted_set
        )

        now_iso = _utc_iso_now()
        with self._lock:
            plugin_epoch = self._next_plugin_epoch(pid)
            prev = self._state.get("installed", {}).get(pid)
            installed_at = prev.get("installedAt") if isinstance(prev, dict) and prev.get("installedAt") else now_iso
            record = {
                "id": pid,
                "name": manifest["name"],
                "version": manifest["version"],
                "description": str(manifest.get("description") or ""),
                "author": str(manifest.get("author") or ""),
                "category": str(manifest.get("category") or "custom-workflow"),
                "trustTier": eff_tier,
                "enabled": True,
                "installedAt": installed_at,
                "updatedAt": now_iso,
                "sourceId": resolved_source_id,
                "sourceUrl": resolved_source_url,
                "sha256": actual_sha256,
                "sizeBytes": int(val["sizeBytes"]),
                "permissions": declared_perms,
                "grantedPermissions": final_granted,
                "runnerExecutionApproved": runner_execution_approved,
                "runnerFileHashes": runner_file_hashes,
                "pluginEpoch": plugin_epoch,
                "authRevision": auth_revision,
                "installPath": str(target_dir),
                "manifest": manifest,
            }
            self._state.setdefault("installed", {})[pid] = record
            self._save_state()

        return {
            "ok": True,
            "plugin": record,
            "manifest": manifest,
            "sha256": actual_sha256,
            "sizeBytes": int(val["sizeBytes"]),
            "workflowCount": int(val["workflowCount"]),
            "workflows": val["workflows"],
            "warnings": val["warnings"],
        }

    def toggle_plugin(self, plugin_id: str, enabled: bool) -> Dict[str, Any]:
        pid = str(plugin_id or "").strip()
        with self._lock:
            installed = self._state.setdefault("installed", {})
            rec = installed.get(pid)
            if not isinstance(rec, dict):
                return {
                    "ok": False,
                    "error_code": "PLUGIN_NOT_FOUND",
                    "error": f"Plugin '{pid}' is not installed.",
                }
            rec["enabled"] = bool(enabled)
            rec["updatedAt"] = _utc_iso_now()
            installed[pid] = rec
            self._save_state()
            snapshot = copy.deepcopy(rec)
        return {"ok": True, "plugin": snapshot, "enabled": bool(enabled)}

    def uninstall_plugin(self, plugin_id: str) -> Dict[str, Any]:
        pid = str(plugin_id or "").strip()
        if not _is_safe_plugin_id(pid):
            return {
                "ok": False,
                "error_code": "INVALID_PLUGIN_ID",
                "error": f"Invalid plugin id: {pid!r}",
            }
        target_dir = (self.plugins_dir / pid).resolve()
        plugins_root = self.plugins_dir.resolve()
        try:
            target_dir.relative_to(plugins_root)
        except ValueError:
            return {"ok": False, "error_code": "INVALID_PLUGIN_ID", "error": "Invalid plugin path."}

        removed_dir = False
        if target_dir.exists():
            shutil.rmtree(target_dir)
            removed_dir = True

        with self._lock:
            installed = self._state.setdefault("installed", {})
            existed = pid in installed
            installed.pop(pid, None)
            self._save_state()

        return {
            "ok": True,
            "pluginId": pid,
            "uninstalled": existed or removed_dir,
            "removedDir": removed_dir,
        }

    # ------------------------------------------------------------------
    # Workflow & Runner Resolution for AppUseStudio
    # ------------------------------------------------------------------

    def list_enabled_workflows(self, *, bundle_id: Optional[str] = None) -> List[Dict[str, Any]]:
        bid_filter = str(bundle_id or "").strip().casefold()
        with self._lock:
            installed = copy.deepcopy(self._state.get("installed") or {})

        out: List[Dict[str, Any]] = []
        for pid, rec in installed.items():
            if not isinstance(rec, dict) or not rec.get("enabled", True):
                continue
            install_dir = Path(str(rec.get("installPath") or (self.plugins_dir / pid)))
            if not install_dir.is_dir():
                continue
            install_resolved = install_dir.resolve()
            manifest = rec.get("manifest") if isinstance(rec.get("manifest"), dict) else {}
            raw_wfs = manifest.get("workflows") if isinstance(manifest.get("workflows"), list) else []
            for wf_item in raw_wfs:
                if isinstance(wf_item, str):
                    wf_file = wf_item.strip()
                elif isinstance(wf_item, dict):
                    wf_file = str(wf_item.get("file") or wf_item.get("path") or "").strip()
                else:
                    continue
                if not _is_safe_rel_path(wf_file):
                    continue
                wf_path = (install_dir / wf_file).resolve()
                try:
                    wf_path.relative_to(install_resolved)
                except ValueError:
                    continue
                if not wf_path.is_file():
                    continue
                try:
                    wf_obj = json.loads(wf_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(wf_obj, dict):
                    continue
                if bid_filter:
                    t_bid = str((wf_obj.get("targetApp") or {}).get("bundleID") or "").casefold()
                    if t_bid != bid_filter:
                        continue
                annotated = dict(wf_obj)
                annotated["source"] = "plugin"
                annotated["pluginId"] = pid
                annotated["pluginName"] = str(rec.get("name") or manifest.get("name") or pid)
                annotated["pluginVersion"] = str(rec.get("version") or manifest.get("version") or "")
                annotated["trustTier"] = str(rec.get("trustTier") or manifest.get("trustTier") or "community")
                annotated["readonlyTemplate"] = True
                out.append(annotated)
        return out

    def resolve_runner(self, plugin_id: str, runner_id: str) -> Dict[str, Any]:
        pid = str(plugin_id or "").strip()
        rid = str(runner_id or "").strip()
        if not pid or not rid:
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": "Both plugin_id and runner_id are required.",
            }
        with self._lock:
            rec = copy.deepcopy((self._state.get("installed") or {}).get(pid))
        if not isinstance(rec, dict):
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Plugin '{pid}' is not installed.",
            }
        if not rec.get("enabled", True):
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Plugin '{pid}' is disabled.",
            }

        manifest = rec.get("manifest") if isinstance(rec.get("manifest"), dict) else {}
        declared_perms = [str(p).strip() for p in (manifest.get("permissions") or []) if str(p).strip()]
        granted_perms = {str(p).strip() for p in (rec.get("grantedPermissions") or []) if str(p).strip()}
        if declared_perms and not set(declared_perms).issubset(granted_perms):
            return {
                "ok": False,
                "error_code": "PLUGIN_PERMISSION_DENIED",
                "error": f"Plugin '{pid}' lacks granted permissions for execution.",
                "missingPermissions": sorted(set(declared_perms) - granted_perms),
            }

        norm_runners, runner_err = _normalize_runners(manifest.get("runners"))
        if runner_err or not norm_runners or rid not in norm_runners:
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Runner '{rid}' is not declared in plugin '{pid}'.",
            }
        # A plugin with runners is executable code: permissions=[] must NOT skip
        # the grant check. Either an explicit runner permission or a recorded
        # approval at install time is required.
        if norm_runners:
            runner_perms = {"runner:execute", "runners"}
            if not (granted_perms & runner_perms) and not rec.get("runnerExecutionApproved"):
                return {
                    "ok": False,
                    "error_code": "PLUGIN_PERMISSION_DENIED",
                    "error": f"Plugin '{pid}' was never granted runner execution permission.",
                    "missingPermissions": ["runner:execute"],
                }
        runner = norm_runners[rid]
        if runner["runtime"] != "node":
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Unsupported runner runtime: {runner['runtime']}",
            }

        install_dir = Path(str(rec.get("installPath") or (self.plugins_dir / pid))).resolve()
        entry_rel = runner["entry"]
        if not _is_safe_rel_path(entry_rel):
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Unsafe runner entry path: {entry_rel}",
            }
        entry_path = (install_dir / entry_rel).resolve()
        try:
            entry_path.relative_to(install_dir)
        except ValueError:
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": "Runner entry escapes plugin directory.",
            }
        if not entry_path.is_file():
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Runner file missing on disk: {entry_path}",
            }

        with self._lock:
            expected_epoch = (self._state.get("pluginEpochs") or {}).get(pid)
        if expected_epoch is not None and int(rec.get("pluginEpoch") or -1) != int(expected_epoch):
            return {
                "ok": False,
                "error_code": "PLUGIN_EPOCH_MISMATCH",
                "error": f"Plugin '{pid}' was replaced after install; re-approve before execution.",
            }
        expected_auth = str(rec.get("authRevision") or "")
        current_auth = self._current_auth_revision()
        if expected_auth and current_auth != "unavailable" and not hmac.compare_digest(expected_auth, current_auth):
            return {
                "ok": False,
                "error_code": "AUTH_REVISION_MISMATCH",
                "error": f"Authorization changed since plugin '{pid}' was installed; re-approve before execution.",
            }
        expected_hashes = rec.get("runnerFileHashes")
        expected_hashes = expected_hashes if isinstance(expected_hashes, dict) else {}
        expected_hash = str(expected_hashes.get(rid) or "")
        if not expected_hash:
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_HASH_MISSING",
                "error": f"No recorded SHA-256 for runner '{rid}' in plugin '{pid}'.",
            }
        try:
            actual_hash = _sha256_file(entry_path)
        except OSError:
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_DENIED",
                "error": f"Runner file is not readable: {entry_path}",
            }
        if not hmac.compare_digest(expected_hash, actual_hash):
            return {
                "ok": False,
                "error_code": "PLUGIN_RUNNER_HASH_MISMATCH",
                "error": f"Runner '{rid}' changed on disk after installation; execution denied.",
            }

        return {
            "ok": True,
            "pluginId": pid,
            "runnerId": rid,
            "runtime": runner["runtime"],
            "entryPath": str(entry_path),
            "pluginDir": str(install_dir),
            "permissions": sorted(granted_perms),
            "trustTier": rec.get("trustTier", "community"),
        }

    # ------------------------------------------------------------------
    # Self-Service Workflow Packaging & Community Submission
    # ------------------------------------------------------------------

    def package_workflows_as_plugin(
        self,
        *,
        plugin_id: str,
        name: str,
        version: str = "1.0.0",
        description: str = "",
        author: str = "",
        category: str = "custom-workflow",
        trust_tier: str = "community",
        tags: Optional[List[str]] = None,
        workflow_ids: Optional[List[str]] = None,
        workflows: Optional[List[Dict[str, Any]]] = None,
        homepage: str = "",
        repository: str = "",
        output_dir: Optional[str] = None,
        publish_to_registry_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        pid = str(plugin_id or "").strip()
        if not _is_safe_plugin_id(pid):
            return {
                "ok": False,
                "error_code": "INVALID_PLUGIN_ID",
                "error": f"plugin_id must be safe kebab-case (2-64 chars): {pid!r}",
            }
        clean_name = str(name or "").strip()
        if not clean_name:
            return {"ok": False, "error_code": "INVALID_MANIFEST", "error": "Plugin name is required."}
        clean_ver = str(version or "1.0.0").strip()
        if not clean_ver or "/" in clean_ver or "\\" in clean_ver or ".." in clean_ver:
            return {"ok": False, "error_code": "INVALID_MANIFEST", "error": f"Invalid version: {clean_ver!r}"}
        eff_tier = str(trust_tier or "community").strip().lower()
        if eff_tier not in VALID_TRUST_TIERS:
            return {
                "ok": False,
                "error_code": "INVALID_TRUST_TIER",
                "error": f"trust_tier must be one of {VALID_TRUST_TIERS}.",
            }

        collected: List[Dict[str, Any]] = []
        seen_ids = set()

        for wid in (workflow_ids or []):
            wid_s = str(wid or "").strip()
            if not wid_s:
                continue
            wf_found = None
            if self.app_use is not None:
                wf_found = (self.app_use._state.get("workflows") or {}).get(wid_s)
                if wf_found is None and hasattr(self.app_use, "_get_workflow"):
                    wf_found = self.app_use._get_workflow(wid_s)
            if not isinstance(wf_found, dict):
                return {
                    "ok": False,
                    "error_code": "WORKFLOW_NOT_FOUND",
                    "error": f"Workflow '{wid_s}' not found in AppUseStudio.",
                }
            if wid_s not in seen_ids:
                seen_ids.add(wid_s)
                collected.append(_strip_machine_metadata(wf_found))

        for wf_raw in (workflows or []):
            if not isinstance(wf_raw, dict):
                continue
            cleaned = _strip_machine_metadata(wf_raw)
            wid_s = str(cleaned.get("id") or "").strip()
            if not wid_s:
                wid_s = _slugify_kebab(str(cleaned.get("name") or "workflow"), "wf-custom")
                cleaned["id"] = wid_s
            if wid_s not in seen_ids:
                seen_ids.add(wid_s)
                collected.append(cleaned)

        if not collected:
            return {
                "ok": False,
                "error_code": "EMPTY_WORKFLOWS",
                "error": "At least one workflow (via workflow_ids or workflows) is required.",
            }

        for wf_obj in collected:
            for st in wf_obj.get("steps") or []:
                if isinstance(st, dict) and str(st.get("action") or "") == "plugin_runner":
                    return {
                        "ok": False,
                        "error_code": "PURE_DECLARATIVE_REQUIRED",
                        "error": "Self-service packager builds declarative workflows only (permissions: []); plugin_runner steps are not allowed.",
                    }

        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        clean_desc = str(description or "").strip() or f"{clean_name} workflow pack"
        clean_author = str(author or "").strip() or "Community Contributor"
        clean_cat = str(category or "custom-workflow").strip() or "custom-workflow"

        manifest_wfs: List[Dict[str, str]] = []
        zip_files: Dict[str, bytes] = {}
        for wf_obj in collected:
            wf_id = str(wf_obj.get("id") or "").strip()
            if not _SAFE_WF_ID_RE.match(wf_id):
                wf_id = _slugify_kebab(wf_id, "wf-custom")
                wf_obj["id"] = wf_id
            rel_wf = f"workflows/{wf_id}.json"
            manifest_wfs.append(
                {
                    "id": wf_id,
                    "name": str(wf_obj.get("name") or wf_id),
                    "file": rel_wf,
                }
            )
            zip_files[rel_wf] = (json.dumps(wf_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        manifest = {
            "schema": PLUGIN_MANIFEST_SCHEMA,
            "id": pid,
            "name": clean_name,
            "version": clean_ver,
            "description": clean_desc,
            "author": clean_author,
            "category": clean_cat,
            "trustTier": eff_tier,
            "tags": clean_tags,
            "homepage": str(homepage or "").strip(),
            "repository": str(repository or "").strip(),
            "permissions": [],
            "runners": {},
            "workflows": manifest_wfs,
        }
        zip_files["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        wf_bullets = "\n".join(f"- `{w['id']}` — {w['name']} (`{w['file']}`)" for w in manifest_wfs)
        readme_text = (
            f"# {clean_name} (`{pid}` v{clean_ver})\n\n"
            f"{clean_desc}\n\n"
            f"- **Author**: {clean_author}\n"
            f"- **Category**: {clean_cat}\n"
            f"- **Trust Tier**: {eff_tier}\n"
            f"- **Permissions**: None (pure declarative workflows)\n\n"
            f"## Included Workflows\n\n{wf_bullets}\n\n"
            f"## Install\n\n"
            f"```bash\n"
            f"python3 -m wechat_control.cli market install --zip {pid}-{clean_ver}.zip\n"
            f"```\n"
        )
        zip_files["README.md"] = readme_text.encode("utf-8")

        dest_dir = Path(output_dir) if output_dir else self.exports_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        zip_name = f"{pid}-{clean_ver}.zip"
        zip_out = dest_dir / zip_name

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname in sorted(zip_files.keys()):
                zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
                zi.external_attr = (0o644 & 0xFFFF) << 16
                zf.writestr(zi, zip_files[arcname])
        raw_zip = buf.getvalue()
        tmp_zip = zip_out.with_name(f".{zip_out.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp_zip.write_bytes(raw_zip)
        os.replace(tmp_zip, zip_out)

        val = self.validate_plugin_zip(zip_path=str(zip_out))
        if not val.get("ok"):
            return val

        sha256_hex = str(val["sha256"])
        size_bytes = int(val["sizeBytes"])
        catalog_entry = {
            "id": pid,
            "name": clean_name,
            "version": clean_ver,
            "description": clean_desc,
            "author": clean_author,
            "category": clean_cat,
            "trustTier": eff_tier,
            "tags": clean_tags,
            "permissions": [],
            "workflowCount": len(manifest_wfs),
            "workflows": [{"id": w["id"], "name": w["name"]} for w in manifest_wfs],
            "workflowIds": [w["id"] for w in manifest_wfs],
            "downloadUrl": f"dist/{zip_name}",
            "sha256": sha256_hex,
            "sizeBytes": size_bytes,
            "homepage": str(homepage or "").strip(),
            "repository": str(repository or "").strip(),
        }

        submission_md = (
            f"## Plugin Market Submission: `{pid}` v{clean_ver}\n\n"
            f"- **Target Repository**: `Harzva/app-use` (`market_packs/community/{pid}/`)\n"
            f"- **Name**: {clean_name}\n"
            f"- **Author**: {clean_author}\n"
            f"- **Trust Tier**: `{eff_tier}`\n"
            f"- **Category**: `{clean_cat}`\n"
            f"- **Archive**: `{zip_name}` ({size_bytes} bytes)\n"
            f"- **SHA-256**: `{sha256_hex}`\n\n"
            f"### Workflows Included ({len(manifest_wfs)})\n\n"
            f"{wf_bullets}\n\n"
            f"### Catalog Entry (`market_packs/index.json`)\n\n"
            f"```json\n{json.dumps(catalog_entry, ensure_ascii=False, indent=2)}\n```\n\n"
            f"### Verification Checklist\n"
            f"- [x] Validated via `WorkflowPluginMarket.validate_plugin_zip` (`wechatbot.workflow-plugin/1`)\n"
            f"- [x] Machine-specific metadata stripped (`stats`, `revisionHistory`, local paths)\n"
            f"- [ ] Tested install + dry-run / shadow verification\n"
        )

        published_index_path = ""
        published_zip_path = ""
        if publish_to_registry_path and str(publish_to_registry_path).strip():
            reg_dir = Path(str(publish_to_registry_path).strip())
            dist_dir = reg_dir / "dist"
            dist_dir.mkdir(parents=True, exist_ok=True)
            pub_zip = dist_dir / zip_name
            tmp_pub = pub_zip.with_name(f".{pub_zip.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp_pub.write_bytes(raw_zip)
            os.replace(tmp_pub, pub_zip)
            published_zip_path = str(pub_zip)

            idx_path = reg_dir / "index.json"
            idx_doc: Dict[str, Any]
            if idx_path.is_file():
                try:
                    loaded = json.loads(idx_path.read_text(encoding="utf-8"))
                    idx_doc = loaded if isinstance(loaded, dict) else {"schema": MARKET_INDEX_SCHEMA, "plugins": []}
                except Exception:
                    idx_doc = {"schema": MARKET_INDEX_SCHEMA, "plugins": []}
            else:
                idx_doc = {"schema": MARKET_INDEX_SCHEMA, "plugins": []}
            idx_doc.setdefault("schema", MARKET_INDEX_SCHEMA)
            plugins_list = [
                p for p in (idx_doc.get("plugins") or []) if isinstance(p, dict) and p.get("id") != pid
            ]
            plugins_list.append(catalog_entry)
            idx_doc["plugins"] = plugins_list
            idx_doc["updatedAt"] = _utc_iso_now()
            atomic_write_json(idx_path, idx_doc)
            published_index_path = str(idx_path)

        return {
            "ok": True,
            "pluginId": pid,
            "version": clean_ver,
            "trustTier": eff_tier,
            "zipPath": str(zip_out),
            "sha256": sha256_hex,
            "sizeBytes": size_bytes,
            "workflowCount": len(manifest_wfs),
            "manifest": manifest,
            "validation": val,
            "catalogEntry": catalog_entry,
            "submissionMarkdown": submission_md,
            "publishedZipPath": published_zip_path,
            "publishedIndexPath": published_index_path,
        }
