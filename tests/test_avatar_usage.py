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
    _render_avatar_reason_submit_html,
    _save_avatar_non_use_reason,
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


if __name__ == "__main__":
    unittest.main()
