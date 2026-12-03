"""Build deterministic workflow plugin bundles and market_packs/index.json.

Python 3.9.6 standard library ONLY.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

EXPECTED_SCHEMA = "wechatbot.workflow-plugin/1"
INDEX_SCHEMA = "wechatbot.plugin-index/1"
KEBAB_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RESERVED_TOP_DIRS = {"official", "community", "dist", "local"}
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
SKIP_DIR_NAMES = {"__pycache__", ".git", ".pytest_cache", "node_modules"}
SKIP_FILE_NAMES = {".DS_Store", "Thumbs.db"}


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _atomic_write_json(target: Path, obj: Dict[str, Any]) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(target, text.encode("utf-8"))


def _resolve_safe_subpath(pack_dir: Path, rel_path: str) -> Path:
    raw = str(rel_path or "").strip()
    if not raw or raw.startswith("/") or "\\" in raw:
        raise ValueError(f"非法相对路径: {rel_path!r}")
    parts = Path(raw).parts
    if ".." in parts:
        raise ValueError(f"路径穿越禁止 (..): {rel_path!r}")
    pack_resolved = pack_dir.resolve()
    candidate = (pack_resolved / raw).resolve()
    if candidate != pack_resolved and pack_resolved not in candidate.parents:
        raise ValueError(f"路径越界插件目录: {rel_path!r}")
    return candidate


def _discover_pack_dirs(market_root: Path) -> List[Tuple[Path, str]]:
    """Return list of (pack_dir, expected_trust_tier)."""
    discovered: List[Tuple[Path, str]] = []
    if not market_root.is_dir():
        return discovered

    for child in sorted(market_root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name in RESERVED_TOP_DIRS:
            continue
        if (child / "manifest.json").is_file():
            discovered.append((child, "official"))

    for tier_dir_name, tier in (("official", "official"), ("community", "community")):
        tier_dir = market_root / tier_dir_name
        if not tier_dir.is_dir():
            continue
        for child in sorted(tier_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if (child / "manifest.json").is_file():
                discovered.append((child, tier))

    return discovered


def _validate_and_load_pack(pack_dir: Path, expected_tier: str) -> Dict[str, Any]:
    manifest_path = pack_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError(f"{manifest_path}: manifest 必须是 JSON 对象")

    schema = str(manifest.get("schema") or "").strip()
    if schema != EXPECTED_SCHEMA:
        raise ValueError(f"{manifest_path}: schema 必须为 {EXPECTED_SCHEMA!r}，实际为 {schema!r}")

    plugin_id = str(manifest.get("id") or "").strip()
    if not KEBAB_ID_RE.match(plugin_id):
        raise ValueError(f"{manifest_path}: id 必须为 kebab-case，实际为 {plugin_id!r}")
    if plugin_id != pack_dir.name:
        raise ValueError(f"{manifest_path}: id {plugin_id!r} 与目录名 {pack_dir.name!r} 不一致")

    for req_field in ("name", "version", "category", "author"):
        if not str(manifest.get(req_field) or "").strip():
            raise ValueError(f"{manifest_path}: 缺少必填字段 {req_field!r}")

    trust_tier = str(manifest.get("trustTier") or expected_tier).strip()
    if trust_tier not in ("official", "community", "local"):
        raise ValueError(f"{manifest_path}: 非法 trustTier {trust_tier!r}")
    if expected_tier in ("official", "community") and trust_tier != expected_tier:
        raise ValueError(
            f"{manifest_path}: 目录归属为 {expected_tier!r}，但 manifest.trustTier 为 {trust_tier!r}"
        )

    raw_workflows = manifest.get("workflows")
    if not isinstance(raw_workflows, list) or not raw_workflows:
        raise ValueError(f"{manifest_path}: workflows 必须为非空数组")

    workflow_summaries: List[Dict[str, str]] = []
    seen_wf_ids: set[str] = set()
    for item in raw_workflows:
        if isinstance(item, str):
            wf_rel = item
        elif isinstance(item, dict):
            wf_rel = str(item.get("file") or item.get("path") or "").strip()
        else:
            raise ValueError(f"{manifest_path}: 非法 workflow 条目 {item!r}")

        wf_path = _resolve_safe_subpath(pack_dir, wf_rel)
        if not wf_path.is_file():
            raise ValueError(f"{manifest_path}: 工作流文件不存在 {wf_rel!r}")
        wf_obj = json.loads(wf_path.read_text(encoding="utf-8"))
        if not isinstance(wf_obj, dict):
            raise ValueError(f"{wf_path}: 工作流 JSON 必须是对象")
        wf_id = str(wf_obj.get("id") or "").strip()
        wf_name = str(wf_obj.get("name") or "").strip()
        wf_steps = wf_obj.get("steps")
        if not wf_id or not wf_name or not isinstance(wf_steps, list) or not wf_steps:
            raise ValueError(f"{wf_path}: 必须包含有效 id、name 与非空 steps")
        if wf_id in seen_wf_ids:
            raise ValueError(f"{manifest_path}: 重复的 workflow id {wf_id!r}")
        seen_wf_ids.add(wf_id)
        workflow_summaries.append({"id": wf_id, "name": wf_name, "file": wf_rel})

    runner_ids: List[str] = []
    raw_runners = manifest.get("runners")
    if raw_runners is not None:
        if isinstance(raw_runners, dict):
            runner_items = list(raw_runners.items())
        elif isinstance(raw_runners, list):
            runner_items = [
                (str(r.get("id") or r.get("name") or f"runner_{idx}"), r)
                for idx, r in enumerate(raw_runners)
                if isinstance(r, dict)
            ]
        else:
            raise ValueError(f"{manifest_path}: runners 必须为对象或数组")

        for rid, rspec in runner_items:
            if not isinstance(rspec, dict):
                raise ValueError(f"{manifest_path}: runner {rid!r} 必须是对象")
            entry = str(rspec.get("entry") or "").strip()
            if not entry:
                raise ValueError(f"{manifest_path}: runner {rid!r} 缺少 entry")
            entry_path = _resolve_safe_subpath(pack_dir, entry)
            if not entry_path.is_file():
                raise ValueError(f"{manifest_path}: runner {rid!r} 入口文件不存在 {entry!r}")
            runner_ids.append(str(rid))

    raw_perms = manifest.get("permissions") or []
    if not isinstance(raw_perms, list) or not all(isinstance(p, str) for p in raw_perms):
        raise ValueError(f"{manifest_path}: permissions 必须为字符串数组")

    return {
        "packDir": pack_dir,
        "manifest": manifest,
        "id": plugin_id,
        "name": str(manifest["name"]).strip(),
        "version": str(manifest["version"]).strip(),
        "description": str(manifest.get("description") or "").strip(),
        "author": str(manifest["author"]).strip(),
        "category": str(manifest["category"]).strip(),
        "trustTier": trust_tier,
        "tags": [str(t) for t in (manifest.get("tags") or []) if str(t).strip()],
        "permissions": list(raw_perms),
        "runners": runner_ids,
        "workflows": workflow_summaries,
        "homepage": str(manifest.get("homepage") or "").strip(),
        "repository": str(manifest.get("repository") or "").strip(),
    }


def _build_deterministic_zip(pack_dir: Path, out_zip: Path) -> Tuple[str, int]:
    pack_resolved = pack_dir.resolve()
    files: List[Tuple[str, Path]] = []

    for root, dirs, filenames in os.walk(pack_resolved, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIR_NAMES and not d.startswith("."))
        root_path = Path(root)
        for fname in sorted(filenames):
            if fname in SKIP_FILE_NAMES or fname.endswith((".pyc", ".pyo")):
                continue
            full_path = root_path / fname
            if full_path.is_symlink():
                raise ValueError(f"插件包内不允许软链接: {full_path}")
            rel_posix = full_path.relative_to(pack_resolved).as_posix()
            if ".." in Path(rel_posix).parts:
                raise ValueError(f"非法归档路径: {rel_posix}")
            files.append((rel_posix, full_path))

    files.sort(key=lambda item: item[0])

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = out_zip.with_name(f".{out_zip.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for rel_posix, full_path in files:
                zinfo = zipfile.ZipInfo(filename=rel_posix, date_time=FIXED_ZIP_TIME)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.create_system = 3  # Unix permissions
                mode = 0o755 if (os.access(full_path, os.X_OK) or rel_posix.endswith((".sh", ".mjs"))) else 0o644
                zinfo.external_attr = (mode & 0xFFFF) << 16
                zf.writestr(zinfo, full_path.read_bytes())
        os.replace(tmp_zip, out_zip)
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink()

    raw_bytes = out_zip.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    return sha256, len(raw_bytes)


def build_all_packs(market_root: Path, *, check_only: bool = False) -> Dict[str, Any]:
    dist_dir = market_root / "dist"
    pack_dirs = _discover_pack_dirs(market_root)
    if not pack_dirs:
        raise ValueError(f"未在 {market_root} 下发现任何有效插件包")

    seen_ids: set[str] = set()
    entries: List[Dict[str, Any]] = []

    for pack_dir, expected_tier in pack_dirs:
        info = _validate_and_load_pack(pack_dir, expected_tier)
        pid = info["id"]
        if pid in seen_ids:
            raise ValueError(f"发现重复插件 ID: {pid}")
        seen_ids.add(pid)

        zip_filename = f"{pid}-{info['version']}.zip"
        zip_path = dist_dir / zip_filename
        if check_only:
            if not zip_path.is_file():
                raise ValueError(f"缺少构建产物: {zip_path}")
            raw_bytes = zip_path.read_bytes()
            sha256 = hashlib.sha256(raw_bytes).hexdigest()
            size_bytes = len(raw_bytes)
        else:
            sha256, size_bytes = _build_deterministic_zip(pack_dir, zip_path)

        entries.append(
            {
                "id": pid,
                "name": info["name"],
                "version": info["version"],
                "description": info["description"],
                "author": info["author"],
                "category": info["category"],
                "trustTier": info["trustTier"],
                "tags": info["tags"],
                "permissions": info["permissions"],
                "runners": info["runners"],
                "workflowCount": len(info["workflows"]),
                "workflows": info["workflows"],
                "homepage": info["homepage"],
                "repository": info["repository"],
                "downloadUrl": f"dist/{zip_filename}",
                "sha256": sha256,
                "sizeBytes": size_bytes,
            }
        )

    tier_rank = {"official": 0, "community": 1, "local": 2}
    entries.sort(key=lambda e: (tier_rank.get(e["trustTier"], 9), e["id"], e["version"]))

    index_obj = {
        "schema": INDEX_SCHEMA,
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "registryName": "WeChatBot Official & Community Workflow Plugin Registry",
        "pluginCount": len(entries),
        "plugins": entries,
    }
    if not check_only:
        _atomic_write_json(market_root / "index.json", index_obj)

    return {
        "ok": True,
        "marketRoot": str(market_root),
        "indexPath": str(market_root / "index.json"),
        "pluginCount": len(entries),
        "plugins": entries,
    }


def main(argv: Optional[List[str]] = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Build deterministic WeChatBot workflow plugin zips and index.json.")
    parser.add_argument(
        "--market-root",
        default=str(repo_root / "market_packs"),
        help="Path to market_packs directory",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate manifests and verify existing dist zips without rewriting",
    )
    args = parser.parse_args(argv)
    result = build_all_packs(Path(args.market_root).resolve(), check_only=args.check)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
