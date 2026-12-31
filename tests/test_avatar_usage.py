import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import avatar_reason_reminder as reminder
from loading_dashboard import (
    _build_avatar_usage_payload,
    _normalize_avatar_case_number,
    _read_avatar_non_use_reasons,
    _read_avatar_result_feedback,
    _render_avatar_reason_submit_html,
    _render_avatar_result_feedback_submit_html,
    _save_avatar_non_use_reason,
    _save_avatar_result_feedback,
)


class AvatarUsageTests(unittest.TestCase):
    def test_case_number_normalization_preserves_numeric_identity(self):
        self.assertEqual(_normalize_avatar_case_number("IPS 000123"), "123")
        self.assertEqual(_normalize_avatar_case_number("000123"), "123")
        self.assertEqual(_normalize_avatar_case_number("not available"), "")
        self.assertEqual(_normalize_avatar_case_number("0"), "")
        self.assertEqual(_normalize_avatar_case_number("NA"), "")
        self.assertEqual(_normalize_avatar_case_number("not-an-ips-123"), "")

    def test_period_adoption_counts_unique_owned_cases(self):
        payload = _build_avatar_usage_payload(
            issue_rows=[
                {"engineer": "Alex Example", "case_number": 101, "issue_day": date(2026, 12, 14)},
                {"engineer": "Alex Example", "case_number": 101, "issue_day": date(2026, 12, 14)},
                {"engineer": "Alex Example", "case_number": 102, "issue_day": date(2026, 12, 15)},
                {"engineer": "Beth Example", "case_number": 201, "issue_day": date(2026, 12, 2)},
                {"engineer": "Beth Example", "case_number": 0, "issue_day": date(2026, 12, 2)},
                {"engineer": "CCG-CCE - Unassigned", "case_number": 202, "issue_day": date(2026, 12, 2)},
            ],
            use_rows=[
                {
                    "day": date(2026, 12, 15),
                    "user_name": "alex",
                    "case_nbr": "000101",
                    "use_kind": "analysis",
                    "technology": "wifi",
                    "uses": 2,
                    "analyses": 2,
                    "chats": 0,
                },
                {
                    "day": date(2026, 12, 3),
                    "user_name": "beth",
                    "case_nbr": "000201",
                    "use_kind": "chat",
                    "technology": "bt",
                    "uses": 1,
                    "analyses": 0,
                    "chats": 1,
                },
            ],
            feedback_rows=[
                {"day": date(2026, 12, 15), "source": "General", "thumbs_up": 2, "thumbs_down": 1},
            ],
            as_of=date(2026, 12, 16),
        )

        week = payload["periods"]["week"]
        self.assertEqual(week["total_issues"], 2)
        self.assertEqual(week["avatar_issues"], 1)
        self.assertEqual(week["adoption_rate"], 50.0)
        self.assertEqual(week["uses"], 2)
        self.assertEqual(week["feedback"], {"positive": 2, "negative": 1, "signals": 3})
        alex = next(row for row in week["engineers"] if row["engineer"] == "Alex Example")
        self.assertEqual(
            [(row["ips_case_number"], row["used_avatar"]) for row in alex["issues"]],
            [("101", True), ("102", False)],
        )

        month = payload["periods"]["month"]
        self.assertEqual(month["total_issues"], 3)
        self.assertEqual(month["avatar_issues"], 2)
        self.assertEqual(month["adoption_rate"], 66.7)
        self.assertEqual(len(payload["trend"]), 12)

    def test_duplicate_owner_prefers_v2_and_closed_case_is_excluded(self):
        payload = _build_avatar_usage_payload(
            issue_rows=[
                {"engineer": "Nicky Chen", "case_number": "1042634", "issue_day": date(2026, 12, 17), "source_priority": 1},
                {"engineer": "Charles Chu", "case_number": "1042634", "issue_day": date(2026, 12, 17), "source_priority": 0},
                {"engineer": "Charles Chu", "case_number": "1042635", "issue_day": date(2026, 12, 17), "is_active": False, "source_priority": 0},
            ],
            use_rows=[],
            feedback_rows=[],
            as_of=date(2026, 12, 31),
        )

        month = payload["periods"]["month"]
        owners = {
            issue["ips_case_number"]: row["engineer"]
            for row in month["engineers"]
            for issue in row["issues"]
        }
        self.assertEqual(owners, {"1042634": "Charles Chu"})

    def test_non_use_reasons_persist_by_month_and_attach_to_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp)
            saved = _save_avatar_non_use_reason(
                {
                    "ips_case_number": "000102",
                    "engineer": "Alex Example",
                    "issue_created": "2026-12-15",
                    "issue_title": "Wi-Fi roaming drop",
                    "reason_code": "missing_skill",
                    "note": "Need 11r roaming skill.md",
                },
                store_dir=store_dir,
            )
            self.assertEqual(saved["month"], "2026-12")
            self.assertEqual(saved["file"], "2026-12.json")
            month_file = store_dir / "2026-12.json"
            self.assertTrue(month_file.is_file())
            stored_doc = json.loads(month_file.read_text(encoding="utf-8"))
            self.assertEqual(stored_doc["reasons"]["102"]["reason_code"], "missing_skill")
            self.assertEqual(stored_doc["reasons"]["102"]["note"], "Need 11r roaming skill.md")

            reasons = _read_avatar_non_use_reasons(store_dir=store_dir)
            payload = _build_avatar_usage_payload(
                issue_rows=[
                    {"engineer": "Alex Example", "case_number": 102, "issue_day": date(2026, 12, 15)},
                ],
                use_rows=[],
                feedback_rows=[],
                as_of=date(2026, 12, 16),
                non_use_reasons=reasons,
            )
            self.assertTrue(len(payload["non_use_reason_options"]) >= 5)
            week = payload["periods"]["week"]
            self.assertEqual(week["non_use_reasons"][0]["code"], "missing_skill")
            self.assertEqual(week["non_use_reasons"][0]["uses"], 1)
            issue = week["engineers"][0]["issues"][0]
            self.assertEqual(issue["non_use_reason"]["reason_code"], "missing_skill")

            with self.assertRaises(ValueError):
                _save_avatar_non_use_reason(
                    {"ips_case_number": "102", "reason_code": "not_a_real_reason"},
                    store_dir=store_dir,
                )

            cleared = _save_avatar_non_use_reason(
                {"ips_case_number": "102", "issue_created": "2026-12-15", "reason_code": ""},
                store_dir=store_dir,
            )
            self.assertIsNone(cleared["entry"])
            self.assertEqual(_read_avatar_non_use_reasons(store_dir=store_dir), {})

    def test_eligible_adoption_excludes_insufficient_debug_data_but_keeps_unsupported_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp)
            _save_avatar_non_use_reason(
                {
                    "ips_case_number": "102",
                    "engineer": "Alex Example",
                    "issue_created": "2026-12-15",
                    "reason_code": "insufficient_debug_data",
                    "note": "Waiting on ETL logs",
                },
                store_dir=store_dir,
            )
            _save_avatar_non_use_reason(
                {
                    "ips_case_number": "103",
                    "engineer": "Alex Example",
                    "issue_created": "2026-12-15",
                    "reason_code": "unsupported_log_format",
                },
                store_dir=store_dir,
            )
            reasons = _read_avatar_non_use_reasons(store_dir=store_dir)
            payload = _build_avatar_usage_payload(
                issue_rows=[
                    {"engineer": "Alex Example", "case_number": 101, "issue_day": date(2026, 12, 14)},
                    {"engineer": "Alex Example", "case_number": 102, "issue_day": date(2026, 12, 15)},
                    {"engineer": "Alex Example", "case_number": 103, "issue_day": date(2026, 12, 15)},
                ],
                use_rows=[
                    {
                        "day": date(2026, 12, 15),
                        "user_name": "alex",
                        "case_nbr": "000101",
                        "use_kind": "analysis",
                        "technology": "wifi",
                        "uses": 1,
                        "analyses": 1,
                        "chats": 0,
                    },
                ],
                feedback_rows=[],
                as_of=date(2026, 12, 16),
                non_use_reasons=reasons,
            )
            week = payload["periods"]["week"]
            # Raw: 1 / 3 = 33.3%; Eligible: 1 / 2 = 50.0% (102 excluded, 103 kept)
            self.assertEqual(week["total_issues"], 3)
            self.assertEqual(week["ineligible_issues"], 1)
            self.assertEqual(week["waiting_on_logs_issues"], 1)
            self.assertEqual(week["eligible_issues"], 2)
            self.assertEqual(week["adoption_rate"], 33.3)
            self.assertEqual(week["eligible_adoption_rate"], 50.0)
            alex = week["engineers"][0]
            self.assertEqual(alex["eligible_issues"], 2)
            self.assertEqual(alex["eligible_adoption_rate"], 50.0)
            self.assertEqual(alex["waiting_on_logs_issues"], 1)

    def test_reminder_filters_pending_and_renders_dropdown_email(self):
        payload = _build_avatar_usage_payload(
            issue_rows=[
                {"engineer": "Jackx Lee", "case_number": 101, "issue_day": date(2026, 12, 14), "title": "Used case"},
                {"engineer": "Jackx Lee", "case_number": 102, "issue_day": date(2026, 12, 15), "title": "Needs reason", "url": "https://intel.lightning.force.com/case/102"},
                {"engineer": "Jackx Lee", "case_number": 103, "issue_day": date(2026, 12, 15), "title": "Already reasoned"},
            ],
            use_rows=[
                {"day": date(2026, 12, 14), "user_name": "jackleex", "case_nbr": "000101", "use_kind": "analysis", "technology": "wifi", "uses": 1, "analyses": 1, "chats": 0},
            ],
            feedback_rows=[],
            as_of=date(2026, 12, 16),
            non_use_reasons={"103": {"ips_case_number": "103", "reason_code": "missing_skill", "reason_label": "No matching skill.md for this domain/issue"}},
        )
        pending = reminder.pending_non_use_issues_by_engineer(payload, period="month")
        self.assertEqual(list(pending.keys()), ["Jackx Lee"])
        self.assertEqual([i["ips_case_number"] for i in pending["Jackx Lee"]], ["102"])

        self.assertEqual(
            reminder.resolve_engineer_email("Jackx Lee", {"jack lee": "Jackx.lee@intel.com"}),
            "Jackx.lee@intel.com",
        )

        msg = reminder.build_message(
            "Jackx Lee",
            pending["Jackx Lee"],
            base_url="https://wireless-ce-dashboard.intel.com",
            sender="bot@intel.com",
            recipient="Jackx.lee@intel.com",
            cc=[],
            subject="Daily 5 PM Reminder",
            max_issues=25,
            period="month",
        )
        html_body = msg.get_body(("html",)).get_content()
        self.assertIn("IPS 102", html_body)
        self.assertIn("Needs reason", html_body)
        self.assertIn("https://wireless-ce-dashboard.intel.com/api/avatar-non-use-reason-submit?", html_body)
        self.assertIn("reason_code=insufficient_debug_data", html_body)
        self.assertIn("reason_code=missing_skill", html_body)
        self.assertIn("Waiting on logs", html_body)
        self.assertIn("Other / Add note", html_body)

        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp)
            saved = _save_avatar_non_use_reason(
                {"ips_case_number": "102", "engineer": "Jackx Lee", "issue_created": "2026-12-15", "issue_title": "Needs reason", "reason_code": "missing_skill"},
                store_dir=store_dir,
            )
            page_html = _render_avatar_reason_submit_html(
                {"ips_case_number": "102", "engineer": "Jackx Lee", "issue_created": "2026-12-15", "issue_title": "Needs reason", "reason_code": "missing_skill"},
                saved_result=saved,
                store_dir=store_dir,
            )
            self.assertIn("Saved!", page_html)
            self.assertIn("2026-12.json", page_html)
            self.assertIn("No matching skill.md for this domain/issue", page_html)

    def test_result_feedback_persists_by_month_and_attaches_only_to_used_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp)
            saved = _save_avatar_result_feedback(
                {
                    "ips_case_number": "000101",
                    "engineer": "Alex Example",
                    "issue_created": "2026-12-15",
                    "issue_title": "Wi-Fi 11r roam failure",
                    "issue_url": "https://intel.lightning.force.com/case/101",
                    "feedback_code": "not_useful",
                    "failure_reason_code": "inaccurate_skill",
                    "skill_area": "Roaming Analysis",
                    "technology": "wifi",
                    "use_kind": "analysis",
                    "note": "Missed FT-EAP key handshake timeout in sniffer log",
                },
                store_dir=store_dir,
            )
            self.assertEqual(saved["month"], "2026-12")
            self.assertEqual(saved["file"], "2026-12.json")
            month_file = store_dir / "2026-12.json"
            self.assertTrue(month_file.is_file())
            stored_doc = json.loads(month_file.read_text(encoding="utf-8"))
            self.assertEqual(stored_doc["feedback"]["101"]["feedback_code"], "not_useful")
            self.assertEqual(stored_doc["feedback"]["101"]["failure_reason_code"], "inaccurate_skill")
            self.assertEqual(stored_doc["feedback"]["101"]["skill_area"], "Roaming Analysis")
            self.assertEqual(stored_doc["feedback"]["101"]["technology"], "wifi")
            self.assertEqual(stored_doc["feedback"]["101"]["use_kind"], "analysis")
            self.assertEqual(
                stored_doc["feedback"]["101"]["note"],
                "Missed FT-EAP key handshake timeout in sniffer log",
            )

            _save_avatar_result_feedback(
                {
                    "ips_case_number": "000103",
                    "engineer": "Alex Example",
                    "issue_created": "2026-12-15",
                    "issue_title": "Connection flow issue",
                    "feedback_code": "useful",
                    "failure_reason_code": "wrong_root_cause",
                    "skill_area": "Connection Flow",
                    "note": "Pinpointed EAPOL timeout accurately",
                },
                store_dir=store_dir,
            )
            _save_avatar_result_feedback(
                {
                    "ips_case_number": "000105",
                    "engineer": "Alex Example",
                    "issue_created": "2026-12-15",
                    "issue_title": "BIOS DSM check",
                    "feedback_code": "partial",
                    "failure_reason_code": "missed_log_evidence",
                    "skill_area": "BIOS DSM Configuration",
                    "note": "Found BIOS table but missed override bit",
                },
                store_dir=store_dir,
            )

            feedback_map = _read_avatar_result_feedback(store_dir=store_dir)
            self.assertEqual(feedback_map["103"]["failure_reason_code"], "")
            payload = _build_avatar_usage_payload(
                issue_rows=[
                    {"engineer": "Alex Example", "case_number": 101, "issue_day": date(2026, 12, 15)},
                    {"engineer": "Alex Example", "case_number": 102, "issue_day": date(2026, 12, 15)},
                    {"engineer": "Alex Example", "case_number": 103, "issue_day": date(2026, 12, 15)},
                    {"engineer": "Alex Example", "case_number": 104, "issue_day": date(2026, 12, 15)},
                    {"engineer": "Alex Example", "case_number": 105, "issue_day": date(2026, 12, 15)},
                ],
                use_rows=[
                    {
                        "day": date(2026, 12, 15),
                        "user_name": "alex",
                        "case_nbr": "000101",
                        "use_kind": "analysis",
                        "technology": "wifi",
                        "uses": 1,
                        "analyses": 1,
                        "chats": 0,
                    },
                    {
                        "day": date(2026, 12, 15),
                        "user_name": "alex",
                        "case_nbr": "000103",
                        "use_kind": "analysis",
                        "technology": "bt",
                        "uses": 1,
                        "analyses": 1,
                        "chats": 0,
                    },
                    {
                        "day": date(2026, 12, 15),
                        "user_name": "alex",
                        "case_nbr": "000104",
                        "use_kind": "chat",
                        "technology": "wifi",
                        "uses": 1,
                        "analyses": 0,
                        "chats": 1,
                    },
                    {
                        "day": date(2026, 12, 15),
                        "user_name": "alex",
                        "case_nbr": "000105",
                        "use_kind": "analysis",
                        "technology": "wifi",
                        "uses": 1,
                        "analyses": 1,
                        "chats": 0,
                    },
                ],
                feedback_rows=[],
                as_of=date(2026, 12, 16),
                result_feedback=feedback_map,
            )
            self.assertEqual([opt["code"] for opt in payload["result_feedback_options"]], ["useful", "partial", "not_useful"])
            self.assertTrue(len(payload["result_failure_reason_options"]) >= 7)
            self.assertIn("Roaming Analysis", payload["avatar_skill_options"])
            self.assertIn("GLAI", payload["avatar_skill_options"])
            self.assertIn("WiFi Sensing Proximity Proxy Init and Status", payload["avatar_skill_options"])
            week = payload["periods"]["week"]
            self.assertEqual(week["adoption_rate"], 80.0)
            self.assertEqual(week["result_feedback_count"], 2)
            self.assertEqual(week["useful_result_issues"], 1)
            self.assertEqual(week["partial_result_issues"], 1)
            self.assertEqual(week["not_useful_result_issues"], 1)
            self.assertEqual(week["rated_result_issues"], 3)
            self.assertEqual(week["unrated_result_issues"], 1)
            self.assertEqual(week["useful_result_rate"], 33.3)
            alex = week["engineers"][0]
            self.assertEqual(alex["useful_result_issues"], 1)
            self.assertEqual(alex["partial_result_issues"], 1)
            self.assertEqual(alex["not_useful_result_issues"], 1)
            self.assertEqual(alex["rated_result_issues"], 3)
            self.assertEqual(alex["unrated_result_issues"], 1)
            self.assertEqual(alex["useful_result_rate"], 33.3)
            used_not_useful = next(row for row in alex["issues"] if row["ips_case_number"] == "101")
            used_useful = next(row for row in alex["issues"] if row["ips_case_number"] == "103")
            used_partial = next(row for row in alex["issues"] if row["ips_case_number"] == "105")
            used_unrated = next(row for row in alex["issues"] if row["ips_case_number"] == "104")
            unused_issue = next(row for row in alex["issues"] if row["ips_case_number"] == "102")
            self.assertEqual(used_not_useful["avatar_technology"], "wifi")
            self.assertEqual(used_not_useful["avatar_use_kind"], "analysis")
            self.assertEqual(used_not_useful["result_feedback"]["feedback_code"], "not_useful")
            self.assertEqual(used_not_useful["result_feedback"]["failure_reason_code"], "inaccurate_skill")
            self.assertEqual(used_useful["result_feedback"]["feedback_code"], "useful")
            self.assertEqual(used_partial["result_feedback"]["feedback_code"], "partial")
            self.assertIsNone(used_unrated["result_feedback"])
            self.assertIsNone(unused_issue["result_feedback"])

            with self.assertRaises(ValueError):
                _save_avatar_result_feedback(
                    {"ips_case_number": "101", "feedback_code": "invalid_option"},
                    store_dir=store_dir,
                )
            with self.assertRaises(ValueError):
                _save_avatar_result_feedback(
                    {"ips_case_number": "101", "feedback_code": "not_useful", "failure_reason_code": "bogus"},
                    store_dir=store_dir,
                )
            with self.assertRaises(ValueError):
                _save_avatar_result_feedback(
                    {"ips_case_number": "101", "feedback_code": "partial", "failure_reason_code": ""},
                    store_dir=store_dir,
                )

            # Updating/clearing across different month files removes stale copies.
            _save_avatar_result_feedback(
                {"ips_case_number": "999", "issue_created": "2026-11-30", "feedback_code": "useful"},
                store_dir=store_dir,
            )
            _save_avatar_result_feedback(
                {
                    "ips_case_number": "999",
                    "issue_created": "2026-12-01",
                    "feedback_code": "not_useful",
                    "failure_reason_code": "missing_skill",
                },
                store_dir=store_dir,
            )
            self.assertEqual(_read_avatar_result_feedback(store_dir=store_dir)["999"]["feedback_code"], "not_useful")
            self.assertNotIn("999", json.loads((store_dir / "2026-11.json").read_text(encoding="utf-8"))["feedback"])
            _save_avatar_result_feedback(
                {"ips_case_number": "999", "issue_created": "2026-11-30", "feedback_code": ""},
                store_dir=store_dir,
            )
            self.assertNotIn("999", _read_avatar_result_feedback(store_dir=store_dir))

            cleared = _save_avatar_result_feedback(
                {"ips_case_number": "101", "issue_created": "2026-12-15", "feedback_code": ""},
                store_dir=store_dir,
            )
            self.assertIsNone(cleared["entry"])
            self.assertEqual(sorted(_read_avatar_result_feedback(store_dir=store_dir).keys()), ["103", "105"])

    def test_reminder_includes_unrated_used_avatar_issues_and_renders_submit_page(self):
        payload = _build_avatar_usage_payload(
            issue_rows=[
                {"engineer": "Jackx Lee", "case_number": 101, "issue_day": date(2026, 12, 14), "title": "Unrated used case"},
                {"engineer": "Jackx Lee", "case_number": 102, "issue_day": date(2026, 12, 15), "title": "Already rated used case"},
            ],
            use_rows=[
                {"day": date(2026, 12, 14), "user_name": "jackleex", "case_nbr": "000101", "use_kind": "analysis", "technology": "wifi", "uses": 1, "analyses": 1, "chats": 0},
                {"day": date(2026, 12, 15), "user_name": "jackleex", "case_nbr": "000102", "use_kind": "chat", "technology": "bt", "uses": 1, "analyses": 0, "chats": 1},
            ],
            feedback_rows=[],
            as_of=date(2026, 12, 16),
            result_feedback={"102": {"ips_case_number": "102", "feedback_code": "useful", "feedback_label": "Useful"}},
        )
        pending_used = reminder.pending_result_feedback_issues_by_engineer(payload, period="month")
        self.assertEqual(list(pending_used.keys()), ["Jackx Lee"])
        self.assertEqual([i["ips_case_number"] for i in pending_used["Jackx Lee"]], ["101"])

        msg = reminder.build_message(
            "Jackx Lee",
            [],
            base_url="https://wireless-ce-dashboard.intel.com",
            sender="bot@intel.com",
            recipient="Jackx.lee@intel.com",
            cc=[],
            subject="Daily 5 PM Reminder",
            max_issues=25,
            period="month",
            unrated_used_issues=pending_used["Jackx Lee"],
        )
        html_body = msg.get_body(("html",)).get_content()
        self.assertIn("Was AVATAR's analysis useful?", html_body)
        self.assertIn("https://wireless-ce-dashboard.intel.com/api/avatar-result-feedback-submit?", html_body)
        self.assertIn("feedback_code=useful", html_body)
        self.assertIn("feedback_code=partial", html_body)
        self.assertIn("feedback_code=not_useful", html_body)
        self.assertIn("failure_reason_code=missing_skill", html_body)
        self.assertIn("failure_reason_code=inaccurate_skill", html_body)

        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp)
            saved = _save_avatar_result_feedback(
                {"ips_case_number": "101", "engineer": "Jackx Lee", "issue_created": "2026-12-14", "feedback_code": "useful"},
                store_dir=store_dir,
            )
            page_html = _render_avatar_result_feedback_submit_html(
                {"ips_case_number": "101", "engineer": "Jackx Lee", "issue_created": "2026-12-14", "feedback_code": "useful"},
                saved_result=saved,
                store_dir=store_dir,
            )
            self.assertIn("Saved!", page_html)
            self.assertIn("2026-12.json", page_html)
            self.assertIn("Roaming Analysis", page_html)

            # One-click email GET for partial/not_useful can save without requiring failure_reason_code.
            one_click_partial = _save_avatar_result_feedback(
                {"ips_case_number": "101", "engineer": "Jackx Lee", "issue_created": "2026-12-14", "feedback_code": "partial"},
                store_dir=store_dir,
                require_failure_reason=False,
            )
            self.assertEqual(one_click_partial["entry"]["feedback_code"], "partial")
            self.assertEqual(one_click_partial["entry"]["failure_reason_code"], "")

    def test_usage_deduplicates_cases_handles_boundary_uses_and_ignores_zero_activity(self):
        payload = _build_avatar_usage_payload(
            issue_rows=[
                # Current owner in ips_jira_bugs_v2 (appears first) without URL
                {"engineer": "Alex Example", "case_number": 501, "issue_day": date(2026, 12, 14), "title": "Roam drop"},
                # Legacy duplicate in ips_jira_bugs under previous owner with URL
                {
                    "engineer": "Beth Example",
                    "case_number": 501,
                    "issue_day": date(2026, 12, 10),
                    "title": "Old title",
                    "url": "https://intel.lightning.force.com/case/501",
                },
                # Case with only zero-activity telemetry row
                {"engineer": "Alex Example", "case_number": 502, "issue_day": date(2026, 12, 15), "title": "Zero use"},
            ],
            use_rows=[
                # Logged on Sunday UTC before Monday Dec 14 week start
                {
                    "day": date(2026, 12, 13),
                    "user_name": "alex",
                    "case_nbr": "000501",
                    "use_kind": "analysis",
                    "technology": "wifi",
                    "uses": 1,
                    "analyses": 1,
                    "chats": 0,
                },
                # Zero-activity row should not mark case 502 as used
                {
                    "day": date(2026, 12, 15),
                    "user_name": "alex",
                    "case_nbr": "000502",
                    "use_kind": "analysis",
                    "technology": "wifi",
                    "uses": 0,
                    "analyses": 0,
                    "chats": 0,
                },
            ],
            feedback_rows=[],
            as_of=date(2026, 12, 16),
        )
        week = payload["periods"]["week"]
        # Only Alex owns 501 and 502; Beth should not appear as a duplicate owner.
        self.assertEqual([row["engineer"] for row in week["engineers"]], ["Alex Example"])
        self.assertEqual(week["total_issues"], 2)
        self.assertEqual(week["avatar_issues"], 1)
        self.assertEqual(week["adoption_rate"], 50.0)
        issues_by_id = {row["ips_case_number"]: row for row in week["engineers"][0]["issues"]}
        self.assertTrue(issues_by_id["501"]["used_avatar"])
        self.assertEqual(issues_by_id["501"]["url"], "https://intel.lightning.force.com/case/501")
        self.assertFalse(issues_by_id["502"]["used_avatar"])
        # Zero-activity row should not count toward weekly trend avatar_cases.
        current_week_trend = payload["trend"][-1]
        self.assertEqual(current_week_trend["avatar_cases"], 0)
        self.assertEqual(current_week_trend["active_users"], 0)


if __name__ == "__main__":
    unittest.main()
