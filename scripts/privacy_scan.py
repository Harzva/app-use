#!/usr/bin/env python3
"""Step 4 privacy gate — baseline mode.

Scans the working tree (source + common runtime directories + bin/ Mach-O/executable
binaries) for phone numbers, credentials, tokens, WeChat database-key patterns,
personal user/volume paths, and literal WeChat IDs / chatroom IDs. Findings that were
already present when the baseline was captured are reported as WARN and do NOT fail the
pipeline; any *new* path/pattern or any increase in count is a hard failure.

The baseline stores counts only — never a literal secret or phone number.

Usage:
    python3 scripts/privacy_scan.py
    python3 scripts/privacy_scan.py --root /path/to/repo --no-baseline
    python3 scripts/privacy_scan.py --refresh-baseline
"""
from __future__ import annotations

import argparse
import json
import re
import stat
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "wechatbot-privacy-baseline/v1"

# Roots relative to root. Missing roots are simply skipped.
SOURCE_DIRS = [
    "wechat_control", "tests", "scripts", "native", "bin", "docs", "market", "market_packs",
    "vendor", "schemas", "skills", "config_templates", "openspec", "dist/botstudio-pages",
]
RUNTIME_DIRS = ["logs", "config", "exports"]
ROOT_FILES = ["README.md", "pyproject.toml", "package.json", "plugin.manifest.json",
              "dsh.plugin.json", ".gitignore"]
SKIP_PART_NAMES = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}
# Never scan the gate itself or its baseline (patterns can self-match source text).
SKIP_RELATIVE = {
    "scripts/privacy_scan.py", "scripts/check_layers.py", "scripts/privacy_baseline.json",
    "scripts/layers_baseline.json", "scripts/release_check.py",
}
TEXT_SUFFIXES = {
    ".py", ".md", ".json", ".jsonl", ".toml", ".yaml", ".yml", ".ini", ".cfg",
    ".html", ".htm", ".txt", ".log", ".csv", ".xml", ".js", ".ts", ".swift",
    ".sh", ".zsh", ".rst", ".gitignore", ".example", ".env",
}
MAX_FILE_BYTES = 6 * 1024 * 1024
MAX_BIN_BYTES = 64 * 1024 * 1024
MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
}

# name -> regex. Never capture/report the literal match.
PATTERNS: Dict[str, re.Pattern[str]] = {
    "cn_mobile": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)1[3-9]\d[\s\-]{1,2}\d{4}[\s\-]{1,2}\d{4}(?!\d)"),
    "private_key_block": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "bearer_token": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]{20,}={0,2}"),
    "openai_key": re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    "secret_assignment": re.compile(
        r"(?i)\b(?:api[_-]?key|apikey|secret|token|password|passwd|private[_-]?key|access[_-]?key)"
        r"[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9+/_=.\-]{18,})"
    ),
    "wechat_db_key": re.compile(
        r"(?i)\b(?:wechat[_-]?db[_-]?key|db[_-]?key|dbkey|wx[_-]?key|database[_-]?key)"
        r"[\"']?\s*[:=]\s*[\"']?[0-9a-fA-F]{32,64}\b"
    ),
    "hardcoded_user_path": re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/Volumes/SanDisk/)"),
    "wxid_literal": re.compile(r"\bwxid_[A-Za-z0-9_-]{6,}\b"),
    "chatroom_literal": re.compile(r"\b\d{6,}@chatroom\b"),
}

BINARY_PATTERNS: Dict[str, re.Pattern[bytes]] = {
    "binary_personal_path": re.compile(rb"/Users/[A-Za-z0-9._-]+/|/Volumes/SanDisk/"),
}


def iter_files(root: Path, *, include_runtime: bool = False) -> List[Tuple[str, Path]]:
    """Return (relative_posix_path, absolute_path) for every scannable text file."""
    found: List[Tuple[str, Path]] = []
    candidates: List[Path] = []
    scan_dirs = SOURCE_DIRS + (RUNTIME_DIRS if include_runtime else [])
    for rel in scan_dirs:
        p = root / rel
        if p.is_dir():
            candidates.extend(p.rglob("*"))
    for name in ROOT_FILES:
        p = root / name
        if p.is_file():
            candidates.append(p)
    for p in candidates:
        try:
            if not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        rel = p.relative_to(root).as_posix()
        if rel in SKIP_RELATIVE:
            continue
        if any(part in SKIP_PART_NAMES for part in p.relative_to(root).parts):
            continue
        if p.suffix.lower() not in TEXT_SUFFIXES and p.name.lower() not in {".env", ".gitignore"}:
            continue
        try:
            p.read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeDecodeError):
            continue
        found.append((rel, p))
    return sorted(set(found))


def _is_scannable_binary(path: Path, header: bytes, st_mode: int) -> bool:
    if header[:4] in MACHO_MAGICS:
        return True
    is_exec = bool(st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    if not is_exec:
        return False
    if b"\x00" in header:
        return True
    try:
        header.decode("utf-8", errors="strict")
        return False
    except UnicodeDecodeError:
        return True


def iter_binaries(root: Path) -> List[Tuple[str, Path]]:
    """Return (relative_posix_path, absolute_path) for executable/Mach-O files under ``<root>/bin/``."""
    bin_dir = root / "bin"
    if not bin_dir.is_dir():
        return []
    found: List[Tuple[str, Path]] = []
    for p in sorted(bin_dir.rglob("*")):
        try:
            st = p.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BIN_BYTES:
            continue
        rel = p.relative_to(root).as_posix()
        if any(part in SKIP_PART_NAMES for part in p.relative_to(root).parts):
            continue
        try:
            with p.open("rb") as fh:
                header = fh.read(4096)
        except OSError:
            continue
        if _is_scannable_binary(p, header, st.st_mode):
            found.append((rel, p))
    return found


def collect(root: Path, *, include_runtime: bool = False) -> Tuple[Dict[str, Dict[str, int]], int]:
    findings: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    scanned = 0
    for rel, path in iter_files(root, include_runtime=include_runtime):
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeDecodeError):
            continue
        for name, pattern in PATTERNS.items():
            # re.finditer avoids materialising matched secrets in any list.
            count = sum(1 for _ in pattern.finditer(text))
            if count:
                findings[rel][name] += count

    for rel, path in iter_binaries(root):
        scanned += 1
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for name, pattern in BINARY_PATTERNS.items():
            count = sum(1 for _ in pattern.finditer(data))
            if count:
                findings[rel][name] += count
    return {k: dict(v) for k, v in findings.items()}, scanned


def load_baseline(baseline_path: Path) -> Dict[str, Dict[str, int]]:
    if not baseline_path.is_file():
        return {}
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if data.get("schema") != SCHEMA:
        return {}
    raw = data.get("findings", {})
    return {
        str(path): {str(name): int(count) for name, count in dict(items).items()}
        for path, items in raw.items() if isinstance(items, dict)
    }


def save_baseline(baseline_path: Path, findings: Dict[str, Dict[str, int]]) -> None:
    payload = {
        "schema": SCHEMA,
        "note": "counts only; no literal secret, token or phone number is stored",
        "captured_at_step": "Step 4 (audit gates baseline refresh)",
        "findings": findings,
    }
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help="repository root directory (defaults to script parent's parent)")
    parser.add_argument("--no-baseline", action="store_true",
                        help="ignore baseline file and fail on any finding")
    parser.add_argument("--include-runtime", action="store_true",
                        help="also scan gitignored runtime directories (logs/, config/, exports/)")
    parser.add_argument("--refresh-baseline", action="store_true",
                        help="overwrite the baseline with current counts (counts only)")
    args = parser.parse_args()

    root = args.root.resolve()
    baseline_path = root / "scripts" / "privacy_baseline.json"
    findings, scanned = collect(root, include_runtime=bool(args.include_runtime))
    if args.refresh_baseline:
        save_baseline(baseline_path, findings)
        total = sum(sum(v.values()) for v in findings.values())
        print("=== privacy_scan.py :: baseline refresh ===")
        print(f"ROOT={root}")
        print(f"BASELINE={baseline_path.relative_to(root)}")
        print(f"SCANNED_FILES={scanned}")
        print(f"RECORDED_PATHS={len(findings)} RECORDED_FINDINGS={total}")
        print("NOTE: counts only; no literal values written.")
        print("EXIT=0")
        return 0

    baseline = {} if args.no_baseline else load_baseline(baseline_path)
    all_pattern_names = list(PATTERNS) + list(BINARY_PATTERNS)
    print("=== privacy_scan.py :: baseline mode ===")
    print(f"ROOT={root}")
    if args.no_baseline:
        print("BASELINE=disabled (--no-baseline)")
    else:
        print(f"BASELINE={baseline_path.relative_to(root)} present={bool(baseline)}")
    print(f"SCANNED_FILES={scanned}")
    print(f"PATTERNS={','.join(all_pattern_names)}")
    legacy = new = resolved = 0
    for path in sorted(set(findings) | set(baseline)):
        current = findings.get(path, {})
        prior = baseline.get(path, {})
        for name in sorted(set(current) | set(prior)):
            now = current.get(name, 0)
            was = prior.get(name, 0)
            if now == 0 and was > 0:
                resolved += 1
                print(f"RESOLVED {path} {name} prior={was} now=0")
            elif now == 0:
                continue
            elif now <= was:
                legacy += 1
                print(f"WARN legacy  {path} {name} count={now} baseline={was}")
            else:
                new += 1
                print(f"NEW  leak    {path} {name} count={now} baseline={was}")
    print(f"SUMMARY legacy={legacy} new={new} resolved={resolved}")
    exit_code = 1 if new else 0
    print(f"EXIT={exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
