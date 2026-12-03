#!/usr/bin/env python3
"""Release readiness gate for WeChatBot.

Verifies:
  1. Version consistency across all 5 release manifests:
     - pyproject.toml
     - package.json
     - plugin.manifest.json
     - dsh.plugin.json
     - market/wechat-rpa-control.plugin.json
  2. Required privacy/runtime entries in .gitignore
  3. scripts/privacy_scan.py --root <root> exits 0
  4. scripts/check_layers.py --root <root> exits 0
  5. Unless --skip-codesign, ``codesign --verify --strict <root>/bin/wechat-vision-ax``
     exits 0 when that binary exists.

Usage:
    python3 scripts/release_check.py
    python3 scripts/release_check.py --root /path/to/repo --skip-codesign
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent

MANIFEST_REL_PATHS = [
    "pyproject.toml",
    "package.json",
    "plugin.manifest.json",
    "dsh.plugin.json",
    "market/wechat-rpa-control.plugin.json",
]

REQUIRED_GITIGNORE_ENTRIES = [
    "config/plugins/",
    "config/*.jsonl",
    ".agy-staff/",
    ".env",
    "*.key",
    "decrypted_db/",
]


def _read_pyproject_version(path: Path) -> Optional[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        import tomllib  # type: ignore[import-not-found]

        data = tomllib.loads(text)
        project = data.get("project")
        if isinstance(project, dict) and isinstance(project.get("version"), str):
            return project["version"].strip()
    except ImportError:
        pass
    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project:
            m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', line)
            if m:
                return m.group(1).strip()
    return None


def _read_json_version(path: Path) -> Optional[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ver = data.get("version")
    return ver.strip() if isinstance(ver, str) and ver.strip() else None


def check_manifest_versions(root: Path) -> Tuple[bool, Dict[str, Optional[str]], str]:
    versions: Dict[str, Optional[str]] = {}
    for rel in MANIFEST_REL_PATHS:
        path = root / rel
        if not path.is_file():
            versions[rel] = None
            continue
        if rel == "pyproject.toml":
            versions[rel] = _read_pyproject_version(path)
        else:
            versions[rel] = _read_json_version(path)

    missing = [rel for rel, ver in versions.items() if not ver]
    if missing:
        return False, versions, f"missing or unreadable version in: {', '.join(missing)}"
    unique = sorted({ver for ver in versions.values() if ver})
    if len(unique) != 1:
        detail = ", ".join(f"{rel}={versions[rel]}" for rel in MANIFEST_REL_PATHS)
        return False, versions, f"version mismatch across manifests ({detail})"
    return True, versions, f"all 5 manifests aligned at version={unique[0]}"


def check_gitignore(root: Path) -> Tuple[bool, List[str], str]:
    path = root / ".gitignore"
    if not path.is_file():
        return False, list(REQUIRED_GITIGNORE_ENTRIES), ".gitignore missing"
    lines = {
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    missing = [entry for entry in REQUIRED_GITIGNORE_ENTRIES if entry not in lines]
    if missing:
        return False, missing, f"missing required .gitignore entries: {', '.join(missing)}"
    return True, [], f"all {len(REQUIRED_GITIGNORE_ENTRIES)} required .gitignore entries present"


def run_gate_script(script_name: str, root: Path) -> Tuple[bool, int, str]:
    script_path = SCRIPTS_DIR / script_name
    proc = subprocess.run(
        [sys.executable, str(script_path), "--root", str(root)],
        capture_output=True,
        text=True,
        check=False,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, proc.returncode, output.strip()


def check_codesign(root: Path) -> Tuple[bool, str]:
    binary = root / "bin" / "wechat-vision-ax"
    if not binary.is_file():
        return True, f"skipped ({binary.relative_to(root)} not present)"
    proc = subprocess.run(
        ["codesign", "--verify", "--strict", str(binary)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return False, f"codesign --verify --strict failed (rc={proc.returncode}): {err}"
    return True, f"codesign --verify --strict passed for {binary.relative_to(root)}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help="repository root directory (defaults to script parent's parent)")
    parser.add_argument("--skip-codesign", action="store_true",
                        help="skip codesign verification for bin/wechat-vision-ax")
    args = parser.parse_args()

    root = args.root.resolve()
    failures: List[str] = []

    print("=== release_check.py ===")
    print(f"ROOT={root}")

    ver_ok, _versions, ver_msg = check_manifest_versions(root)
    print(f"CHECK manifest_versions: {'PASS' if ver_ok else 'FAIL'} — {ver_msg}")
    if not ver_ok:
        failures.append(f"manifest_versions: {ver_msg}")

    gi_ok, _missing_gi, gi_msg = check_gitignore(root)
    print(f"CHECK gitignore_entries: {'PASS' if gi_ok else 'FAIL'} — {gi_msg}")
    if not gi_ok:
        failures.append(f"gitignore_entries: {gi_msg}")

    priv_ok, priv_rc, priv_out = run_gate_script("privacy_scan.py", root)
    print(f"CHECK privacy_scan: {'PASS' if priv_ok else 'FAIL'} (exit={priv_rc})")
    if not priv_ok:
        failures.append(f"privacy_scan exited {priv_rc}")
        for line in priv_out.splitlines()[-10:]:
            print(f"  | {line}")

    layer_ok, layer_rc, layer_out = run_gate_script("check_layers.py", root)
    print(f"CHECK check_layers: {'PASS' if layer_ok else 'FAIL'} (exit={layer_rc})")
    if not layer_ok:
        failures.append(f"check_layers exited {layer_rc}")
        for line in layer_out.splitlines()[-10:]:
            print(f"  | {line}")

    if args.skip_codesign:
        print("CHECK codesign: SKIP (--skip-codesign)")
    else:
        cs_ok, cs_msg = check_codesign(root)
        print(f"CHECK codesign: {'PASS' if cs_ok else 'FAIL'} — {cs_msg}")
        if not cs_ok:
            failures.append(f"codesign: {cs_msg}")

    exit_code = 1 if failures else 0
    print(f"SUMMARY failures={len(failures)}")
    print(f"EXIT={exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
