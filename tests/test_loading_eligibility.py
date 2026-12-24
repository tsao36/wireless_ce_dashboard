import json
import os
import smtplib
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
from psycopg2.extras import RealDictCursor

from APIs.Sherlock import PostgresCustomerEngineeringDb as config
import offload_reporter_issues as offload
import loading_dashboard as dashboard


class FieldIssueOffloadTests(unittest.TestCase):
    def test_field_issue_active_expr_treats_close_pending_as_inactive(self):
        expr = dashboard._field_issue_active_expr({"ips_status", "ips_sub_status", "jira_status"})
        self.assertIn("ips_sub_status", expr)
        self.assertIn("CLOSE-PENDING", expr)
        self.assertIn("CLOSE_PENDING", expr)

    def setUp(self):
        self.real_load_field_issues = dashboard._load_field_issues
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bucket = Path(self.directory.name) / "requests.sqlite3"
        self.issue = {"ips_case_number": "123", "active": True, "engineer": "Frank Lee", "ips_title": "Field issue title", "ips_url": "https://ips.example/123"}
        self.rows = [{"name": "Frank Lee", "weighted_loading_value": 0}, {"name": "KJ Fang", "weighted_loading_value": 1}, {"name": "Matt Chen", "weighted_loading_value": 0}, {"name": "Charles Chu", "weighted_loading_value": 2}]
        self.patches = [
            patch.object(dashboard, "FIELD_OFFLOAD_BUCKET", self.bucket),
            patch.object(dashboard, "FIELD_OFFLOAD_HISTORY", Path(self.directory.name) / "history.json"),
            patch.object(dashboard, "SYSTEM_OFFLOAD_HISTORY", Path(self.directory.name) / "system.json"),
            patch.object(dashboard, "_load_field_issues", return_value={"issues": [self.issue]}),
            patch.object(dashboard, "_load_test_team_loading", return_value={"rows": self.rows}),
            patch.object(offload, "_load_reporter_email_map", return_value={"kj fang": "kj@example.com"}),
            patch("smtp_mailer.load_smtp_settings", return_value={"SMTP_HOST": "smtp.example", "SMTP_FROM": "sender@example.com"}),
            patch("smtp_mailer.send_messages", return_value=0),
        ]
        for item in self.patches:
            mock = item.start()
            self.addCleanup(item.stop)
        self.send = mock

    def test_selects_lowest_wifi_and_sends_request_once(self):
        result = dashboard._submit_field_issue_offload("123")
        self.assertEqual(result["engineer"], "KJ Fang")
        message = self.send.call_args.args[0][0]
        self.assertEqual(message["To"], "kj@example.com")
        self.assertEqual(message["Cc"], "jonathan.tsao@intel.com")
        for expected in ("KJ Fang", "IPS 123", "assign IPS 123 to yourself", "Field issue title", "https://ips.example/123", "Handsfree"):
            self.assertIn(expected, message.get_content() + str(message["Subject"]))
        with closing(sqlite3.connect(self.bucket)) as bucket:
            self.assertEqual(bucket.execute("SELECT status FROM requests").fetchone()[0], "sent")
            self.assertTrue(bucket.execute("SELECT sent_at FROM requests").fetchone()[0])
        with self.assertRaisesRegex(ValueError, "already been submitted"):
            dashboard._submit_field_issue_offload("123")
        self.send.assert_called_once()

    def test_history_tracks_assignment_and_preserves_observed_completion(self):
        dashboard._submit_field_issue_offload("123")
        history_file = Path(self.directory.name) / "history.json"
        entry = json.loads(history_file.read_text(encoding="utf-8"))["entries"][0]
        self.assertEqual(entry["case_number"], "123")
        self.assertEqual(entry["receiving_engineer"], "KJ Fang")
        self.assertTrue(entry["sent_at"])
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = [[("engineer",)], [("123", " KJ Fang ")], [("engineer",)], [("123", "Frank Lee")]]
        with patch.object(dashboard.psycopg2, "connect", return_value=connection):
            assigned = dashboard._field_offload_history()["entries"][0]
            self.assertTrue(assigned["assigned_at"])
            changed = dashboard._field_offload_history()["entries"][0]
        self.assertEqual(changed["current_engineer"], "Frank Lee")
        self.assertEqual(changed["assigned_at"], assigned["assigned_at"])
        self.assertEqual(json.loads(history_file.read_text(encoding="utf-8"))["entries"][0]["current_engineer"], "Frank Lee")

    def test_failed_or_uncertain_email_is_not_recorded_as_sent(self):
        self.send.side_effect = OSError("connection lost")
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            dashboard._submit_field_issue_offload("123")
        self.assertEqual(dashboard._field_offload_history(refresh_assignments=False)["entries"], [])

    def test_legacy_sent_time_is_not_invented(self):
        with closing(sqlite3.connect(self.bucket)) as bucket:
            bucket.execute("CREATE TABLE requests (case_number TEXT, title TEXT, url TEXT, source_engineer TEXT, receiving_engineer TEXT, weighted_loading REAL, created_at TEXT, status TEXT)")
            bucket.execute("INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ("123", "Title", "https://ips.example/123", "Frank Lee", "KJ Fang", 1, "2026-01-02T03:04:05", "sent"))
            bucket.commit()
        entry = dashboard._field_offload_history(refresh_assignments=False)["entries"][0]
        self.assertEqual(entry["sent_at"], "")
        self.assertEqual(entry["requested_at"], "2026-01-02T03:04:05")

    def test_imports_system_recommendations_and_ignores_trigger_notifications(self):
        source = Path(self.directory.name) / "system.json"
        source.write_text(json.dumps({"entries": [
            {"created_at": "2026-01-02T03:04:05+00:00", "table": "ips_jira_bugs", "ips_case_number": "456",
             "issue_title": "Issue", "receiving_reporter": "KJ Fang", "overloaded_reporter": "Frank Lee",
             "status": "realized", "realized_at": "2026-01-03T03:04:05+00:00"},
            {"created_at": "2026-01-02T03:04:05+00:00", "status": "trigger_cleared"},
        ]}), encoding="utf-8")
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value.fetchall.side_effect = [[("engineer",)], [("456", "KJ Fang")]]
        with patch.object(dashboard.psycopg2, "connect", return_value=connection):
            entries = dashboard._field_offload_history()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["origin"], "system")
        self.assertEqual(entries[0]["source_table"], "ips_jira_bugs")
        self.assertEqual(entries[0]["sent_at"], "2026-01-02T03:04:05+00:00")
        self.assertEqual(entries[0]["assigned_at"], "2026-01-03T03:04:05+00:00")

    def test_periodic_refresh_tracks_offload_history(self):
        stop = MagicMock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        with patch.object(dashboard, "_start_snapshot_refresh"), patch.object(dashboard, "_field_offload_history") as history, patch.dict(os.environ, {"PRIZE_MONITOR_ENABLED": "0"}):
            dashboard._refresh_loading_periodically(stop)
        history.assert_called_once_with()

    def test_submit_accepts_non_field_issue_and_normalizes_number(self):
        self.issue["ips_title"] = "Wireless connectivity"
        result = dashboard._submit_field_issue_offload("00123")
        self.assertEqual(result["case_number"], "123")
        self.patches[3].get_original()[0].assert_called_once_with(case_number="123")
        self.assertIn("Wireless connectivity", self.send.call_args.args[0][0].get_content())

    def test_mock_notification_is_unmistakably_test_only(self):
        result = dashboard._submit_field_issue_offload(
            "TEST-20261210123456",
            test_issue={
                "active": True,
                "engineer": "Frank Lee",
                "ips_title": "TEST ONLY - Mock IPS",
                "ips_url": "https://ips.example.invalid/TEST-20261210123456",
            },
        )
        message = self.send.call_args.args[0][0]
        self.assertIn("TEST ONLY", message["Subject"])
        self.assertIn("TEST ONLY", message.get_content())
        self.assertEqual(message["Cc"], "jonathan.tsao@intel.com")
        self.assertEqual(result["case_number"], "TEST-20261210123456")

    def test_direct_lookup_filters_by_number_not_title(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = [
            [("engineer",), ("ips_case_number",), ("ips_title",), ("ips_url",), ("ips_status",)],
            [("Frank Lee", 123, "Wireless connectivity", "https://ips.example/123", "Open", True, None)],
        ]
        with patch.object(dashboard.psycopg2, "connect", return_value=connection):
            result = self.real_load_field_issues(case_number="123")
        query, parameters = cursor.execute.call_args.args
        self.assertIn("ips_case_number::text = %s", str(query))
        self.assertNotIn("ILIKE", str(query))
        self.assertEqual(parameters, ("123",))
        self.assertEqual(result["issues"][0]["ips_title"], "Wireless connectivity")
        connection.close.assert_called_once()

    def test_rejected_email_can_be_retried(self):
        self.send.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            dashboard._submit_field_issue_offload("123")
        self.send.return_value = 0
        self.assertEqual(dashboard._submit_field_issue_offload("123")["engineer"], "KJ Fang")

    def test_uncertain_delivery_prevents_duplicate(self):
        self.send.side_effect = OSError("connection lost")
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            dashboard._submit_field_issue_offload("123")
        with self.assertRaisesRegex(ValueError, "already been submitted"):
            dashboard._submit_field_issue_offload("123")

    def test_smtp_auth_rejection_marks_request_retryable(self):
        self.send.side_effect = smtplib.SMTPAuthenticationError(535, b"authentication failed")
        with self.assertRaisesRegex(RuntimeError, "no email was sent"):
            dashboard._submit_field_issue_offload("123")
        with closing(sqlite3.connect(self.bucket)) as bucket:
            self.assertEqual(bucket.execute("SELECT status FROM requests").fetchone()[0], "failed")

    def test_simultaneous_requests_send_only_one_email(self):
        sending = threading.Event()
        release = threading.Event()

        def send_once(*args):
            sending.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release sender")
            return 0

        self.send.side_effect = send_once
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(dashboard._submit_field_issue_offload, "123")
            try:
                self.assertTrue(sending.wait(5))
                with self.assertRaisesRegex(ValueError, "already been submitted"):
                    dashboard._submit_field_issue_offload("123")
            finally:
                release.set()
            self.assertEqual(first.result()["engineer"], "KJ Fang")
        self.send.assert_called_once()

    def test_only_active_cases_with_safe_links_can_be_requested(self):
        for change in ({"active": False}, {"ips_url": "javascript:alert(1)"}, {"ips_title": ""}):
            with self.subTest(change=change):
                original = self.issue.copy()
                self.issue.update(change)
                with self.assertRaises(ValueError):
                    dashboard._submit_field_issue_offload("123")
                self.issue.clear()
                self.issue.update(original)
        self.send.assert_not_called()

    def test_no_eligible_receiver(self):
        with self.assertRaisesRegex(ValueError, "No eligible Wi-Fi"):
            dashboard._select_field_issue_offload_receiver([self.rows[0], self.rows[2]], "Frank Lee")


class LoadingTitleTests(unittest.TestCase):
    def test_snapshot_defaults_to_current_issue_table(self):
        with unittest.mock.patch.dict(os.environ, {"DB_TABLE": ""}), unittest.mock.patch(
            "sys.argv", ["offload_reporter_issues.py"]
        ):
            self.assertEqual(offload.parse_args().table, "ips_jira_bugs_v2")

    def test_linked_jira_summary_precedes_ips_title(self):
        self.assertEqual(
            offload._title_expr({"ips_title", "jira_summary"}),
            "COALESCE(NULLIF(NULLIF(TRIM(jira_summary), ''), 'NA'), "
            "NULLIF(NULLIF(TRIM(ips_title), ''), 'NA'))",
        )

    def test_linked_jira_and_hsd_titles_precede_ips_title(self):
        self.assertEqual(
            offload._title_expr({"ips_title", "jira_summary", "hsd_title"}),
            "COALESCE(NULLIF(NULLIF(TRIM(jira_summary), ''), 'NA'), "
            "NULLIF(NULLIF(TRIM(hsd_title), ''), 'NA'), "
            "NULLIF(NULLIF(TRIM(ips_title), ''), 'NA'))",
        )

    def test_linked_hsd_title_precedes_ips_title(self):
        self.assertEqual(
            offload._title_expr({"ips_title", "hsd_title"}),
            "COALESCE(NULLIF(NULLIF(TRIM(hsd_title), ''), 'NA'), "
            "NULLIF(NULLIF(TRIM(ips_title), ''), 'NA'))",
        )

    def test_title_expression_supports_optional_columns(self):
        for column in ("ips_title", "jira_summary", "hsd_title", "jira_title"):
            with self.subTest(column=column):
                self.assertEqual(
                    offload._title_expr({column}),
                    f"NULLIF(NULLIF(TRIM({column}), ''), 'NA')",
                )
        self.assertEqual(offload._title_expr(set()), "NULL")

    def test_low_jira_exposure_is_excluded_when_column_exists(self):
        self.assertEqual(
            offload._jira_exposure_allowed_expr({"jira_exposure"}),
            "LOWER(TRIM(COALESCE(jira_exposure::text, ''))) <> '4-low'",
        )
        self.assertEqual(offload._jira_exposure_allowed_expr(set()), "TRUE")


class LoadingSummaryChartTests(unittest.TestCase):
    def test_sam_hsu_is_in_software_loading_group(self):
        self.assertIn("sam hsu", offload._allowed_reporters())
        self.assertEqual(offload._groups_for_reporter("Sam Hsu"), {"software"})

        _, rows = offload._build_combined_trial_table_data(
            [], {}, [], required_reporters=["Sam Hsu"]
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Sam Hsu")
        self.assertEqual(rows[0]["total"], 0)
        self.assertEqual(rows[0]["weighted_loading_value"], 0.0)

    def test_group_charts_highlight_wifi_and_bt_leaders(self):
        html = offload._loading_group_charts_html([
            {"name": "Frank Lee", "weighted_loading_value": 8.25},
            {"name": "KJ Fang", "weighted_loading_value": 14.50},
            {"name": "Brenton Wu", "weighted_loading_value": 10.0},
            {"name": "Matt Chen", "weighted_loading_value": 18.75},
            {"name": "Juan Zou", "weighted_loading_value": 6.0},
        ])
        self.assertIn("Wi-Fi Loading", html)
        self.assertIn("BT Loading", html)
        self.assertIn("KJ Fang</b> at <b>14.50", html)
        self.assertIn("Matt Chen</b> at <b>18.75", html)
        self.assertEqual(html.count("Brenton Wu"), 2)
        self.assertEqual(html.count("MOST LOADED"), 2)


@unittest.skipUnless(
    os.environ.get("RUN_LOADING_DB_TESTS") == "1",
    "Set RUN_LOADING_DB_TESTS=1 to run read-only PostgreSQL fixture queries.",
)
class LoadingEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.connection = psycopg2.connect(
            host=config.host, port=config.port, dbname=config.database,
            user=config.user, password=config.password, connect_timeout=10,
        )
        self.addCleanup(self.connection.close)
        self.connection.set_session(readonly=True, autocommit=True)
        with self.connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = '15000'")
        self.columns = {
            "engineer": "text", "ips_case_number": "integer",
            "ips_jira_id": "text", "ips_jira_promo_status": "text",
            "ips_status": "text", "ips_sub_status": "text",
            "ips_created_date": "timestamp", "jira_id": "text",
            "jira_status": "text", "jira_created_date": "timestamp",
            "ips_title": "text", "jira_summary": "text", "bug_project": "text",
        }
        today = date.today()
        self.current = today.isoformat()
        self.previous = date(today.year - 1, 12, 1).isoformat()
        self.rows = []
        offload._TABLE_COLUMNS_CACHE.clear()

    def add_row(self, **values):
        row = {
            "engineer": "KJ Fang", "ips_case_number": 0,
            "ips_jira_id": "NA", "ips_jira_promo_status": "NA",
            "ips_status": "NA", "ips_sub_status": "NA",
            "jira_id": "NA", "jira_status": "NA", "ips_title": "NA",
            "bug_project": "WIFI",
        }
        row.update(values)
        self.rows.append(row)

    def query_rows(self, query, params=None):
        if "information_schema.columns" in query:
            return [{"column_name": column} for column in self.columns]
        fields = ", ".join(f"{name} {kind}" for name, kind in self.columns.items())
        fixture = (
            "WITH fixture AS (SELECT * FROM jsonb_to_recordset(%s::jsonb) "
            f"AS source({fields})), "
        )
        self.assertFalse(params)
        query = fixture + query.lstrip()[len("WITH "):].replace("%", "%%")
        with self.connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(query, [json.dumps(self.rows), *(params or [])])
            return [dict(row) for row in cursor.fetchall()]

    def test_counts_and_details_use_identical_current_year_membership(self):
        self.add_row(jira_id="WOT-73665", jira_status="Open",
                     jira_created_date=self.current, bug_project="WOT")
        self.add_row(jira_id="WIFI-OLD", jira_status="Open",
                     jira_created_date=self.previous)
        self.add_row(ips_case_number=123, ips_status="New",
                     ips_jira_id="WIFI-578697", ips_jira_promo_status="Done",
                     ips_created_date=self.current)
        self.add_row(jira_id="WIFI-578697", jira_status="Closed",
                     jira_created_date=self.previous)
        for status in ("Verify", "Implemented"):
            self.add_row(jira_id=f"WIFI-{status}", jira_status=status,
                         jira_created_date=self.current)
        self.add_row(ips_case_number=456, ips_status="New",
                     ips_jira_promo_status="Not Yet Promoted",
                     ips_created_date=self.current, ips_title="Active IPS")

        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True, include_hsd=True,
        )
        jira = [row for row in details if row["source_type"] == "jira"]
        ips = [row for row in details if row["source_type"] == "valid_ips"]
        self.assertEqual([row["jira_id"] for row in jira], ["WOT-73665"])
        self.assertEqual([row["ips_case_number"] for row in ips], ["456"])
        self.assertEqual(breakdown[0]["num_jira"], len(jira))
        self.assertEqual(breakdown[0]["num_unpromoted_ips"], len(ips))
        counts = offload._get_reporter_current_counts(self, "fixture", 21)
        self.assertEqual(len(counts), 1)
        self.assertEqual(counts[0]["total_current_issue_count"], 2)

    def test_ips_link_without_terminal_jira_record_remains_eligible(self):
        self.add_row(ips_case_number=789, ips_status="New",
                     ips_jira_id="WOT-LINKED", ips_jira_promo_status="Done",
                     ips_created_date=self.current)
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True,
        )
        self.assertEqual([row["jira_id"] for row in details], ["WOT-LINKED"])

    def test_open_ips_with_unknown_promo_status_and_no_jira_link_is_eligible(self):
        self.add_row(
            engineer="Brenton Wu",
            ips_case_number=1035129,
            ips_status="New",
            ips_jira_promo_status="NA",
            ips_jira_id="NA",
            ips_created_date=self.current,
            ips_title="Open IPS with missing promotion status",
        )
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True,
        )
        issue = next(row for row in details if row["ips_case_number"] == "1035129")
        self.assertEqual(issue["source_type"], "valid_ips")
        self.assertEqual(issue["title"], "Open IPS with missing promotion status")

    def test_close_pending_ips_excluded_from_counts_and_details_for_all_promo_statuses(self):
        for index, promo_status in enumerate(("NA", "", None, "Failed", "Not Yet Promoted")):
            self.add_row(
                ips_case_number=1035741 + index,
                ips_status="Open",
                ips_sub_status="Close-Pending",
                ips_jira_promo_status=promo_status,
                ips_created_date=self.current,
            )
        self.add_row(
            ips_case_number=1039804,
            ips_status="New",
            ips_jira_promo_status="NA",
            ips_created_date=self.current,
        )

        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True, include_hsd=True,
        )
        counts = offload._get_reporter_current_counts(self, "fixture", 21)

        self.assertEqual(breakdown[0]["num_unpromoted_ips"], 1)
        self.assertEqual(breakdown[0]["total_current_issue_count"], 1)
        self.assertEqual(counts[0]["total_current_issue_count"], 1)
        self.assertEqual([row["ips_case_number"] for row in details], ["1039804"])

    def test_jira_summary_used_when_ips_title_is_missing(self):
        for index, title in enumerate((None, "", "  ", "NA", "IPS title")):
            self.add_row(
                jira_id=f"WIFI-{968321 + index}", jira_status="Open",
                jira_created_date=self.current, ips_title=title,
                jira_summary=" Jira summary ",
            )
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True,
        )
        titles = {row["jira_id"]: row["title"] for row in details}
        self.assertEqual(titles, {
            f"WIFI-{968321 + index}": "Jira summary"
            for index, _title in enumerate((None, "", "  ", "NA", "IPS title"))
        })

    def test_ips_with_jira_id_counts_only_as_jira_when_promotion_failed(self):
        self.add_row(
            ips_case_number=123,
            ips_jira_id="WIFI-123",
            ips_jira_promo_status="Failed",
            ips_status="New",
            ips_created_date=self.current,
            jira_id="WIFI-123",
            jira_status="Open",
            jira_created_date=self.current,
        )

        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True,
        )
        counts = offload._get_reporter_current_counts(self, "fixture", 21)

        self.assertEqual(breakdown[0]["num_unpromoted_ips"], 0)
        self.assertEqual(breakdown[0]["num_jira"], 1)
        self.assertEqual(
            [(row["source_type"], row["jira_id"]) for row in details],
            [("jira", "WIFI-123")],
        )
        self.assertEqual(counts[0]["total_current_issue_count"], 1)

    def test_hsd_linked_to_ips_or_jira_is_not_double_counted(self):
        self.columns.update({
            "hsd_id": "text",
            "hsd_promoted_id": "text",
            "hsd_owner": "text",
            "hsd_status_reason": "text",
            "hsd_submitted_date": "timestamp",
        })
        # Same-row IPS + HSD (like Steven Chen 1036399 / 14029015089)
        self.add_row(
            engineer="Steven1 Chen",
            ips_case_number=1036399,
            ips_status="Open",
            ips_sub_status="Investigating",
            ips_created_date=self.current,
            ips_title="BIOS hang up",
            hsd_id="14029015089",
            hsd_promoted_id="NA",
            hsd_owner="Steven1 Chen",
            hsd_status_reason="open",
            hsd_submitted_date=self.current,
        )
        # Cross-row duplicate of the same hsd_id without ips_case_number
        self.add_row(
            engineer="Steven1 Chen",
            ips_case_number=0,
            ips_status="NA",
            ips_sub_status="NA",
            hsd_id="14029015089",
            hsd_promoted_id="NA",
            hsd_owner="Steven1 Chen",
            hsd_status_reason="open",
            hsd_submitted_date=self.current,
        )
        # Same-row Jira + HSD
        self.add_row(
            engineer="Steven1 Chen",
            jira_id="WIFI-999001",
            jira_status="Open",
            jira_created_date=self.current,
            hsd_id="14029019999",
            hsd_promoted_id="NA",
            hsd_owner="Steven1 Chen",
            hsd_status_reason="open",
            hsd_submitted_date=self.current,
        )
        # Standalone unpromoted HSD (should still count as HSD)
        self.add_row(
            engineer="Steven1 Chen",
            ips_case_number=0,
            ips_status="NA",
            ips_sub_status="NA",
            hsd_id="14029080827",
            hsd_promoted_id="NA",
            hsd_owner="Steven1 Chen",
            hsd_status_reason="open",
            hsd_submitted_date=self.current,
        )

        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        counts = offload._get_reporter_current_counts(self, "fixture", 21)
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True, include_hsd=True,
        )

        self.assertEqual(len(breakdown), 1)
        self.assertEqual(breakdown[0]["num_unpromoted_ips"], 1)
        self.assertEqual(breakdown[0]["num_jira"], 1)
        self.assertEqual(breakdown[0]["num_unpromoted_hsd"], 1)
        self.assertEqual(breakdown[0]["total_current_issue_count"], 3)

        self.assertEqual(counts[0]["num_unpromoted_ips"], 1)
        self.assertEqual(counts[0]["num_jira"], 1)
        self.assertEqual(counts[0]["num_unpromoted_hsd"], 1)
        self.assertEqual(counts[0]["total_current_issue_count"], 3)

        self.assertEqual(
            {(row["source_type"], row["ips_case_number"], row["jira_id"], row["hsd_id"]) for row in details},
            {
                ("valid_ips", "1036399", None, "14029015089"),
                ("jira", None, "WIFI-999001", "14029019999"),
                ("hsd", None, None, "14029080827"),
            },
        )

    def test_related_hsds_survive_deduplication_for_active_and_stale_ips(self):
        self.columns.update({"hsd_id": "text", "ips_last_modified_date": "timestamp"})
        for case_number, age in ((1036399, 40), (1036400, 1)):
            created = (date.today() - timedelta(days=age)).isoformat()
            earlier = (date.today() - timedelta(days=2)).isoformat()
            for hsd_id, modified in ((None, self.current), ("14029015089", earlier), ("14029015090", earlier)):
                self.add_row(
                    engineer="Steven1 Chen", ips_case_number=case_number, ips_status="Open",
                    ips_sub_status="Investigating", ips_created_date=created,
                    ips_last_modified_date=modified, hsd_id=hsd_id,
                )
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_hsd=True, include_stale_linked=True,
        )
        linked = {row["ips_case_number"]: row for row in details if row["source_type"] == "valid_ips"}
        self.assertEqual(set(linked), {"1036399", "1036400"})
        for row in linked.values():
            self.assertEqual(row["hsd_ids"], ["14029015089", "14029015090"])
        self.assertTrue(linked["1036399"]["is_stale"])
        self.assertFalse(linked["1036400"]["is_stale"])
        self.assertEqual(offload._get_reporter_current_breakdown(self, "fixture", 21)[0]["total_current_issue_count"], 1)
        with patch.object(offload, "USE_DEDUP", True):
            deduplicated = offload._get_unpromoted_ips_rows_for_weighting(
                self, "fixture", include_hsd=True, include_stale_linked=True,
            )
        self.assertEqual(
            {row["ips_case_number"]: row["hsd_ids"] for row in deduplicated},
            {"1036399": ["14029015089", "14029015090"], "1036400": ["14029015089", "14029015090"]},
        )
        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        with patch("issue_category_model.classify_and_weight_rows", side_effect=lambda rows, **kwargs: [dict(row, issue_weight=2) for row in rows]):
            summary, _, issue_details = offload._build_weighted_summary(
                self, "fixture", breakdown, model_path="unused", weight_map_path="unused",
                model_config=({}, ({}, {}, 1.0)), case_reader_predictions={}, include_stale_linked=True,
            )
        self.assertEqual(summary["steven1 chen"]["weighted_current_issue_count"], 2)
        self.assertEqual(
            {row["ips_case_number"]: row["hsd_ids"] for row in issue_details["steven1 chen"]},
            {"1036399": ["14029015089", "14029015090"], "1036400": ["14029015089", "14029015090"]},
        )

    def test_jira_inherits_all_related_hsds_from_linked_ips_rows(self):
        self.columns.update({"hsd_id": "text", "ips_last_modified_date": "timestamp"})
        self.add_row(engineer="Steven1 Chen", ips_case_number=1036399, ips_status="Open",
                     ips_created_date=self.current, ips_last_modified_date=self.current,
                     jira_id="WIFI-999001", jira_status="Open", jira_created_date=self.current)
        self.add_row(engineer="Steven1 Chen", ips_case_number=1036399, ips_status="Open",
                     ips_created_date=self.current, ips_last_modified_date=self.previous, hsd_id="14029015089")
        self.add_row(engineer="Steven1 Chen", ips_case_number=1036399, ips_status="Open",
                     ips_created_date=self.current, ips_last_modified_date=self.previous, hsd_id="14029015090")
        with patch.object(offload, "USE_DEDUP", True):
            details = offload._get_unpromoted_ips_rows_for_weighting(
                self, "fixture", include_jira=True, include_hsd=True, include_stale_linked=True,
            )
        jira = next(row for row in details if row["source_type"] == "jira")
        self.assertEqual(jira["hsd_ids"], ["14029015089", "14029015090"])

    def test_stale_linked_ips_and_hsd_are_visible_without_changing_loading(self):
        self.columns.update({"hsd_id": "text", "hsd_owner": "text", "hsd_status_reason": "text"})
        self.add_row(
            engineer="Steven1 Chen", ips_case_number=1036399, ips_status="Open",
            ips_sub_status="Investigating", ips_created_date=(date.today() - timedelta(days=40)).isoformat(),
            ips_title="BIOS hang up", hsd_id="14029015089", hsd_owner="Steven1 Chen", hsd_status_reason="open",
        )
        self.add_row(
            engineer="Steven1 Chen", ips_case_number=1036400, ips_status="Open",
            ips_created_date=(date.today() - timedelta(days=40)).isoformat(), ips_title="Unlinked stale IPS",
        )
        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        default = offload._get_unpromoted_ips_rows_for_weighting(self, "fixture", include_hsd=True)
        visible = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_hsd=True, include_stale_linked=True,
        )
        self.assertEqual(default, [])
        self.assertEqual([(row["ips_case_number"], row["hsd_id"], row["is_stale"]) for row in visible],
                         [("1036399", "14029015089", True)])
        self.assertEqual(breakdown[0]["total_current_issue_count"], 0)
        with patch("issue_category_model.classify_and_weight_rows", return_value=[]):
            summary, categories, details = offload._build_weighted_summary(
                self, "fixture", breakdown, model_path="unused", weight_map_path="unused",
                model_config=({}, ({}, {}, 1.0)), case_reader_predictions={}, include_stale_linked=True,
            )
        self.assertEqual(summary["steven1 chen"]["weighted_current_issue_count"], 0)
        self.assertEqual(categories, [])
        self.assertTrue(details["steven1 chen"][0]["is_stale"])
        self.assertIsNone(details["steven1 chen"][0]["issue_weight"])

    def test_closed_ips_is_not_reopened_by_linked_open_hsd(self):
        self.columns.update({
            "hsd_id": "text",
            "hsd_promoted_id": "text",
            "hsd_owner": "text",
            "hsd_status_reason": "text",
            "hsd_submitted_date": "timestamp",
        })
        self.add_row(
            ips_case_number=1039550,
            ips_status="Closed",
            ips_sub_status="Invalid",
            ips_created_date=self.current,
            ips_title="Duplicate title",
            hsd_id="14029183348",
            hsd_promoted_id="NA",
            hsd_owner="NA",
            hsd_status_reason="open",
            hsd_submitted_date=self.current,
        )
        self.add_row(
            ips_case_number=1039614,
            ips_status="New",
            ips_jira_promo_status="Not Yet Promoted",
            ips_created_date=self.current,
            ips_title="Duplicate title",
        )

        breakdown = offload._get_reporter_current_breakdown(self, "fixture", 21)
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True, include_hsd=True,
        )

        self.assertEqual(breakdown[0]["num_unpromoted_ips"], 1)
        self.assertEqual(
            [row["ips_case_number"] for row in details if row["source_type"] == "valid_ips"],
            ["1039614"],
        )

    def test_unlinked_jira_with_embedded_ips_or_same_title_deduplicates_unpromoted_ips(self):
        # Case 1: Jira summary carries leading IPS case number (e.g. 01039614 - ...)
        self.add_row(
            engineer="KJ Fang",
            ips_case_number=1039614,
            ips_status="New",
            ips_jira_promo_status="Failed",
            ips_created_date=self.current,
            ips_title="[NVL][Samsung] Data TPUT decreases",
        )
        self.add_row(
            engineer="KJ Fang",
            ips_case_number=0,
            ips_status="NA",
            jira_id="WIFI-991587",
            jira_status="Open",
            jira_created_date=self.current,
            jira_summary="01039614 - [NVL][Samsung] Data TPUT decreases",
        )
        # Case 2: Jira summary has exact same title for same reporter without IPS prefix
        self.add_row(
            engineer="Yu-Wei Chen",
            ips_case_number=1040443,
            ips_status="New",
            ips_jira_promo_status="Failed",
            ips_created_date=self.current,
            ips_title="[ASUS][HQ] BT Driver YB During Reboot",
        )
        self.add_row(
            engineer="Yu-Wei Chen",
            ips_case_number=0,
            ips_status="NA",
            jira_id="BT-552689",
            jira_status="Pending",
            jira_created_date=self.current,
            jira_summary="[ASUS][HQ] BT Driver YB During Reboot",
        )
        # Case 3: Unrelated reporter with same title should NOT suppress another reporter's IPS
        self.add_row(
            engineer="Frank Lee",
            ips_case_number=1040999,
            ips_status="New",
            ips_jira_promo_status="Not Yet Promoted",
            ips_created_date=self.current,
            ips_title="[ASUS][HQ] BT Driver YB During Reboot",
        )

        breakdown = {row["reporter"]: row for row in offload._get_reporter_current_breakdown(self, "fixture", 21)}
        counts = {row["reporter"]: row for row in offload._get_reporter_current_counts(self, "fixture", 21)}
        details = offload._get_unpromoted_ips_rows_for_weighting(
            self, "fixture", include_jira=True, include_hsd=True,
        )

        for reporter in ("KJ Fang", "Yu-Wei Chen"):
            self.assertEqual(breakdown[reporter]["num_unpromoted_ips"], 0)
            self.assertEqual(breakdown[reporter]["num_jira"], 1)
            self.assertEqual(breakdown[reporter]["total_current_issue_count"], 1)
            self.assertEqual(counts[reporter]["total_current_issue_count"], 1)

        self.assertEqual(breakdown["Frank Lee"]["num_unpromoted_ips"], 1)
        self.assertEqual(counts["Frank Lee"]["total_current_issue_count"], 1)

        self.assertEqual(
            {(row["reporter"], row["source_type"], row["ips_case_number"], row["jira_id"]) for row in details},
            {
                ("KJ Fang", "jira", None, "WIFI-991587"),
                ("Yu-Wei Chen", "jira", None, "BT-552689"),
                ("Frank Lee", "valid_ips", "1040999", None),
            },
        )


if __name__ == "__main__":
    unittest.main()
