"""Tests for scripts/privacy_scan.py, scripts/check_layers.py, and scripts/release_check.py."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _run(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_clean_mini_repo(root: Path, version: str = "3.2.0") -> None:
    """Create a minimal valid repository structure passing all 3 audit gates."""
    _write(root / "wechat_control" / "__init__.py", '"""Mini package."""\n')
    _write(
        root / "wechat_control" / "read_plane.py",
        "\n".join(
            [
                '"""Clean read plane stub."""',
                "import sqlite3",
                "",
                "def open_ro(db_path: str) -> sqlite3.Connection:",
                '    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)',
                '    conn.execute("PRAGMA query_only=ON")',
                '    conn.execute("PRAGMA busy_timeout=500")',
                "    return conn",
                "",
            ]
        ),
    )
    _write(
        root / "wechat_control" / "http_security.py",
        "\n".join(
            [
                '"""Clean http_security stub."""',
                "import hmac",
                'WEBHOOK_PATH = "/webhook/wechat"',
                "",
                "def verify(expected: str, got: str) -> str:",
                "    if not expected:",
                '        return "webhook_token_not_configured"',
                "    if not got:",
                '        return "token_required"',
                "    if not hmac.compare_digest(expected, got):",
                '        return "invalid_token"',
                '    return "ok"',
                "",
            ]
        ),
    )
    _write(
        root / "wechat_control" / "mcp_server.py",
        "\n".join(
            [
                '"""Clean mcp_server stub."""',
                "from . import http_security",
                "",
                "class Handler:",
                "    def _security_gate(self) -> bool:",
                "        return bool(http_security.WEBHOOK_PATH)",
                "",
                "    def do_POST(self) -> bool:",
                "        if not self._security_gate():",
                "            return False",
                "        return enqueue()",
                "",
                "def enqueue() -> bool:",
                "    return True",
                "",
            ]
        ),
    )
    _write(
        root / "native" / "wechat_vision_ax.swift",
        "\n".join(
            [
                "import Vision",
                "func configureOCR(_ req: VNRecognizeTextRequest) {",
                "    req.recognitionLevel = .accurate",
                '    req.recognitionLanguages = ["zh-Hans", "en-US"]',
                "}",
                "",
            ]
        ),
    )
    _write(
        root / "pyproject.toml",
        f'[project]\nname = "mini"\nversion = "{version}"\n',
    )
    _write(root / "package.json", json.dumps({"name": "mini", "version": version}))
    _write(root / "plugin.manifest.json", json.dumps({"id": "mini", "version": version}))
    _write(root / "dsh.plugin.json", json.dumps({"id": "mini", "version": version}))
    _write(
        root / "market" / "wechat-rpa-control.plugin.json",
        json.dumps({"pluginId": "mini", "version": version}),
    )
    _write(
        root / ".gitignore",
        "\n".join(
            [
                "config/plugins/",
                "config/*.jsonl",
                ".agy-staff/",
                ".env",
                "*.key",
                "decrypted_db/",
                "",
            ]
        ),
    )


class PrivacyScanGateTest(unittest.TestCase):
    def test_clean_repo_passes_with_no_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            proc = _run("privacy_scan.py", "--root", str(root), "--no-baseline")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("EXIT=0", proc.stdout)

    def test_catches_injected_secrets_and_personal_data(self) -> None:
        cases = [
            ("hardcoded_user_path", 'DATA_DIR = "' + "/Users/" + "alice/secret" + '"\n'),
            ("cn_mobile", 'PHONE = "' + "138" + "00138000" + '"\n'),
            ("wxid_" + "literal", 'TARGET = "' + "wxid_" + "real123456" + '"\n'),
            ("openai_key", 'OPENAI_KEY = "' + "sk-" + "abc123def456ghi789jkl012" + '"\n'),
            ("chatroom_literal", 'ROOM = "' + "12345678" + "@chatroom" + '"\n'),
        ]
        for pattern_name, line in cases:
            with self.subTest(pattern=pattern_name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _make_clean_mini_repo(root)
                    _write(root / "wechat_control" / "sample.py", line)
                    proc = _run("privacy_scan.py", "--root", str(root), "--no-baseline")
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertIn(pattern_name, proc.stdout)

    def test_catches_binary_personal_path_under_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            bin_path = root / "bin" / "helper-bin"
            bin_path.parent.mkdir(parents=True, exist_ok=True)
            payload = b"\xcf\xfa\xed\xfe\x00\x00" + b"/Users/" + b"alice/build\x00"
            bin_path.write_bytes(payload)
            os.chmod(bin_path, os.stat(bin_path).st_mode | stat.S_IXUSR)

            proc = _run("privacy_scan.py", "--root", str(root), "--no-baseline")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("binary_personal_path", proc.stdout)

    def test_runtime_logs_skipped_by_default_and_scanned_with_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            _write(root / "logs" / "audit.jsonl", '{"path": "' + "/Users/" + 'alice/runtime"}\n')
            proc_default = _run("privacy_scan.py", "--root", str(root), "--no-baseline")
            self.assertEqual(proc_default.returncode, 0, proc_default.stdout + proc_default.stderr)

            proc_runtime = _run("privacy_scan.py", "--root", str(root), "--no-baseline", "--include-runtime")
            self.assertEqual(proc_runtime.returncode, 1, proc_runtime.stdout + proc_runtime.stderr)
            self.assertIn("logs/audit.jsonl", proc_runtime.stdout)


class CheckLayersGateTest(unittest.TestCase):
    def test_clean_mini_repo_passes_and_skips_type_checking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            _write(
                root / "wechat_control" / "a.py",
                "\n".join(
                    [
                        "from typing import TYPE_CHECKING",
                        "if TYPE_CHECKING:",
                        "    from wechat_control import b",
                        "    from wechat_control import mcp_server",
                        "",
                    ]
                ),
            )
            _write(
                root / "wechat_control" / "b.py",
                "from wechat_control import a\n",
            )
            proc = _run("check_layers.py", "--root", str(root))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("CHECK circular_imports: PASS", proc.stdout)
            self.assertIn("CHECK mcp_server_reverse_dep: PASS", proc.stdout)

    def test_catches_injected_circular_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            _write(root / "wechat_control" / "a.py", "from wechat_control import b\n")
            _write(root / "wechat_control" / "b.py", "from . import a\n")
            proc = _run("check_layers.py", "--root", str(root))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("circular_imports: a<->b", proc.stdout)

    def test_catches_injected_mcp_server_reverse_dep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            _write(root / "wechat_control" / "business.py", "from wechat_control import mcp_server\n")
            proc = _run("check_layers.py", "--root", str(root))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("mcp_server_reverse_dep: business->mcp_server", proc.stdout)

    def test_catches_injected_fast_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            _write(
                root / "native" / "wechat_vision_ax.swift",
                "\n".join(
                    [
                        "import Vision",
                        "func badOCR(_ req: VNRecognizeTextRequest) {",
                        "    req.recognitionLevel = .fast",
                        '    req.recognitionLanguages = ["zh-Hans", "en-US"]',
                        "}",
                        "",
                    ]
                ),
            )
            proc = _run("check_layers.py", "--root", str(root))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("ocr_no_fast", proc.stdout)


class ReleaseCheckGateTest(unittest.TestCase):
    def test_consistent_mini_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            proc = _run("release_check.py", "--root", str(root), "--skip-codesign")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("EXIT=0", proc.stdout)

    def test_fails_on_mismatched_manifest_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root, version="3.2.0")
            _write(root / "package.json", json.dumps({"name": "mini", "version": "3.1.9"}))
            proc = _run("release_check.py", "--root", str(root), "--skip-codesign")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("CHECK manifest_versions: FAIL", proc.stdout)

    def test_fails_on_missing_gitignore_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_mini_repo(root)
            _write(root / ".gitignore", ".env\n*.key\n")
            proc = _run("release_check.py", "--root", str(root), "--skip-codesign")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("CHECK gitignore_entries: FAIL", proc.stdout)

    def test_real_repo_passes_release_check(self) -> None:
        proc = _run("release_check.py", "--root", str(REPO_ROOT))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("EXIT=0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
