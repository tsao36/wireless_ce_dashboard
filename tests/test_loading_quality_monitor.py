import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from loading_quality_monitor import (
    _ai_candidates,
    _email_report,
    _send_anomaly_emails,
    audit_snapshot,
    finding_fingerprint,
    inspect_title,
    monitor_is_due,
)
from pathlib import Path
from tempfile import TemporaryDirectory


class LoadingQualityMonitorTests(unittest.TestCase):
    def test_realistic_tag_only_title_is_flagged(self):
        self.assertEqual(
            inspect_title("[HP][Huaqin][OB3 Anyal][TWL][AX211][Win11]"),
            "tag_only_title",
        )

    def test_tag_only_warning_explains_loading_risk_and_action(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "A",
                "issue_details": [{
                    "ips_case_number": "1035972",
                    "ips_title": "[HP][Huaqin][OB3][TWL][AX211][Win11]",
                    "category": "Audio",
                    "issue_weight": 2.28,
                    "created": "2026-11-20",
                }],
            }],
        }

        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        finding = next(item for item in report["findings"] if item["code"] == "tag_only_title")

        self.assertIn("does not state the symptom", finding["message"])
        self.assertIn("Audio", finding["message"])
        self.assertIn("2.28", finding["message"])
        self.assertIn("open the source issue", finding["message"].lower())

    def test_descriptive_title_is_accepted(self):
        self.assertIsNone(inspect_title("[HP][Win11] Wi-Fi disconnects after waking from sleep"))

    def test_missing_titles_are_flagged(self):
        self.assertEqual(inspect_title(""), "missing_title")
        self.assertEqual(inspect_title("WIFI-972814"), "identifier_only_title")
        self.assertEqual(inspect_title("test"), "too_little_title_detail")

    def test_old_and_non_customer_submissions_are_candidates(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "A",
                "issue_details": [{
                    "source_type": "jira",
                    "jira_id": "WIFI-1",
                    "ips_title": "Test JIRA case promotion as part of a sanity test - Please ignore the case",
                    "category": "Need-Triage",
                    "issue_weight": 1.0,
                    "created": "2026-10-01",
                }],
            }],
        }
        report = audit_snapshot(
            payload,
            now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc),
            old_issue_days=30,
        )
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("old_active_issue", codes)
        self.assertIn("suspicious_non_customer_title", codes)

    def test_ips_issue_without_valid_url_is_flagged(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "A",
                "issue_details": [{
                    "ips_case_number": "1039578",
                    "ips_url": "",
                    "ips_title": "Wi-Fi slow performance during validation",
                    "issue_weight": 2.32,
                }],
            }],
        }
        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        self.assertIn("missing_ips_url", {finding["code"] for finding in report["findings"]})

    def test_weighted_load_and_issue_count_are_reconciled(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "A",
                "weighted_loading_value": 2.0,
                "active_uips": 1,
                "jira": 0,
                "active_hsd": 0,
                "issue_details": [{"ips_case_number": "1", "ips_title": "Wi-Fi disconnects after resume from sleep", "issue_weight": 1.0}],
            }],
        }
        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("weighted_load_mismatch", codes)
        self.assertEqual(report["status"], "error")

    def test_display_only_stale_linked_issues_are_not_audited_as_active(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "Steven1 Chen", "weighted_loading_value": 0,
                "active_uips": 0, "jira": 0, "active_hsd": 0,
                "issue_details": [{
                    "ips_case_number": "1036399", "hsd_id": "14029015089",
                    "ips_title": "test", "created": "2026-01-01", "is_stale": True,
                }],
            }],
        }
        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        self.assertEqual(report["findings"], [])

    def test_duplicate_issue_assignments_are_errors(self):
        issue = {
            "source_type": "jira",
            "ips_case_number": "1033992",
            "ips_title": "Wi-Fi connection drops repeatedly after resume from sleep",
            "jira_id": "WIFI-972814",
            "issue_weight": 1.0,
            "category": "Need-Triage",
        }
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [
                {"name": "A", "issue_details": [dict(issue)]},
                {"name": "B", "issue_details": [dict(issue)]},
            ],
        }
        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        duplicate = [finding for finding in report["findings"] if finding["code"] == "duplicate_issue_assignment"]
        self.assertEqual(len(duplicate), 2)
        self.assertNotIn("duplicate_issue_title", {finding["code"] for finding in report["findings"]})
        self.assertEqual(report["status"], "error")

    def test_duplicate_secondary_hsd_is_detected_without_self_duplicates(self):
        issue = {"ips_title": "Wi-Fi disconnects after resume from sleep", "issue_weight": 1,
                 "created": "2026-11-25"}
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [
                {"name": "A", "issue_details": [dict(issue, hsd_id="10", hsd_ids=["10", "20"])]},
                {"name": "B", "issue_details": [dict(issue, hsd_id="20", hsd_ids=["20"])]},
            ],
        }
        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        duplicates = [finding["identifier"] for finding in report["findings"]
                      if finding["code"] == "duplicate_issue_assignment"]
        self.assertEqual(duplicates, ["20"])

    def test_duplicate_titles_on_distinct_issues_are_ai_candidates(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "A",
                "issue_details": [
                    {
                        "ips_case_number": "1039550",
                        "ips_url": "https://intel.lightning.force.com/case/1039550",
                        "ips_title": "[NVL][Samsung] Data TPUT performance decreases on 11n 44ch Downlink",
                        "issue_weight": 2.64,
                    },
                    {
                        "ips_case_number": "1039614",
                        "ips_url": "https://intel.lightning.force.com/case/1039614",
                        "ips_title": "  [nvl][samsung]   Data TPUT performance decreases on 11n 44ch Downlink ",
                        "issue_weight": 2.64,
                    },
                ],
            }],
        }

        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        duplicates = [finding for finding in report["findings"] if finding["code"] == "duplicate_issue_title"]
        self.assertEqual(len(duplicates), 2)
        self.assertEqual({finding["ips_case_number"] for finding in duplicates}, {"1039550", "1039614"})
        self.assertTrue(all(finding["duplicate_issue_count"] == 2 for finding in duplicates))
        self.assertEqual(len(_ai_candidates(report["findings"])), 2)
        self.assertEqual(report["status"], "warning")

    def test_ai_candidates_merge_multiple_signals_for_one_issue(self):
        findings = [
            {"jira_id": "BT-1", "owner": "A", "title": "Test", "code": "old_active_issue"},
            {"jira_id": "BT-1", "owner": "A", "title": "Test", "code": "too_little_title_detail"},
        ]
        candidates = _ai_candidates(findings)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(len(candidates[0]["signals"]), 2)

    def test_warning_email_has_bilingual_issue_blocks(self):
        report = {
            "status": "warning",
            "snapshot_generated_at": "2026-11-29T08:00:00+00:00",
            "issue_count": 5,
            "findings": [{
                "owner": "Frank Lee",
                "severity": "warning",
                "code": "tag_only_title",
                "ips_case_number": "1035972",
                "jira_id": "WIFI-123456",
                "title": "[Lenovo][BE211]",
                "source_url": "https://intel.lightning.force.com/lightning/r/Case/example/view",
                "category": "Audio",
                "issue_weight": 2.28,
                "message": "The title lacks a symptom and the loading weight may be unsupported.",
            }],
            "ai_review": [{
                "ips_case_number": "1035972",
                "recommendation": "investigate",
                "confidence": 0.9,
                "reason": "The title cannot validate the Audio category.",
            }],
        }
        settings = {"SMTP_FROM": "monitor@example.com"}
        with (
            patch("loading_quality_monitor.load_smtp_settings", return_value=settings),
            patch("loading_quality_monitor.require_sending_settings"),
            patch("loading_quality_monitor.send_messages") as send_messages,
        ):
            _email_report(report, ["engineer@example.com"])

        body = send_messages.call_args.args[0][0].get_body(("plain",)).get_content()
        self.assertIn("Issue IPS 1035972 / Jira WIFI-123456", body)
        self.assertIn("Identifiers / 識別碼: IPS 1035972; Jira WIFI-123456", body)
        self.assertIn("Why flagged / 通知原因", body)
        self.assertIn("Impact / 可能影響", body)
        self.assertIn("Action / 建議處理", body)
        self.assertEqual(body.count("Action / 建議處理"), 1)
        self.assertNotIn("  EN:", body)
        self.assertNotIn("  中文:", body)
        self.assertIn("Category / 分類: Audio | Weight / 權重: 2.28", body)
        self.assertIn("Open source issue / 開啟來源問題: https://intel.lightning.force.com", body)
        self.assertIn("Open bug dashboard / 開啟問題儀表板: https://wireless-ce-dashboard.intel.com/", body)
        self.assertIn("AI review / AI 判讀", body)
        self.assertIn("AI checks / AI 檢查條件", body)
        self.assertIn("title detail / 標題資訊", body)
        self.assertIn("category-weight consistency / 分類與權重一致性", body)
        self.assertIn("age and active status / 問題年齡與狀態", body)
        html_body = send_messages.call_args.args[0][0].get_body(("html",)).get_content()
        self.assertIn('href="https://intel.lightning.force.com/lightning/r/Case/example/view"', html_body)
        self.assertIn('href="https://wireless-ce-dashboard.intel.com/"', html_body)

    def test_anomaly_email_routes_to_engineer_and_jonathan(self):
        report = {
            "status": "warning",
            "findings": [{"owner": "Frank Lee", "ips_case_number": "1", "message": "Bad title"}],
            "ai_review": [],
        }
        with patch("loading_quality_monitor._email_report") as email_report:
            _send_anomaly_emails(report)
        recipients = email_report.call_args.args[1]
        self.assertIn("frank.lee@intel.com", recipients)
        self.assertIn("jonathan.tsao@intel.com", recipients)

    def test_count_mismatch_routes_only_to_data_owner(self):
        mismatch = {"owner": "Frank Lee", "code": "issue_count_mismatch", "message": "Counts differ"}
        issue = {"owner": "Frank Lee", "code": "old_active_issue", "jira_id": "WIFI-1", "message": "Old"}
        report = {"status": "error", "findings": [mismatch, issue], "ai_review": []}
        with patch.dict("loading_quality_monitor.os.environ", {"LOADING_QUALITY_SUPERVISOR_EMAIL": "manager@example.com"}), \
             patch("loading_quality_monitor._email_report") as email_report:
            _send_anomaly_emails(report)
        data_report, data_recipients = email_report.call_args_list[0].args
        engineer_report, engineer_recipients = email_report.call_args_list[1].args
        self.assertEqual(data_recipients, ["jonathan.tsao@intel.com"])
        self.assertEqual(data_report["findings"], [mismatch])
        self.assertIn("frank.lee@intel.com", engineer_recipients)
        self.assertEqual(engineer_report["findings"], [issue])

    def test_duplicate_title_email_suggests_correcting_source_record(self):
        report = {"findings": [{"owner": "Frank Lee", "code": "duplicate_issue_title", "jira_id": "WIFI-1", "message": "Matching title"}]}
        with (patch("loading_quality_monitor.load_smtp_settings", return_value={"SMTP_FROM": "monitor@example.com"}),
              patch("loading_quality_monitor.create_invitation", return_value="test-token"),
              patch("loading_quality_monitor.require_sending_settings"),
              patch("loading_quality_monitor.send_messages") as send_messages):
            _email_report(report, ["engineer@example.com"])
        body = send_messages.call_args.args[0][0].get_body(("plain",)).get_content()
        self.assertIn("confirm whether they represent the same work", body)
        self.assertIn("update the appropriate source record", body)

    def test_aged_issue_email_includes_response_link_without_duplicate_jira(self):
        report = {"findings": [{"owner": "Yu-Wei Chen", "code": "old_active_issue", "jira_id": "BT-537756", "message": "Old"}]}
        with (patch("loading_quality_monitor.load_smtp_settings", return_value={"SMTP_FROM": "monitor@example.com"}),
              patch("loading_quality_monitor.create_invitation", return_value="test-token"),
              patch("loading_quality_monitor.require_sending_settings"),
              patch("loading_quality_monitor.send_messages") as send_messages):
            _email_report(report, ["engineer@example.com"])
        message = send_messages.call_args.args[0][0]
        for subtype in ("plain", "html"):
            body = message.get_body((subtype,)).get_content()
            self.assertIn("loading_feedback.html#test-token", body)
            self.assertNotIn("Jira BT-537756 / Jira BT-537756", body)
            self.assertNotIn("Jira BT-537756; Jira BT-537756", body)
            self.assertIn("pending management review", body)

    def test_count_mismatch_email_describes_data_owner_action(self):
        report = {"findings": [{"owner": "Frank Lee", "code": "issue_count_mismatch", "message": "Counts differ"}]}
        with (patch("loading_quality_monitor.load_smtp_settings", return_value={"SMTP_FROM": "monitor@example.com"}),
              patch("loading_quality_monitor.require_sending_settings"),
              patch("loading_quality_monitor.send_messages") as send_messages):
            _email_report(report, ["jonathan.tsao@intel.com"])
        body = send_messages.call_args.args[0][0].get_body(("plain",)).get_content()
        self.assertIn("Reconcile the issue details with the active counts", body)

    def test_monitor_runs_every_two_days(self):
        with TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            report_path.write_text('{"checked_at": "2026-11-27T12:00:00+00:00"}', encoding="utf-8")
            now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
            self.assertTrue(monitor_is_due(report_path, now=now, interval_days=2))
            self.assertFalse(monitor_is_due(report_path, now=now, interval_days=3))

    def test_fingerprint_ignores_snapshot_timestamp(self):
        finding = {"severity": "warning", "code": "tag_only_title", "ips_case_number": "1"}
        first = {"findings": [finding], "checked_at": "2026-11-26T12:00:00"}
        second = {"findings": [finding], "checked_at": "2026-11-26T13:00:00"}
        self.assertEqual(finding_fingerprint(first), finding_fingerprint(second))

    def test_no_reply_excluded_issues_are_not_audited_as_active(self):
        payload = {
            "generated_at": "2026-11-26T12:00:00+00:00",
            "rows": [{
                "name": "Zhiqiang Cai",
                "weighted_loading_value": 0,
                "active_uips": 0,
                "jira": 0,
                "active_hsd": 0,
                "issue_details": [{
                    "source_type": "jira",
                    "jira_id": "WIFI-555",
                    "ips_title": "Old issue with no reply",
                    "created": "2026-01-01",
                    "issue_weight": 2.0,
                    "excluded_no_reply": True,
                }],
            }],
        }
        report = audit_snapshot(payload, now=datetime(2026, 11, 26, 13, tzinfo=timezone.utc))
        self.assertEqual(report["findings"], [])

    def test_run_monitor_sends_warning_once_when_policy_version_changes(self):
        import json
        from loading_quality_monitor import NOTIFICATION_POLICY_VERSION, run_monitor

        with TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot_path = root / "snapshot.json"
            report_path = root / "report.json"
            state_path = root / "state.json"
            now_iso = datetime.now(timezone.utc).isoformat()
            snapshot = {
                "generated_at": now_iso,
                "rows": [{
                    "name": "Zhiqiang Cai",
                    "weighted_loading_value": 2.0,
                    "active_uips": 0,
                    "jira": 1,
                    "active_hsd": 0,
                    "issue_details": [{
                        "source_type": "jira",
                        "jira_id": "WIFI-555",
                        "ips_title": "Wi-Fi disconnects repeatedly after sleep resume",
                        "category": "Connectivity",
                        "created": "2026-01-01",
                        "issue_weight": 2.0,
                    }],
                }],
            }
            snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
            fp = finding_fingerprint(audit_snapshot(snapshot))
            # Pre-policy state has same fingerprint, no policy_version
            state_path.write_text(json.dumps({"fingerprint": fp, "updated_at": now_iso}), encoding="utf-8")

            with patch("loading_quality_monitor._send_anomaly_emails") as send_emails:
                run_monitor(
                    snapshot_path,
                    report_path,
                    state_path=state_path,
                    enable_ai=False,
                    enable_email=True,
                )
                self.assertEqual(send_emails.call_count, 1)
                saved_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_state["policy_version"], NOTIFICATION_POLICY_VERSION)

                # Second run with same findings and updated policy_version does not resend
                run_monitor(
                    snapshot_path,
                    report_path,
                    state_path=state_path,
                    enable_ai=False,
                    enable_email=True,
                )
                self.assertEqual(send_emails.call_count, 1)


if __name__ == "__main__":
    unittest.main()
