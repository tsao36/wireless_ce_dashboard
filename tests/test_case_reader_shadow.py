import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import loading_dashboard
import issue_category_model
from handsfree_case_reader_handoff.case_domain_reader import CaseDomainReader


class CaseReaderShadowAdapterTests(unittest.TestCase):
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