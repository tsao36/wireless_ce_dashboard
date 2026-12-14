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

from loading_feedback import create_invitation, invitation_context, save_response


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