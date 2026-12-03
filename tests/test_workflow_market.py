"""Unit and integration tests for the Workflow Plugin Market (Official + Community)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.auth_gate import ALL_CAPABILITIES  # noqa: E402
from wechat_control.engine import WeChatControlEngine  # noqa: E402
from wechat_control.mcp_server import WeChatMCPServer, create_http_server  # noqa: E402
from wechat_control.web_console import render_web_console_html  # noqa: E402
from wechat_control.workflow_market import PLUGIN_MANIFEST_SCHEMA  # noqa: E402


def _build_zip_bytes(entries: Dict[str, Any], *, extra_infos: List[tuple] | None = None) -> bytes:
    """Build an in-memory zip archive from {arcname: str|bytes} plus optional raw ZipInfo tuples."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, content in entries.items():
            raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            zf.writestr(arcname, raw)
        for zi, raw in (extra_infos or []):
            zf.writestr(zi, raw)
    return buf.getvalue()


def _sample_manifest(
    *,
    plugin_id: str = "sample-pack",
    version: str = "1.0.0",
    trust_tier: str = "community",
    permissions: List[str] | None = None,
    runners: Dict[str, Any] | None = None,
    workflows: List[Any] | None = None,
    schema: str = PLUGIN_MANIFEST_SCHEMA,
) -> Dict[str, Any]:
    return {
        "schema": schema,
        "id": plugin_id,
        "name": "Sample Pack",
        "version": version,
        "description": "Test workflow plugin",
        "author": "Test Author",
        "category": "custom-workflow",
        "trustTier": trust_tier,
        "permissions": permissions if permissions is not None else [],
        "runners": runners if runners is not None else {},
        "workflows": workflows if workflows is not None else ["workflows/wf-sample.json"],
    }


def _sample_workflow(wf_id: str = "wf-sample", *, use_runner: bool = False) -> Dict[str, Any]:
    steps: List[Dict[str, Any]]
    if use_runner:
        steps = [
            {
                "step": 1,
                "action": "plugin_runner",
                "title": "Run plugin runner",
                "runner": "demo_runner",
                "command": "noop",
                "params": {},
            }
        ]
    else:
        steps = [
            {"step": 1, "action": "activate_app", "title": "Activate TextEdit", "launchIfNeeded": True},
            {"step": 2, "action": "wait_and_read", "title": "Read text", "delaySec": 0.05},
        ]
    return {
        "id": wf_id,
        "name": f"Sample {wf_id}",
        "summary": "Declarative test workflow",
        "targetApp": {"bundleID": "com.apple.TextEdit", "name": "TextEdit", "appPath": "/Users/mac/LocalOnly.app"},
        "parameters": [{"name": "note", "label": "Note", "defaultValue": "hello"}],
        "steps": steps,
        "stats": {"runs": 99},
        "createdAt": "2026-01-01T00:00:00Z",
    }


def _http_json(url: str, *, method: str = "GET", body: Dict[str, Any] | None = None) -> tuple:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class WorkflowPluginMarketTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tdir = Path(self._tmp.name)

        def _unreachable_http(url: str, timeout: float = 8.0) -> bytes:
            raise urllib.error.URLError(f"Simulated network failure for {url} (timeout={timeout})")

        self.engine = WeChatControlEngine(
            auth_file_path=self.tdir / "studio_auth.json",
            bindings_file_path=self.tdir / "bound_contacts.json",
            knowledge_db_path=self.tdir / "kb.sqlite",
            audit_log_path=self.tdir / "audit.jsonl",
            personas_file_path=self.tdir / "personas.json",
            monitor_state_path=self.tdir / "mon.json",
            monitor_events_path=self.tdir / "mon.jsonl",
            snapshots_dir=self.tdir / "snaps",
            reports_dir=self.tdir / "reports",
        )
        self.engine.workflow_market._http_fetcher = _unreachable_http
        self.engine.auth_grant(ALL_CAPABILITIES, authorized_by="unit-test-market")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_manifest_validation_zip_slip_symlink_and_hygiene(self) -> None:
        market = self.engine.workflow_market

        # Missing manifest.json
        no_manifest = _build_zip_bytes({"README.md": "hi"})
        res_no_manifest = market._validate_zip_bytes(no_manifest)
        self.assertFalse(res_no_manifest["ok"])
        self.assertEqual(res_no_manifest["error_code"], "INVALID_MANIFEST")

        # Invalid schema, missing id, missing version, path traversal in workflow path
        bad_cases = [
            _sample_manifest(schema="wrong.schema/0"),
            _sample_manifest(plugin_id="Bad_ID!"),
            _sample_manifest(plugin_id=""),
            _sample_manifest(version=""),
            _sample_manifest(workflows=["../outside.json"]),
            _sample_manifest(trust_tier="untrusted"),
        ]
        for bad_mf in bad_cases:
            zbytes = _build_zip_bytes(
                {
                    "manifest.json": json.dumps(bad_mf),
                    "workflows/wf-sample.json": json.dumps(_sample_workflow()),
                }
            )
            r = market._validate_zip_bytes(zbytes)
            self.assertFalse(r["ok"], bad_mf)
            self.assertIn(r["error_code"], ("INVALID_MANIFEST", "ZIP_SLIP_BLOCKED"))

        # Zip-slip traversal entry (`../`)
        slip_bytes = _build_zip_bytes(
            {
                "manifest.json": json.dumps(_sample_manifest()),
                "workflows/wf-sample.json": json.dumps(_sample_workflow()),
                "../evil.txt": "pwned",
            }
        )
        r_slip = market._validate_zip_bytes(slip_bytes)
        self.assertFalse(r_slip["ok"])
        self.assertEqual(r_slip["error_code"], "ZIP_SLIP_BLOCKED")

        # Leading slash entry (`/etc/passwd`)
        abs_bytes = _build_zip_bytes(
            {
                "manifest.json": json.dumps(_sample_manifest()),
                "workflows/wf-sample.json": json.dumps(_sample_workflow()),
                "/etc/passwd": "root:x:0:0",
            }
        )
        r_abs = market._validate_zip_bytes(abs_bytes)
        self.assertFalse(r_abs["ok"])
        self.assertEqual(r_abs["error_code"], "ZIP_SLIP_BLOCKED")

        # Symlink entry blocked
        sym_zi = zipfile.ZipInfo("workflows/link.json")
        sym_zi.create_system = 3
        sym_zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        sym_bytes = _build_zip_bytes(
            {
                "manifest.json": json.dumps(_sample_manifest()),
                "workflows/wf-sample.json": json.dumps(_sample_workflow()),
            },
            extra_infos=[(sym_zi, b"/etc/passwd")],
        )
        r_sym = market._validate_zip_bytes(sym_bytes)
        self.assertFalse(r_sym["ok"])
        self.assertEqual(r_sym["error_code"], "ZIP_SLIP_BLOCKED")

        # Secret/PII hygiene warning emitted on valid archive
        secret_bytes = _build_zip_bytes(
            {
                "manifest.json": json.dumps(_sample_manifest()),
                "workflows/wf-sample.json": json.dumps(_sample_workflow()),
                "README.md": "Never commit token sk-1234567890abcdef123456",
            }
        )
        r_sec = market._validate_zip_bytes(secret_bytes)
        self.assertTrue(r_sec["ok"], r_sec)
        self.assertTrue(any("secret" in w.lower() or "openai" in w.lower() for w in r_sec["warnings"]))

    def test_02_sha256_mismatch_and_permission_approval_gate(self) -> None:
        reg_dir = self.tdir / "tampered_reg"
        dist_dir = reg_dir / "dist"
        dist_dir.mkdir(parents=True)

        zip_bytes = _build_zip_bytes(
            {
                "manifest.json": json.dumps(_sample_manifest(plugin_id="tamper-test")),
                "workflows/wf-sample.json": json.dumps(_sample_workflow()),
            }
        )
        zip_file = dist_dir / "tamper-test-1.0.0.zip"
        zip_file.write_bytes(zip_bytes)

        idx = {
            "schema": "wechatbot.plugin-index/1",
            "plugins": [
                {
                    "id": "tamper-test",
                    "name": "Tamper Test",
                    "version": "1.0.0",
                    "trustTier": "community",
                    "downloadUrl": "dist/tamper-test-1.0.0.zip",
                    "sha256": "0" * 64,
                }
            ],
        }
        idx_path = reg_dir / "index.json"
        idx_path.write_text(json.dumps(idx), encoding="utf-8")
        self.engine.market_add_source(str(idx_path), name="Tamper Reg", source_id="tamper-reg")

        mismatch = self.engine.market_install_plugin(plugin_id="tamper-test", source_id="tamper-reg")
        self.assertFalse(mismatch["ok"])
        self.assertEqual(mismatch["error_code"], "SHA256_MISMATCH")

        # Permission gate on zip with declared permissions
        perm_zip = self.tdir / "perm-pack.zip"
        perm_zip.write_bytes(
            _build_zip_bytes(
                {
                    "manifest.json": json.dumps(
                        _sample_manifest(
                            plugin_id="perm-pack",
                            permissions=["cli:md2wechat", "ego_browser:mp.weixin.qq.com"],
                        )
                    ),
                    "workflows/wf-sample.json": json.dumps(_sample_workflow()),
                }
            )
        )
        blocked = self.engine.market_install_plugin(zip_path=str(perm_zip), approve_permissions=False)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error_code"], "PERMISSION_APPROVAL_REQUIRED")
        self.assertEqual(blocked["requiredPermissions"], ["cli:md2wechat", "ego_browser:mp.weixin.qq.com"])
        self.assertFalse((self.engine.workflow_market.plugins_dir / "perm-pack").exists())

        approved = self.engine.market_install_plugin(zip_path=str(perm_zip), approve_permissions=True)
        self.assertTrue(approved["ok"], approved)
        self.assertTrue((self.engine.workflow_market.plugins_dir / "perm-pack").is_dir())

    def test_03_official_wechat_content_publisher_lifecycle_and_shadow_runs(self) -> None:
        # Clean isolated start has 0 plugin workflows and 0 installed plugins
        initial_wfs = self.engine.app_use_list_workflows()
        self.assertTrue(initial_wfs["ok"])
        self.assertEqual([w for w in initial_wfs["workflows"] if w.get("source") == "plugin"], [])
        self.assertEqual(self.engine.market_list_installed()["count"], 0)

        # Catalog lists official pack as not installed
        cat = self.engine.market_list_catalog(trust_tier="official")
        self.assertTrue(cat["ok"])
        pub_entry = next(p for p in cat["plugins"] if p["id"] == "wechat-content-publisher")
        self.assertEqual(pub_entry["trustTier"], "official")
        self.assertFalse(pub_entry["installed"])
        self.assertEqual(pub_entry["workflowCount"], 5)

        # Install without permission approval -> blocked
        gate = self.engine.market_install_plugin(plugin_id="wechat-content-publisher", approve_permissions=False)
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["error_code"], "PERMISSION_APPROVAL_REQUIRED")
        self.assertEqual(len(gate["requiredPermissions"]), 3)

        # Approve & install
        inst = self.engine.market_install_plugin(plugin_id="wechat-content-publisher", approve_permissions=True)
        self.assertTrue(inst["ok"], inst)
        self.assertEqual(inst["workflowCount"], 5)
        plugin_dir = self.engine.workflow_market.plugins_dir / "wechat-content-publisher"
        self.assertTrue(plugin_dir.is_dir())

        # All 5 workflows appear with trustTier == "official"
        wfs_after = self.engine.app_use_list_workflows()["workflows"]
        plugin_wfs = [w for w in wfs_after if w.get("source") == "plugin"]
        self.assertEqual(len(plugin_wfs), 5)
        expected_ids = {
            "wf-wechat-channels-publish-video",
            "wf-wechat-channels-publish-images",
            "wf-wechat-channels-post-comment",
            "wf-wechat-mp-publish-article",
            "wf-wechat-mp-publish-pictures",
        }
        self.assertEqual({w["id"] for w in plugin_wfs}, expected_ids)
        for w in plugin_wfs:
            self.assertEqual(w["trustTier"], "official")
            self.assertEqual(w["pluginId"], "wechat-content-publisher")
            self.assertTrue(w["readonlyTemplate"])

        # Cannot delete plugin template workflow directly
        del_res = self.engine.app_use.delete_workflow("wf-wechat-channels-publish-video")
        self.assertFalse(del_res["ok"])
        self.assertEqual(del_res["error_code"], "PLUGIN_WORKFLOW_READONLY")

        # Run all 5 official plugin workflows in shadow mode (real Node ESM runners)
        for wf_id in sorted(expected_ids):
            run_res = self.engine.app_use_run_workflow(workflow_id=wf_id, dry_run=False, execution_mode="shadow")
            self.assertTrue(run_res["ok"], f"{wf_id} shadow failed: {run_res}")
            self.assertEqual(run_res["executionMode"], "shadow")
            self.assertGreaterEqual(len(run_res.get("shadowPreviews") or []), 1)
            runner_step = next(s for s in run_res["stepResults"] if s.get("action") == "plugin_runner")
            self.assertTrue(runner_step["ok"])
            self.assertEqual(runner_step["runnerMode"], "shadow")

        # Non-plugin workflow CANNOT invoke plugin_runner (dry-run & shadow)
        rogue_wf = _sample_workflow("wf-rogue-runner", use_runner=True)
        for mode_kw in ({"dry_run": True}, {"dry_run": False, "execution_mode": "shadow"}):
            denied = self.engine.app_use_run_workflow(workflow=rogue_wf, **mode_kw)
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["error_code"], "PLUGIN_RUNNER_DENIED")

        # Disable -> 5 workflows vanish
        dis = self.engine.market_toggle_plugin("wechat-content-publisher", False)
        self.assertTrue(dis["ok"])
        self.assertFalse(dis["enabled"])
        self.assertEqual([w for w in self.engine.app_use_list_workflows()["workflows"] if w.get("source") == "plugin"], [])
        denied_disabled = self.engine.app_use_run_workflow(
            workflow={**plugin_wfs[0]},
            dry_run=False,
            execution_mode="shadow",
        )
        self.assertFalse(denied_disabled["ok"])
        self.assertEqual(denied_disabled["error_code"], "PLUGIN_RUNNER_DENIED")

        # Re-enable -> 5 workflows reappear
        ena = self.engine.market_toggle_plugin("wechat-content-publisher", True)
        self.assertTrue(ena["ok"])
        self.assertTrue(ena["enabled"])
        self.assertEqual(len([w for w in self.engine.app_use_list_workflows()["workflows"] if w.get("source") == "plugin"]), 5)

        # Uninstall -> plugin dir completely deleted with 0 residue
        uninst = self.engine.market_uninstall_plugin("wechat-content-publisher")
        self.assertTrue(uninst["ok"])
        self.assertTrue(uninst["removedDir"])
        self.assertFalse(plugin_dir.exists())
        self.assertEqual(self.engine.market_list_installed()["count"], 0)
        self.assertEqual([w for w in self.engine.app_use_list_workflows()["workflows"] if w.get("source") == "plugin"], [])

    def test_04_community_self_publishing_roundtrip(self) -> None:
        # Save a custom declarative workflow containing machine-specific fields
        custom_wf = _sample_workflow("wf-community-notes")
        saved = self.engine.app_use.save_workflow(custom_wf)
        self.assertTrue(saved["ok"], saved)

        # Packaging a plugin_runner workflow via self-service packager must be rejected
        bad_pkg = self.engine.market_package_plugin(
            plugin_id="bad-runner-pack",
            name="Bad Runner Pack",
            workflows=[_sample_workflow("wf-has-runner", use_runner=True)],
        )
        self.assertFalse(bad_pkg["ok"])
        self.assertEqual(bad_pkg["error_code"], "PURE_DECLARATIVE_REQUIRED")

        # Package local workflow into community plugin + publish to temp registry
        temp_reg = self.tdir / "community_reg"
        pkg = self.engine.market_package_plugin(
            plugin_id="community-notes-pack",
            name="Community Notes Pack",
            version="1.2.0",
            description="Shareable TextEdit notes workflow",
            author="Alice",
            category="productivity",
            trust_tier="community",
            tags=["notes", "textedit"],
            workflow_ids=["wf-community-notes"],
            publish_to_registry_path=str(temp_reg),
        )
        self.assertTrue(pkg["ok"], pkg)
        zip_path = Path(pkg["zipPath"])
        self.assertTrue(zip_path.is_file())
        self.assertEqual(pkg["sha256"], hashlib.sha256(zip_path.read_bytes()).hexdigest())
        self.assertEqual(pkg["catalogEntry"]["id"], "community-notes-pack")
        self.assertEqual(pkg["catalogEntry"]["trustTier"], "community")
        self.assertEqual(pkg["catalogEntry"]["permissions"], [])
        self.assertIn("Harzva/app-use", pkg["submissionMarkdown"])
        self.assertIn(pkg["sha256"], pkg["submissionMarkdown"])
        self.assertTrue((temp_reg / "dist" / "community-notes-pack-1.2.0.zip").is_file())
        self.assertTrue((temp_reg / "index.json").is_file())

        # Validate generated zip and verify machine metadata was stripped
        val = self.engine.market_validate_plugin(zip_path=str(zip_path))
        self.assertTrue(val["ok"], val)
        self.assertEqual(val["workflowCount"], 1)
        with zipfile.ZipFile(zip_path, "r") as zf:
            packaged_wf = json.loads(zf.read("workflows/wf-community-notes.json").decode("utf-8"))
        self.assertNotIn("stats", packaged_wf)
        self.assertNotIn("createdAt", packaged_wf)
        self.assertNotIn("appPath", packaged_wf.get("targetApp") or {})

        # Install 0-permission community zip WITHOUT approve_permissions=True
        inst = self.engine.market_install_plugin(zip_path=str(zip_path), approve_permissions=False)
        self.assertTrue(inst["ok"], inst)
        self.assertEqual(inst["plugin"]["trustTier"], "community")

        # Run installed community workflow in dry-run
        self.engine._run_native = lambda args, timeout=15.0: {"ok": False}  # type: ignore[method-assign]
        dry = self.engine.app_use_run_workflow(
            workflow={**packaged_wf, "pluginId": "community-notes-pack", "source": "plugin"},
            dry_run=True,
        )
        self.assertTrue(dry["ok"], dry)
        self.assertTrue(dry["dryRun"])

        # Uninstall cleanly
        uninst = self.engine.market_uninstall_plugin("community-notes-pack")
        self.assertTrue(uninst["ok"])
        self.assertFalse((self.engine.workflow_market.plugins_dir / "community-notes-pack").exists())

    def test_05_sources_resilience_and_base64_install(self) -> None:
        # Built-in source cannot be removed
        rem_builtin = self.engine.market_remove_source("official-default")
        self.assertFalse(rem_builtin["ok"])
        self.assertEqual(rem_builtin["error_code"], "CANNOT_REMOVE_BUILTIN_SOURCE")

        # Add unreachable HTTP source -> catalog still succeeds with warning
        add_bad = self.engine.market_add_source(
            "https://invalid.example.local/index.json",
            name="Unreachable Mirror",
            source_id="bad-mirror",
        )
        self.assertTrue(add_bad["ok"])
        cat = self.engine.market_list_catalog()
        self.assertTrue(cat["ok"])
        self.assertTrue(any(w.get("sourceId") == "bad-mirror" for w in cat["warnings"]))
        self.assertGreaterEqual(cat["count"], 1)

        rem_bad = self.engine.market_remove_source("bad-mirror")
        self.assertTrue(rem_bad["ok"])
        self.assertTrue(rem_bad["removed"])

        # Base64 .zip upload install
        zbytes = _build_zip_bytes(
            {
                "manifest.json": json.dumps(_sample_manifest(plugin_id="b64-pack", trust_tier="local")),
                "workflows/wf-sample.json": json.dumps(_sample_workflow("wf-b64-sample")),
            }
        )
        b64 = "data:application/zip;base64," + base64.b64encode(zbytes).decode("ascii")
        val_b64 = self.engine.market_validate_plugin(zip_base64=b64)
        self.assertTrue(val_b64["ok"], val_b64)
        inst_b64 = self.engine.market_install_plugin(zip_base64=b64, filename="b64-pack.zip")
        self.assertTrue(inst_b64["ok"], inst_b64)
        self.assertEqual(inst_b64["plugin"]["trustTier"], "local")
        self.assertTrue(self.engine.market_uninstall_plugin("b64-pack")["ok"])

    def test_06_http_endpoints_and_mcp_tool_dispatch(self) -> None:
        mcp = WeChatMCPServer(self.engine)
        tools_res = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        expected_mcp_tools = {
            "market_list_catalog",
            "market_list_installed",
            "market_list_sources",
            "market_add_source",
            "market_validate_plugin",
            "market_install_plugin",
            "market_toggle_plugin",
            "market_uninstall_plugin",
            "market_package_plugin",
        }
        self.assertTrue(expected_mcp_tools.issubset(tool_names))

        # MCP round-trip: package -> validate -> install -> toggle -> uninstall
        mcp_pkg = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "market_package_plugin",
                    "arguments": {
                        "plugin_id": "mcp-pack",
                        "name": "MCP Pack",
                        "workflows": [_sample_workflow("wf-mcp-demo")],
                    },
                },
            }
        )
        pkg_data = json.loads(mcp_pkg["result"]["content"][0]["text"])
        self.assertTrue(pkg_data["ok"], pkg_data)

        mcp_val = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "market_validate_plugin", "arguments": {"zip_path": pkg_data["zipPath"]}},
            }
        )
        self.assertTrue(json.loads(mcp_val["result"]["content"][0]["text"])["ok"])

        mcp_inst = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "market_install_plugin", "arguments": {"zip_path": pkg_data["zipPath"]}},
            }
        )
        self.assertTrue(json.loads(mcp_inst["result"]["content"][0]["text"])["ok"])

        mcp_un = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "market_uninstall_plugin", "arguments": {"plugin_id": "mcp-pack"}},
            }
        )
        self.assertTrue(json.loads(mcp_un["result"]["content"][0]["text"])["ok"])

        # Ephemeral HTTP server tests for /api/market/*
        srv = create_http_server(self.engine, "127.0.0.1", 0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            st, cat = _http_json(f"{base}/api/market/catalog")
            self.assertEqual(st, 200)
            self.assertTrue(cat["ok"])
            self.assertGreaterEqual(cat["count"], 1)

            st, srcs = _http_json(f"{base}/api/market/sources")
            self.assertEqual(st, 200)
            self.assertTrue(srcs["ok"])

            st, inst_list = _http_json(f"{base}/api/market/installed")
            self.assertEqual(st, 200)
            self.assertEqual(inst_list["count"], 0)

            # Package via HTTP
            st, h_pkg = _http_json(
                f"{base}/api/market/package",
                method="POST",
                body={
                    "pluginId": "http-pack",
                    "name": "HTTP Pack",
                    "workflows": [_sample_workflow("wf-http-demo")],
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(h_pkg["ok"])

            # Validate via HTTP
            st, h_val = _http_json(
                f"{base}/api/market/validate",
                method="POST",
                body={"zipPath": h_pkg["zipPath"]},
            )
            self.assertEqual(st, 200)
            self.assertTrue(h_val["ok"])

            # Install official plugin without approval -> 400 PERMISSION_APPROVAL_REQUIRED
            st, h_gate = _http_json(
                f"{base}/api/market/install",
                method="POST",
                body={"pluginId": "wechat-content-publisher", "approvePermissions": False},
            )
            self.assertEqual(st, 400)
            self.assertEqual(h_gate["error_code"], "PERMISSION_APPROVAL_REQUIRED")

            # Install with approval -> 200
            st, h_inst = _http_json(
                f"{base}/api/market/install",
                method="POST",
                body={"pluginId": "wechat-content-publisher", "approvePermissions": True},
            )
            self.assertEqual(st, 200)
            self.assertTrue(h_inst["ok"])

            # Toggle & uninstall via HTTP
            st, h_tog = _http_json(
                f"{base}/api/market/toggle",
                method="POST",
                body={"pluginId": "wechat-content-publisher", "enabled": False},
            )
            self.assertEqual(st, 200)
            self.assertFalse(h_tog["enabled"])

            st, h_un = _http_json(
                f"{base}/api/market/uninstall",
                method="POST",
                body={"pluginId": "wechat-content-publisher"},
            )
            self.assertEqual(st, 200)
            self.assertTrue(h_un["ok"])

            # Add & remove custom source via HTTP
            st, h_add_s = _http_json(
                f"{base}/api/market/sources",
                method="POST",
                body={"url": "https://example.invalid/index.json", "name": "Temp", "sourceId": "http-tmp-src"},
            )
            self.assertEqual(st, 200)
            self.assertTrue(h_add_s["ok"])

            st, h_rem_s = _http_json(
                f"{base}/api/market/sources",
                method="POST",
                body={"action": "remove", "sourceId": "http-tmp-src"},
            )
            self.assertEqual(st, 200)
            self.assertTrue(h_rem_s["removed"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_07_web_console_market_markers_and_js_syntax(self) -> None:
        html = render_web_console_html()
        for marker in (
            "marketStudioCard",
            "marketSourcesDetails",
            "mktPermDialog",
            "mktPackagerDialog",
            "插件市场（按需扩展）",
            "打包我的工作流为插件",
            "/api/market/catalog",
            "/api/market/sources",
            "/api/market/install",
            "/api/market/toggle",
            "/api/market/uninstall",
            "/api/market/package",
            "[官方插件]",
            "[社区插件]",
            "[本地插件]",
        ):
            self.assertIn(marker, html)

        # Native <dialog> elements should not duplicate ARIA modal attributes
        self.assertNotIn('id="mktPermDialog" class="bs-dialog" role="dialog"', html)
        self.assertNotIn('id="mktPackagerDialog" class="bs-dialog" role="dialog"', html)

        node_bin = shutil.which("node") or "/Users/mac/.local/node/node-v24.16.0-darwin-arm64/bin/node"
        self.assertTrue(Path(node_bin).exists(), f"node binary not found at {node_bin}")
        scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
        self.assertGreaterEqual(len(scripts), 1)
        js_file = self.tdir / "web_console_market_check.js"
        js_file.write_text("\n\n".join(scripts), encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
