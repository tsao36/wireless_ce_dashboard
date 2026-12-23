import json
import threading
import unittest
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from loading_feedback import (
    attach_loading_feedback,
    create_invitation,
    invitation_context,
    load_feedback_summary,
    save_response,
)


class LoadingFeedbackTests(unittest.TestCase):
    def test_context_does_not_save_response_and_submit_preserves_findings(self):
        with TemporaryDirectory() as directory:
            store = Path(directory)
            findings = [{"code": "old_active_issue", "jira_id": "BT-537756", "owner": "Yu-Wei Chen"}]
            token = create_invitation(findings, "2026-12-14", store)
            self.assertEqual(len(invitation_context(token, store)["choices"]), 5)
            self.assertFalse((store / "responses").exists())
            result = save_response(token, "blocked", "Need help", store)
            saved = json.loads((store / "responses" / f"{result['response_id']}.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["findings"], findings)
            self.assertEqual(saved["follow_up_status"], "pending_review")
            self.assertIn("escalation owner", saved["suggested_management_action"])

    def test_invalid_token_choice_and_long_comment_are_rejected(self):
        with TemporaryDirectory() as directory:
            store = Path(directory)
            token = create_invitation([{"code": "duplicate_issue_title"}], "today", store)
            for args in [("invalid", "same_work", ""), (token, "active", ""), (token, "same_work", "x" * 1001)]:
                with self.assertRaises(ValueError):
                    save_response(*args, store_path=store)
            self.assertFalse((store / "responses").exists())

    def test_unsupported_findings_do_not_create_invitation(self):
        with TemporaryDirectory() as directory:
            self.assertEqual(create_invitation([{"code": "issue_count_mismatch"}], "today", Path(directory)), "")

    def test_http_submission_saves_private_record(self):
        import loading_dashboard

        with TemporaryDirectory() as directory:
            store = Path(directory)
            token = create_invitation([{"code": "old_active_issue", "owner": "Test Engineer", "jira_id": "TEST-1"}], "today", store)
            server = ThreadingHTTPServer(("127.0.0.1", 0), loading_dashboard.LoadingDashboardHandler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with (patch.object(loading_dashboard, "invitation_context", partial(invitation_context, store_path=store)),
                      patch.object(loading_dashboard, "save_response", partial(save_response, store_path=store))):
                    def post(operation, payload, site="same-origin"):
                        request = Request(base + "/api/loading-feedback/" + operation, data=json.dumps(payload).encode(),
                                          headers={"Content-Type": "application/json", "Sec-Fetch-Site": site})
                        with urlopen(request, timeout=5) as response:
                            return json.load(response)
                    self.assertEqual(len(post("context", {"token": token})["choices"]), 5)
                    self.assertFalse((store / "responses").exists())
                    saved = post("respond", {"token": token, "reason": "active", "comment": "Progressing"})
                    self.assertTrue((store / "responses" / f"{saved['response_id']}.json").is_file())
                    with self.assertRaises(HTTPError) as blocked:
                        post("respond", {"token": token, "reason": "active"}, "cross-site")
                    self.assertEqual(blocked.exception.code, 403)
                    with self.assertRaises(HTTPError) as private:
                        urlopen(base + "/.loading_feedback/responses/anything.json", timeout=5)
                    self.assertEqual(private.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()
                worker.join(timeout=5)

    def test_summary_ranks_top_reasons_deduplicates_and_attaches_to_bugs(self):
        with TemporaryDirectory() as directory:
            store = Path(directory)
            t1 = create_invitation([{
                "code": "old_active_issue",
                "owner": "Timdaway Lai",
                "jira_id": "WIFI-955384",
                "hsd_id": "22023454699",
                "title": "WiFi blocking DRIPS",
                "age_days": 104,
            }], "2026-12-22T14:00:00", store)
            t2 = create_invitation([{
                "code": "old_active_issue",
                "owner": "Matt Chen",
                "jira_id": "BT-531161",
                "title": "Bluetooth lost",
                "age_days": 75,
            }], "2026-12-22T14:00:00", store)
            t3 = create_invitation([{
                "code": "old_active_issue",
                "owner": "Frank Lee",
                "ips_case_number": "1041814",
                "title": "Enterprise auth issue",
                "age_days": 40,
            }], "2026-12-22T14:00:00", store)

            # Submit an earlier response then supersede it for the same issue
            save_response(t1, "active", "Working on logs", store)
            save_response(t1, "waiting", "Waiting on MSFT", store)
            save_response(t2, "waiting", "Waiting on OEM", store)
            save_response(t3, "blocked", "Need firmware team", store)

            summary = load_feedback_summary(store)
            self.assertEqual(summary["summary"]["total_responses"], 4)
            self.assertEqual(summary["summary"]["old_active_responded"], 3)
            self.assertEqual(summary["summary"]["old_active_invited"], 3)
            self.assertEqual(summary["summary"]["top_reason"]["reason"], "waiting")
            self.assertEqual(summary["summary"]["top_reason"]["count"], 2)
            self.assertAlmostEqual(summary["summary"]["top_reason"]["share_pct"], 66.7)
            self.assertEqual(summary["old_active_reasons"][0]["reason"], "waiting")
            self.assertEqual(summary["old_active_reasons"][1]["reason"], "blocked")

            rows = [{
                "name": "Timdaway Lai",
                "issue_details": [
                    {"jira_id": "wifi-955384", "ips_case_number": "", "hsd_id": ""},
                    {"jira_id": "", "ips_case_number": "1041814", "hsd_id": ""},
                    {"jira_id": "WIFI-999999", "ips_case_number": "", "hsd_id": ""},
                ],
            }]
            attached = attach_loading_feedback(rows, summary)
            self.assertNotIn("loading_feedback", rows[0]["issue_details"][0])
            self.assertEqual(attached[0]["issue_details"][0]["loading_feedback"]["reason"], "waiting")
            self.assertEqual(attached[0]["issue_details"][0]["loading_feedback"]["comment"], "Waiting on MSFT")
            self.assertEqual(attached[0]["issue_details"][1]["loading_feedback"]["reason"], "blocked")
            self.assertNotIn("loading_feedback", attached[0]["issue_details"][2])

    def test_http_summary_endpoint_returns_aggregated_feedback(self):
        import loading_dashboard

        with TemporaryDirectory() as directory:
            store = Path(directory)
            token = create_invitation([{
                "code": "old_active_issue",
                "owner": "Timdaway Lai",
                "jira_id": "WIFI-977186",
                "title": "6E countries",
                "age_days": 35,
            }], "2026-12-22T14:00:00", store)
            save_response(token, "waiting", "Checking SW change", store)
            server = ThreadingHTTPServer(("127.0.0.1", 0), loading_dashboard.LoadingDashboardHandler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with patch.object(loading_dashboard, "load_feedback_summary", partial(load_feedback_summary, store_path=store)):
                    with urlopen(base + "/api/loading-feedback/summary", timeout=5) as response:
                        payload = json.load(response)
                    self.assertEqual(payload["summary"]["old_active_responded"], 1)
                    self.assertEqual(payload["summary"]["top_reason"]["reason"], "waiting")
                    self.assertIn("WIFI-977186", payload["issue_feedback"]["jira"])
            finally:
                server.shutdown()
                server.server_close()
                worker.join(timeout=5)