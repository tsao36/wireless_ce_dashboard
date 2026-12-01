import json
import os
import unittest
from datetime import date

import psycopg2
from psycopg2.extras import RealDictCursor

from APIs.Sherlock import PostgresCustomerEngineeringDb as config
import offload_reporter_issues as offload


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


if __name__ == "__main__":
    unittest.main()
