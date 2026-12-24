import json
import os
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import loading_dashboard
import issue_category_model
from handsfree_case_reader_handoff.case_domain_reader import CaseDomainReader


class CaseReaderShadowAdapterTests(unittest.TestCase):
    def test_running_backfill_queues_other_views(self):
        state = {"running": True, "queue_signature": "active", "failed_at": None}
        queue = {"123": {"ips_title": "Issue"}}
        with (patch.dict(loading_dashboard.CASE_READER_STATE, state, clear=True),
              patch.object(loading_dashboard, "_case_reader_enabled", return_value=True),
              patch.object(loading_dashboard, "_hydrate_case_reader_cache", return_value=False)):
            loading_dashboard._start_case_reader_backfill(queue)
            self.assertEqual(loading_dashboard.CASE_READER_STATE["pending_queue"], queue)

    def test_only_unrefined_microsoft_decisions_are_used_for_loading(self):
        valid = {"model": "microsoft-decision-1.1", "prompt_version": loading_dashboard.CASE_READER_PROMPT_VERSION,
                 "extraction_model": "gpt-5.4-mini", "refined": False, "category": "Audio"}
        cache = {"00123": valid, "2": {**valid, "refined": True},
                 "3": {**valid, "model": "gpt-5.4-mini"}, "4": {**valid, "prompt_version": "old"},
                 "5": {key: value for key, value in valid.items() if key != "refined"}}
        with patch.object(loading_dashboard, "_read_json", return_value=cache):
            self.assertEqual(loading_dashboard._case_reader_only_predictions(), {"123": valid})

    def test_yearly_weighting_uses_model_and_human_review_not_reader(self):
        rows = [
            {"group_name": "Engineer A", "source_type": "jira", "jira_id": "WIFI-1", "title": "mute", "technology": "BT"},
            {"group_name": "Engineer A", "source_type": "ips", "ips_case_number": "2", "title": "other", "technology": "WiFi"},
            {"group_name": "Engineer A", "source_type": "hsd", "hsd_id": "14029348835", "title": "HSD"},
        ]
        with (patch.object(loading_dashboard, "yearly_weight_rows", return_value=rows),
              patch.object(loading_dashboard, "_case_reader_only_predictions", side_effect=AssertionError("unexpected reader")),
              patch.object(loading_dashboard, "_reviewed_category_overrides", return_value={"WIFI-1": "Audio"}),
              patch.object(issue_category_model, "load_category_model", return_value={}),
              patch.object(issue_category_model, "load_weight_map", return_value=({"audio": 2.0, "connectivity": 1.5}, {}, 1.0)),
              patch.object(issue_category_model, "classify_issue_title", return_value=("Connectivity", 0.8))):
            totals, note = loading_dashboard._yearly_weighted_loading([], "engineer"); self.assertEqual(totals, {"engineer a": 5.0}); self.assertEqual(note, "")

    def test_checklist_outputs_map_only_to_supported_dashboard_categories(self):
        expected = {
            ("Connectivity", "Connectivity"): "Connectivity",
            ("Connectivity", "Roaming"): "Roaming",
            ("WowLAN", ""): "WowLAN",
            ("BSOD", ""): "BSOD",
            ("System Hang", ""): "System Hang",
            ("UEFI", ""): "UEFI",
            ("P2P (Miracast)", ""): "P2P",
            ("Yellow Bang", ""): "YB/Lost",
            ("Performance", ""): "Performance",
            ("HLK", ""): "HLK",
            ("Power Consumption (MS)", ""): "Power Consumption",
            ("ICPS", ""): "ICPS/Killer",
            ("OEM Tools", ""): "OEM Tools",
            ("Audio", ""): "Audio",
            ("BIOS", ""): "BIOS",
            ("MSFT", ""): "MSFT",
            ("Need-Triage", ""): "Need-Triage",
            ("RF", ""): "RF",
            ("Sensing", ""): "Sensing",
        }
        for checklist_result, category in expected.items():
            with self.subTest(checklist_result=checklist_result):
                self.assertEqual(loading_dashboard._case_reader_category(*checklist_result), category)
        self.assertIsNone(loading_dashboard._case_reader_category("WAPI", ""))
        self.assertIsNone(loading_dashboard._case_reader_category("Others", ""))

    def test_requested_categories_are_in_checklist_without_unapproved_weights(self):
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        domains = json.loads(checklist.read_text(encoding="utf-8"))["domains"]
        requested = {"Audio", "BIOS", "Sensing", "Need-Triage", "MSFT", "RF"}
        self.assertTrue(requested.issubset(domains))
        for name in requested:
            with self.subTest(domain=name):
                self.assertEqual(domains[name]["required_log"], [])
                self.assertEqual(domains[name]["required_info"], [])
                self.assertEqual(domains[name]["initial_triage"], [])

    def test_environment_table_is_converted_to_question_answer_mapping(self):
        raw = (
            "<table><tr><td>Question</td><td>Answer</td></tr>"
            "<tr><td>OS Build</td><td>Windows 11</td></tr>"
            "<tr><td>Driver</td><td>24.1.2</td></tr></table>"
        )
        self.assertEqual(
            loading_dashboard._env_details_dict(raw),
            {"OS Build": "Windows 11", "Driver": "24.1.2"},
        )

    def test_reader_prompt_identifies_system_authors_as_non_customer(self):
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: "{}")
        prompt = reader.build_prompt(comments=[("2026-10-01T10:00:00", "System", "Internal status update")])
        self.assertIn("[System] comments are system-generated/internal, not", prompt)
        self.assertIn("[System]: Internal status update", prompt)

    def test_customer_is_pending_only_after_latest_intel_request(self):
        reply = json.dumps({
            "issue_domain": "Connectivity",
            "action_owner": "customer",
            "next_action": "Customer to provide WRT logs",
        })
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: reply)

        result = reader.classify(comments=[
            ("2026-10-01T09:00:00", "Agent", "Please upload the WRT logs."),
        ])
        self.assertEqual(result["action_owner"], "customer")

        result = reader.classify(comments=[
            ("2026-10-01T09:00:00", "Agent", "Please upload the WRT logs."),
            ("2026-10-01T10:00:00", "Partner", "Logs are attached for the failure."),
        ])
        self.assertEqual(result["action_owner"], "intel")

    def test_customer_owner_requires_an_actual_intel_request(self):
        reply = json.dumps({"issue_domain": "Connectivity", "action_owner": "customer"})
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: reply)
        result = reader.classify(comments=[
            ("2026-10-01T09:00:00", "Agent", "Investigating with the driver team."),
        ])
        self.assertEqual(result["action_owner"], "intel")

    def test_customer_commitment_to_retest_makes_customer_pending(self):
        reply = json.dumps({
            "issue_domain": "Yellow Bang",
            "action_owner": "unknown",
            "next_action": "Review the latest thread state.",
        })
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: reply)
        comments = [
            ("2026-11-17T08:31:55", "Partner", "We are continuing to track this issue and awaiting for retest result from QA."),
            ("2026-11-30T09:09:15", "Partner", "Continue tracking this issue in the 3rd run. Will keep you posted if there are test updates."),
        ]

        result = reader.classify(comments=comments)

        self.assertTrue(loading_dashboard.customer_is_pending(comments))
        self.assertEqual(result["action_owner"], "customer")

    def test_jira_comments_are_authoritative_for_ownership(self):
        reply = json.dumps({
            "issue_domain": "Connectivity",
            "action_owner": "customer",
            "next_action": "Intel to continue Jira investigation.",
        })
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: reply)
        result = reader.classify(comments=[
            ("2026-12-02T09:00:00", "Jira Agent", "We are investigating this with the driver team."),
            ("2026-10-01T10:00:00", "Agent", "Please upload the requested logs."),
        ])
        self.assertEqual(result["action_owner"], "intel")

    def test_jira_comment_fetch_maps_reporter_and_adf_body(self):
        issue = {"fields": {"reporter": {"accountId": "customer-1"}}}
        comments = {"comments": [
            {
                "created": "2026-12-02T10:00:00.000+0000",
                "author": {"accountId": "engineer-1"},
                "body": {"type": "doc", "content": [{"type": "paragraph", "text": "Driver fix is ready."}]},
            },
            {
                "created": "2026-12-02T09:00:00.000+0000",
                "author": {"accountId": "customer-1"},
                "body": {"type": "doc", "content": [{"type": "paragraph", "text": "Please continue."}]},
            },
        ]}
        with patch.object(loading_dashboard, "_jira_api_json", side_effect=[issue, comments]):
            result = loading_dashboard._fetch_case_reader_jira_comments({"123": "CIE-1"})
        self.assertEqual(result["123"], [
            ("2026-12-02T10:00:00.000+0000", "Jira Agent", "Driver fix is ready."),
            ("2026-12-02T09:00:00.000+0000", "Jira Customer", "Please continue."),
        ])

    def test_oem_tool_subcategory_must_be_explicit_in_case_text(self):
        reply = json.dumps({
            "issue_domain": "OEM Tools",
            "issue_subcategory": "GNNR",
            "clean_description": "The puncturing function is missing from the WRT BIOS tool.",
        })
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: reply)
        result = reader.classify(subject="WRT puncturing issue", description="WRT tool cannot show puncturing.")
        self.assertEqual(result["issue_domain"], "OEM Tools")
        self.assertEqual(result["issue_subcategory"], "")

    def test_wrt_bios_tool_function_gap_routes_to_oem_tools(self):
        reply = json.dumps({
            "issue_domain": "BIOS",
            "issue_subcategory": "",
            "clean_description": "The puncturing item is missing from the WRT BIOS tool.",
        })
        checklist = Path(loading_dashboard.ROOT) / "handsfree_case_reader_handoff" / "debug_checklist.json"
        reader = CaseDomainReader(checklist, lambda _prompt, _system: reply)
        result = reader.classify(
            subject="[MSI][WRT][BIOS tool]WRT Puncturing check issue",
            description="MSI cannot find the puncturing item in the WCPE view of the WRT BIOS tool.",
            comments=[("2026-09-12 09:00", "Agent", "The function has not been added to the tool yet.")],
        )
        self.assertEqual(result["issue_domain"], "OEM Tools")

    def test_category_queue_includes_software_cases_for_case_reader(self):
        rows = [(
            "1039136",
            "Software issue summary",
            "https://example.test/case/1039136",
            "New",
            "Frank Lee",
            datetime(2026, 11, 26),
            "Software",
            "CIE-15847",
        )]
        cache = {
            "model_mtime": loading_dashboard.CATEGORY_MODEL_PATH.stat().st_mtime,
            "bundle": {},
            "predictions": {},
            "details": {},
            "queue": {},
            "reviewers": set(),
        }
        with (
            patch.dict(loading_dashboard.CATEGORY_CACHE, cache, clear=True),
            patch.object(loading_dashboard, "_fetch_category_issue_rows", return_value=(rows, {"Frank Lee"})),
            patch.object(
                loading_dashboard,
                "_fetch_ips_details",
                return_value={"1039136": {"reader_description": "Software case details"}},
            ) as fetch_details,
        ):
            queue = loading_dashboard._load_category_queue()

        self.assertIn("1039136", queue)
        self.assertEqual(queue["1039136"]["technology"], "Software")
        self.assertEqual(queue["1039136"]["jira_id"], "CIE-15847")
        self.assertEqual(queue["1039136"]["predicted_category"], "ICPS/Killer")
        self.assertEqual(queue["1039136"]["confidence"], 1.0)
        fetch_details.assert_called_once_with(["1039136"])

    def test_case_reader_backfill_does_not_restart_for_unchanged_page_refresh(self):
        queue = {"123": {"ips_title": "Wi-Fi disconnect", "technology": "WiFi", "ips_status": "Open"}}
        state = {
            "running": False,
            "done": 1,
            "total": 1,
            "failed": 0,
            "error": "",
            "failed_at": None,
            "predictions": {"123": {"category": "Connectivity"}},
            "queue_signature": "",
        }
        with (
            patch.dict(loading_dashboard.CASE_READER_STATE, state, clear=True),
            patch.object(loading_dashboard, "_case_reader_enabled", return_value=True),
            patch.object(loading_dashboard, "_case_reader_model_name", return_value="microsoft-decision-1.1"),
            patch.object(loading_dashboard, "_case_reader_extraction_model_name", return_value="gpt-5.4-mini"),
            patch.object(loading_dashboard, "_case_reader_refinement_threshold", return_value=0.8),
            patch.object(loading_dashboard.threading, "Thread") as thread,
        ):
            loading_dashboard._start_case_reader_backfill(queue)
            self.assertTrue(loading_dashboard.CASE_READER_STATE["queue_signature"])
            thread.reset_mock()
            loading_dashboard.CASE_READER_STATE["running"] = False
            loading_dashboard._start_case_reader_backfill(queue)
            thread.assert_not_called()
            self.assertEqual(
                loading_dashboard.CASE_READER_STATE["predictions"],
                {"123": {"category": "Connectivity"}},
            )

    def test_case_reader_backfill_hydrates_valid_run_state_after_restart(self):
        queue = {"123": {"ips_title": "Wi-Fi disconnect", "technology": "WiFi", "ips_status": "Open"}}
        state = {
            "running": False,
            "done": 0,
            "total": 0,
            "failed": 0,
            "error": "",
            "failed_at": None,
            "predictions": {},
            "queue_signature": "",
        }
        with (
            patch.dict(loading_dashboard.CASE_READER_STATE, state, clear=True),
            patch.object(loading_dashboard, "_case_reader_enabled", return_value=True),
            patch.object(loading_dashboard, "_case_reader_model_name", return_value="microsoft-decision-1.1"),
            patch.object(loading_dashboard, "_hydrate_case_reader_cache", return_value=True) as hydrate,
            patch.object(loading_dashboard.threading, "Thread") as thread,
        ):
            loading_dashboard._start_case_reader_backfill(queue)
            hydrate.assert_called_once()
            thread.assert_not_called()
            self.assertFalse(loading_dashboard.CASE_READER_STATE["running"])

    def test_reader_defaults_to_decision_model(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CASE_READER_MODEL", None)
            self.assertEqual(loading_dashboard._case_reader_model_name(), "microsoft-decision-1.1")

    def test_loading_keeps_reader_comparison_separate_from_category_and_ownership(self):
        rows = [{"issue_details": [
            {"source_type": "valid_ips", "ips_case_number": "00123", "category": "Audio"},
            {"source_type": "jira", "jira_id": "WIFI-9", "category": "BIOS", "jira_assignee": "Engineer"},
            {"source_type": "hsd", "hsd_id": "14029348835", "category": "ICPS/Killer"},
        ]}]
        predictions = {
            "123": {"category": "Connectivity", "domain": "Connectivity", "reasoning": "Connection drops", "evidence": ["link down"], "confidence": 0.8},
            "WIFI-9": {"domain": "Others", "reasoning": "Unclear", "evidence": []},
            "14029348835": {"category": "Performance", "domain": "Performance", "reasoning": "High CPU usage", "evidence": ["792ms"], "confidence": 0.85},
        }
        with (patch.object(loading_dashboard, "_case_reader_payload", return_value={"predictions": {}}),
              patch.object(loading_dashboard, "_case_reader_only_predictions", return_value=predictions),
              patch.object(loading_dashboard, "_read_json", return_value={})):
            issues = loading_dashboard._attach_team_loading_ownership(rows)[0]["issue_details"]
        self.assertEqual(issues[0]["category"], "Audio")
        self.assertEqual(issues[0]["case_reader"]["category"], "Connectivity")
        self.assertEqual(issues[0]["case_reader"]["evidence"], ["link down"])
        self.assertEqual(issues[1]["case_reader"]["domain"], "Others")
        self.assertEqual(issues[1]["ownership_source"], "jira_assignment")
        self.assertEqual(issues[2]["category"], "ICPS/Killer")
        self.assertEqual(issues[2]["case_reader"]["category"], "Performance")

    def test_team_loading_attaches_current_reader_ownership(self):
        rows = [{"issue_details": [
            {"ips_case_number": "123", "next_action": "old"},
            {"jira_id": "WIFI-9", "ips_case_number": ""},
        ]}]
        with patch.object(loading_dashboard, "_case_reader_payload", return_value={
            "predictions": {
                "123": {
                    "action_owner": "customer",
                    "next_action": "Customer to upload WRT logs.",
                },
                "WIFI-9": {
                    "action_owner": "intel",
                    "next_action": "Intel to investigate the firmware error.",
                },
            }
        }):
            enriched = loading_dashboard._attach_team_loading_ownership(rows)
        self.assertEqual(enriched[0]["issue_details"][0]["action_owner"], "customer")
        self.assertEqual(enriched[0]["issue_details"][0]["next_action"], "Customer to upload WRT logs.")
        self.assertEqual(enriched[0]["issue_details"][0]["ownership_source"], "case_reader")
        self.assertEqual(enriched[0]["issue_details"][1]["action_owner"], "intel")
        self.assertEqual(enriched[0]["issue_details"][1]["next_action"], "Intel to investigate the firmware error.")
        self.assertEqual(enriched[0]["issue_details"][1]["ownership_source"], "case_reader")

    def test_jira_assignment_ownership_uses_external_then_internal_assignee(self):
        customer = loading_dashboard._jira_assignment_ownership({
            "jira_external_assignee": "Customer User",
            "jira_assignee": "Intel Engineer",
        })
        engineer = loading_dashboard._jira_assignment_ownership({
            "jira_external_assignee": "NA",
            "jira_assignee": "Intel Engineer",
        })

        self.assertEqual(customer["action_owner"], "customer")
        self.assertEqual(engineer["action_owner"], "intel")

    def test_jira_comment_ownership_tracks_latest_request_and_reply(self):
        pending_customer = loading_dashboard._jira_comment_ownership([
            ("2026-12-01T10:00:00Z", "Jira Agent", "Please provide the reproduction logs."),
        ])
        pending_engineer = loading_dashboard._jira_comment_ownership([
            ("2026-12-01T10:00:00Z", "Jira Agent", "Please provide the reproduction logs."),
            ("2026-12-02T10:00:00Z", "Jira Customer", "Logs are attached."),
        ])

        self.assertEqual(pending_customer["action_owner"], "customer")
        self.assertEqual(pending_engineer["action_owner"], "intel")

    def test_jira_comment_ownership_falls_back_when_reader_is_unknown(self):
        rows = [{"issue_details": [{"jira_id": "WIFI-9", "ips_case_number": ""}]}]
        with (
            patch.object(loading_dashboard, "_case_reader_payload", return_value={
                "predictions": {"WIFI-9": {"action_owner": "unknown"}}
            }),
            patch.object(loading_dashboard, "_read_json", side_effect=lambda path: (
                {"WIFI-9": {
                    "action_owner": "customer",
                    "next_action": "Customer to respond in Jira.",
                }} if path == loading_dashboard.JIRA_OWNERSHIP_CACHE_PATH else {}
            )),
        ):
            enriched = loading_dashboard._attach_team_loading_ownership(rows)

        issue = enriched[0]["issue_details"][0]
        self.assertEqual(issue["action_owner"], "customer")
        self.assertEqual(issue["next_action"], "Customer to respond in Jira.")
        self.assertEqual(issue["ownership_source"], "jira_comments")

    def test_team_loading_case_reader_queue_includes_jira_only_issues(self):
        rows = [{
            "name": "Frank Lee",
            "issue_details": [{
                "source_type": "jira",
                "ips_case_number": "",
                "jira_id": "WIFI-975208",
                "ips_title": "WiFi firmware error",
                "issue_status": "Open",
                "created": "2026-11-09",
                "technology": "WiFi",
                "category": "YB/Lost",
            }],
        }]

        queue = loading_dashboard._team_loading_case_reader_queue({}, rows)

        self.assertEqual(queue["WIFI-975208"]["engineer"], "Frank Lee")
        self.assertEqual(queue["WIFI-975208"]["jira_id"], "WIFI-975208")
        self.assertEqual(queue["WIFI-975208"]["ips_case_number"], "")
        self.assertEqual(queue["WIFI-975208"]["ips_title"], "WiFi firmware error")

    def test_team_loading_case_reader_queue_includes_hsd_issues(self):
        rows = [{
            "name": "Sam Hsu",
            "issue_details": [{
                "source_type": "hsd",
                "ips_case_number": "",
                "jira_id": "",
                "hsd_id": "14029348835",
                "ips_title": "[ICS 60.6.1005.0] ICS Fastartup test fail",
                "issue_status": "open",
                "created": "2026-12-21",
                "technology": "",
                "category": "ICPS/Killer",
            }],
        }]

        queue = loading_dashboard._team_loading_case_reader_queue({}, rows)

        self.assertEqual(queue["14029348835"]["engineer"], "Sam Hsu")
        self.assertEqual(queue["14029348835"]["hsd_id"], "14029348835")
        self.assertEqual(queue["14029348835"]["ips_case_number"], "")
        self.assertEqual(queue["14029348835"]["jira_id"], "")

    def test_hsd_issues_are_categorized_weighted_and_counted_in_category_counts(self):
        import offload_reporter_issues as offload

        breakdown = [{
            "reporter": "Timdaway Lai",
            "num_unpromoted_ips": 1,
            "num_stale": 0,
            "num_close_pending": 0,
            "num_jira": 0,
            "num_unpromoted_hsd": 1,
            "num_stale_hsd": 0,
            "total_current_issue_count": 2,
        }]
        weight_rows = [
            {
                "reporter": "Timdaway Lai",
                "source_type": "valid_ips",
                "ips_case_number": "1040001",
                "hsd_id": "",
                "jira_id": "",
                "title": "Wi-Fi disconnects",
                "technology": "WiFi",
                "is_stale": False,
                "is_close_pending": False,
                "created": "2026-12-20",
            },
            {
                "reporter": "Timdaway Lai",
                "source_type": "hsd",
                "ips_case_number": "",
                "hsd_id": "22023903464",
                "jira_id": "",
                "title": "[Wi-Fi 7 MLO] 5 GHz Link Failure Causes Connectivity Loss",
                "technology": "WiFi",
                "is_stale": False,
                "is_close_pending": False,
                "created": "2026-12-15",
            },
        ]
        model_config = ({}, ({"connectivity": 1.93, "roaming": 2.6}, {"connectivity|wifi": 1.93, "roaming|wifi": 2.6}, 1.0))
        with (
            patch.object(offload, "_get_unpromoted_ips_rows_for_weighting", return_value=weight_rows),
            patch.object(issue_category_model, "classify_issue_title", return_value=("Connectivity", 0.9)),
        ):
            summary, category_rows, issue_details = offload._build_weighted_summary(
                db=Mock(),
                table="ips_jira_bugs_v2",
                breakdown_rows=breakdown,
                model_path=str(loading_dashboard.CATEGORY_MODEL_PATH),
                weight_map_path=str(loading_dashboard.WEIGHT_MAP_PATH),
                model_config=model_config,
                category_overrides={"22023903464": "Roaming"},
                use_llm=False,
            )

        self.assertEqual(summary["timdaway lai"]["weighted_unpromoted_ips"], 1.93)
        self.assertEqual(summary["timdaway lai"]["weighted_hsd"], 2.6)
        self.assertEqual(summary["timdaway lai"]["weighted_current_issue_count"], 4.53)
        self.assertEqual(
            {(r["category"], r["technology"]): r["issue_count"] for r in category_rows},
            {("Connectivity", "WiFi"): 1, ("Roaming", "WiFi"): 1},
        )
        hsd_detail = next(item for item in issue_details["timdaway lai"] if item["source_type"] == "hsd")
        self.assertEqual(hsd_detail["category"], "Roaming")
        self.assertEqual(hsd_detail["category_method"], "Human review")
        self.assertEqual(hsd_detail["issue_weight"], 2.6)

    def test_case_reader_backfill_only_fetches_numeric_ips_comments(self):
        reader = Mock()
        reader.classify.return_value = {
            "issue_domain": "Yellow Bang",
            "action_owner": "intel",
            "confidence": 0.9,
        }
        queue = {
            "123": {"ips_case_number": "123", "ips_title": "IPS issue", "jira_id": ""},
            "WIFI-9": {"ips_case_number": "", "ips_title": "Jira issue", "jira_id": "WIFI-9"},
        }
        with (
            patch.object(loading_dashboard, "_read_json", return_value={}),
            patch.object(loading_dashboard, "_fetch_ips_details", return_value={}),
            patch.object(loading_dashboard, "_fetch_case_reader_comments", return_value={}) as ips_comments,
            patch.object(loading_dashboard, "_fetch_case_reader_jira_comments", return_value={}),
            patch.object(loading_dashboard, "_get_case_reader", return_value=reader),
            patch.object(loading_dashboard, "_save_case_reader_cache"),
            patch.object(loading_dashboard, "_save_case_reader_run_state"),
            patch.object(loading_dashboard, "_read_category_reviews", return_value={}),
        ):
            loading_dashboard._run_case_reader_backfill(queue)

        ips_comments.assert_called_once_with(["123"])
        self.assertEqual(reader.classify.call_count, 2)

    def test_snapshot_response_attaches_reader_ownership(self):
        rows = [{"issue_details": [{"ips_case_number": "123"}]}]
        handler = object.__new__(loading_dashboard.LoadingDashboardHandler)
        payloads = []
        with (
            patch.object(handler, "_read_snapshot", return_value={"generated_at": "now", "rows": rows}),
            patch.object(handler, "_send_json", side_effect=payloads.append),
            patch.object(
                loading_dashboard,
                "_attach_team_loading_ownership",
                return_value=[{"issue_details": [{"ips_case_number": "123", "action_owner": "intel"}]}],
            ) as attach,
        ):
            handler._send_snapshot("latest")

        attach.assert_called_once_with(rows)
        self.assertEqual(payloads[0]["rows"][0]["issue_details"][0]["action_owner"], "intel")

    def test_team_loading_prefers_human_review_over_current_reader(self):
        current = {
            "model": "microsoft-decision-1.1",
            "extraction_model": "gpt-5.4-mini",
            "prompt_version": loading_dashboard.CASE_READER_PROMPT_VERSION,
        }
        reader_cache = {
            "00123": {**current, "category": "Audio"},
            "00456": {**current, "category": "OEM Tools"},
            "00789": {**current, "category": "BIOS", "prompt_version": "stale"},
        }
        human_reviews = {
            "123": {"ips_case_number": "123", "human_category": "Connectivity"},
            "999": {"ips_case_number": "999", "human_category": "", "is_valid_wireless_issue": "0"},
        }
        with (
            patch.object(loading_dashboard, "_read_json", return_value=reader_cache),
            patch.object(loading_dashboard, "_read_category_reviews", return_value=human_reviews),
            patch.object(loading_dashboard, "_case_reader_enabled", return_value=True),
            patch.object(loading_dashboard, "_case_reader_model_name", return_value=current["model"]),
            patch.object(loading_dashboard, "_case_reader_extraction_model_name", return_value=current["extraction_model"]),
        ):
            overrides = loading_dashboard._team_loading_category_overrides()
        self.assertEqual(overrides, {
            "456": "OEM Tools",
            "123": "Connectivity",
            "999": issue_category_model.NON_WIRELESS_OVERRIDE,
        })

    def test_high_confidence_systemone_uses_fast_path(self):
        raw_result = {
            "answers": {
                "issue_domain": {"choice": "Connectivity", "confidence": 0.91, "probabilities": {}},
                "action_owner": {"choice": "intel", "confidence": 0.9, "probabilities": {}},
            }
        }
        with (
            patch.object(loading_dashboard, "_case_reader_systemone_request", return_value=raw_result) as decision,
            patch.object(loading_dashboard, "_case_reader_extract_evidence") as extract,
            patch.object(loading_dashboard, "_case_reader_extraction_enabled", return_value=True),
            patch.object(loading_dashboard, "_case_reader_refinement_threshold", return_value=0.80),
        ):
            result = json.loads(loading_dashboard._case_reader_systemone_llm("raw case prompt", "system"))
        decision.assert_called_once()
        extract.assert_not_called()
        self.assertEqual(result["issue_domain"], "Connectivity")
        self.assertFalse(result["refined"])

    def test_low_confidence_systemone_uses_natural_language_refinement(self):
        raw_result = {
            "answers": {
                "issue_domain": {"choice": "BIOS", "confidence": 0.62, "probabilities": {}},
                "action_owner": {"choice": "intel", "confidence": 0.95, "probabilities": {}},
            }
        }
        refined_result = {
            "answers": {
                "issue_domain": {"choice": "OEM Tools", "confidence": 0.93, "probabilities": {}},
                "action_owner": {"choice": "intel", "confidence": 0.96, "probabilities": {}},
            }
        }
        extracted = {
            "clean_description": "The puncturing function is missing from the WRT BIOS tool.",
            "issue_subcategory": "",
            "evidence": ["Intel confirmed the function has not been added."],
            "reasoning": "This is a missing tool capability, not a BIOS defect.",
            "next_action": "Intel to provide a target version.",
        }
        with (
            patch.object(loading_dashboard, "_case_reader_systemone_request", side_effect=[raw_result, refined_result]) as decision,
            patch.object(loading_dashboard, "_case_reader_extract_evidence", return_value=extracted) as extract,
            patch.object(loading_dashboard, "_case_reader_extraction_enabled", return_value=True),
            patch.object(loading_dashboard, "_case_reader_refinement_threshold", return_value=0.80),
        ):
            result = json.loads(loading_dashboard._case_reader_systemone_llm("raw case prompt", "system"))

        extract.assert_called_once_with("raw case prompt", "system")
        self.assertEqual(decision.call_count, 2)
        refined_state = decision.call_args_list[1].args[0]
        self.assertIn("puncturing", refined_state["clean_description"].casefold())
        self.assertNotIn("original_case", refined_state)
        self.assertNotIn("case", refined_state)
        self.assertEqual(result["issue_domain"], "OEM Tools")
        self.assertEqual(result["clean_description"], extracted["clean_description"])
        self.assertEqual(result["confidence"], 0.93)
        self.assertEqual(result["next_action"], extracted["next_action"])

    def test_systemone_transport_maps_choice_answers_to_reader_json(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({
                    "model": "microsoft-decision-1.1",
                    "answers": {
                        "issue_domain": {"choice": "OEM Tools", "confidence": 0.93, "probabilities": {}},
                        "issue_subcategory": {"choice": "NDT", "confidence": 0.8, "probabilities": {}},
                        "action_owner": {"choice": "intel", "confidence": 0.9, "probabilities": {}},
                    },
                }).encode("utf-8")

        class FakeOpener:
            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return FakeResponse()

        opener = FakeOpener()
        with (
            patch.object(loading_dashboard, "_case_reader_model_name", return_value="microsoft-decision-1.1"),
            patch.object(loading_dashboard, "_case_reader_systemone_url", return_value="https://example.test/systemone"),
            patch.object(issue_category_model, "_DEFAULT_API_KEY", "test-key"),
            patch.object(issue_category_model, "_HTTP_OPENER", opener),
        ):
            result = json.loads(loading_dashboard._case_reader_llm("case prompt", "system prompt"))

        payload = json.loads(opener.request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "microsoft-decision-1.1")
        self.assertEqual(payload["state"], {"system": "system prompt", "case": "case prompt"})
        self.assertEqual(set(payload["questions"]), {"issue_domain", "action_owner"})
        self.assertEqual(result["issue_domain"], "OEM Tools")
        self.assertEqual(result["issue_subcategory"], "")
        self.assertEqual(result["action_owner"], "intel")

    def test_llm_transport_uses_configured_http_opener_without_openai_sdk(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"choices":[{"message":{"content":"{\\"issue_domain\\":\\"BSOD\\"}"}}]}'

        class FakeOpener:
            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return FakeResponse()

        opener = FakeOpener()
        with (
            patch.object(loading_dashboard, "_case_reader_model_name", return_value="test-model"),
            patch.object(issue_category_model, "_DEFAULT_API_KEY", "test-key"),
            patch.object(issue_category_model, "_DEFAULT_BASE_URL", "https://example.test/v1"),
            patch.object(issue_category_model, "_HTTP_OPENER", opener),
        ):
            self.assertEqual(loading_dashboard._case_reader_llm("prompt", "system"), '{"issue_domain":"BSOD"}')
        request_payload = json.loads(opener.request.data.decode("utf-8"))
        self.assertEqual(request_payload["model"], "test-model")
        self.assertEqual(request_payload["temperature"], 0.0)
        self.assertEqual(opener.timeout, 90.0)

    def test_shadow_backfill_is_opt_in(self):
        with (
            patch.dict(os.environ, {"CASE_READER_ENABLED": "0"}),
            patch.object(loading_dashboard, "_case_reader_model_name", return_value="test-model"),
            patch.object(loading_dashboard.threading, "Thread") as thread,
        ):
            self.assertFalse(loading_dashboard._case_reader_enabled())
            loading_dashboard._start_case_reader_backfill({"12345": {}})
        thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()