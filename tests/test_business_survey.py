"""Unit and integration tests for the Business Info Questionnaire (v3.2.3)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wechat_control.engine import WeChatControlEngine  # noqa: E402
from wechat_control.mcp_server import WeChatMCPServer, create_http_server  # noqa: E402
from wechat_control.tenant_profile import compute_business_survey_completion  # noqa: E402
from wechat_control.web_console import render_web_console_html  # noqa: E402


class BusinessSurveyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tdir = Path(self._tmp.name)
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
        self.engine.auth_grant(["*"], authorized_by="unit-test-survey")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_missing_required_fields_rejected(self) -> None:
        res = self.engine.submit_business_survey({"businessName": "星河定制家居"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "missing_required_fields")
        missing_keys = {m["key"] for m in res["missingFields"]}
        self.assertEqual(
            missing_keys,
            {"ownerName", "industryCategory", "productSummary", "replyTone"},
        )

    def test_02_submit_syncs_all_subsystems_idempotently(self) -> None:
        payload = {
            "businessName": "星河定制家居",
            "ownerName": "陈经理",
            "industryCategory": "定制家居/装修",
            "productSummary": "主打 ENF 级实木多层板全屋定制，提供免费上门量尺和 3D 效果图",
            "replyTone": "亲切口语（像微信朋友聊，分短句少用书面腔）",
            "ownerAliases": ["Kevin-华东区", "陈哥"],
            "targetCustomers": ["新房业主/家庭决策人", "老客户复购/转介绍"],
            "coreAdvantages": ["免费上门/一对一方案评估", "环保/正品资质保障"],
            "pricePolicy": "先了解需求再报价",
            "priceRange": "投影 899-1380 元/平米",
            "commonFaqs": "工期多久？|常规下单后 25-30 天上门安装\n环保等级怎么保证？|全系 ENF 级板材并附质检报告",
            "forbiddenRules": [
                "禁止未确认直接承诺最低价、额外打折或赠品",
                "禁止出现一二三点长篇书面清单或明显AI机器人腔",
            ],
            "greetingTemplate": "你好呀，我是星河定制家居的陈经理，看到你在咨询全屋定制，这边加你微信发案例参考～",
            "leadChannels": ["抖音引流", "飞书"],
            "defaultRemarkPrefix": "星河抖音-",
            "testContacts": ["测试小号A"],
        }

        res1 = self.engine.submit_business_survey(payload)
        self.assertTrue(res1["ok"], res1)
        self.assertTrue(res1["completion"]["completed"])
        self.assertEqual(res1["completion"]["filledRequired"], 5)
        self.assertEqual(res1["completion"]["filledOptional"], 9)
        self.assertEqual(res1["completion"]["percent"], 100)
        self.assertTrue(res1["profile"]["onboardingCompleted"])
        self.assertEqual(res1["profile"]["mode"], "customer")

        # Knowledge base entries created (1 overview + 1 tone + 1 price + 2 FAQs = 5 survey entries)
        kb1 = self.engine.knowledge.list_entries(include_drafts=True, limit=500)
        survey_entries1 = [e for e in kb1["entries"] if e.get("source") == "business-survey"]
        self.assertEqual(len(survey_entries1), 5)

        # Negative constraints active & matched
        self.assertEqual(res1["synced"]["negativeConstraints"], 2)
        matched_neg = self.engine.supervisor_eval.match_negative_constraints("最低价打折多少钱", limit=5)
        self.assertTrue(any("最低价" in c["ruleText"] for c in matched_neg))

        # Test contact marked
        tcs = {c["displayName"] for c in self.engine.supervisor_eval.list_test_contacts()}
        self.assertIn("测试小号A", tcs)

        # Douyin funnel config updated
        funnel_cfg = self.engine.douyin_funnel.overview()["config"]
        self.assertEqual(funnel_cfg["wechatRemarkPrefix"], "星河抖音-")
        self.assertIn("星河定制家居", funnel_cfg["wechatGreetingTemplate"])

        # Re-submitting updates existing survey KB entries & constraints without duplicates
        payload2 = dict(payload)
        payload2["priceRange"] = "投影 999-1480 元/平米"
        payload2["forbiddenRules"] = ["禁止未确认直接承诺最低价、额外打折或赠品"]
        res2 = self.engine.submit_business_survey(payload2)
        self.assertTrue(res2["ok"], res2)
        kb2 = self.engine.knowledge.list_entries(include_drafts=True, limit=500)
        survey_entries2 = [e for e in kb2["entries"] if e.get("source") == "business-survey"]
        self.assertEqual(len(survey_entries2), 5)
        price_entry = next(e for e in survey_entries2 if "报价策略" in e["title"])
        self.assertIn("999-1480", price_entry["body"])
        self.assertEqual(res2["synced"]["negativeConstraints"], 1)

        # Reload via compute_business_survey_completion
        comp = compute_business_survey_completion(self.engine.tenant.get_profile())
        self.assertTrue(comp["completed"])

    def test_03_http_and_mcp_business_survey_roundtrip(self) -> None:
        mcp = WeChatMCPServer(self.engine)
        tools_res = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        self.assertIn("get_business_survey", tool_names)
        self.assertIn("submit_business_survey", tool_names)

        # MCP initial read -> incomplete
        g_mcp = mcp.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_business_survey", "arguments": {}},
        })
        g_data = json.loads(g_mcp["result"]["content"][0]["text"])
        self.assertTrue(g_data["ok"])
        self.assertFalse(g_data["completion"]["completed"])
        self.assertIn("industryOptions", g_data["schema"])

        # HTTP loopback server check
        srv = create_http_server(self.engine, "127.0.0.1", 0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            # Bad POST -> HTTP 400
            req_bad = urllib.request.Request(
                f"{base}/api/business-survey",
                data=json.dumps({"businessName": "缺项企业"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=10)
            self.assertEqual(ctx.exception.code, 400)
            bad_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(bad_body["error_code"], "missing_required_fields")

            # Valid POST -> HTTP 200
            req_ok = urllib.request.Request(
                f"{base}/api/business-survey",
                data=json.dumps({
                    "businessName": "青松职业教育",
                    "ownerName": "赵老师",
                    "industryCategory": "教育培训/课程",
                    "productSummary": "提供设计师与剪辑实战就业训练营，支持免费试听",
                    "replyTone": "亲切口语（像微信朋友聊，分短句少用书面腔）",
                    "leadChannels": ["小红书"],
                }, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                ok_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ok_body["ok"])
                self.assertEqual(ok_body["survey"]["defaultRemarkPrefix"], "小红书引流-")

            # GET reflects saved completion
            with urllib.request.urlopen(f"{base}/api/business-survey", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                st_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st_body["completion"]["completed"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_04_web_console_markers_modern_dialog_and_js_syntax(self) -> None:
        html = render_web_console_html()
        for marker in (
            "topBusinessSurveyBtn",
            "topBusinessSurveyBadge",
            "businessSurveyDialog",
            "openBusinessSurveyModal",
            "closeBusinessSurveyModal",
            "submitBusinessSurveyForm",
            'closedby="any"',
            "overscroll-behavior: contain",
            ":user-invalid",
            "showModal()",
        ):
            self.assertIn(marker, html)
        # Native <dialog> must not duplicate ARIA modal attributes
        self.assertNotIn('<dialog id="businessSurveyDialog" class="bs-dialog" role="dialog"', html)
        self.assertNotIn('id="businessSurveyDialog" aria-modal="true"', html)
        self.assertNotIn("window.confirm(", html)

        node_bin = shutil.which("node") or "/Users/mac/.local/node/node-v24.16.0-darwin-arm64/bin/node"
        if Path(node_bin).exists():
            scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
            self.assertGreaterEqual(len(scripts), 1)
            js_file = self.tdir / "web_console_survey_check.js"
            js_file.write_text("\n\n".join(scripts), encoding="utf-8")
            proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
