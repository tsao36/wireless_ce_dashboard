import unittest
from unittest.mock import patch

import issue_category_model


class PredictedCategoryNormalizationTests(unittest.TestCase):
    def test_stale_model_categories_route_to_need_triage(self):
        self.assertEqual(issue_category_model._normalize_predicted_category("Schematic"), "Need-Triage")
        self.assertEqual(issue_category_model._normalize_predicted_category("Layout"), "Need-Triage")

    def test_current_categories_are_preserved(self):
        self.assertEqual(issue_category_model._normalize_predicted_category("Connectivity"), "Connectivity")

    def test_case_reader_replaces_disputed_low_confidence_prediction(self):
        result = issue_category_model.predict_issue_category_hybrid(
            {
                "ips_title": "Customer reports roaming drops",
                "ml_pred": "Performance",
                "ml_confidence": 0.42,
                "llm1": {"category": "Performance", "confidence": 0.61},
                "llm2": {"category": "Connectivity", "confidence": 0.64},
                "case_reader_category": "Roaming",
            }
        )
        self.assertEqual(result["primary_category"], "Roaming")
        self.assertEqual(result["routing_tier"], "Tier2_CaseReader")
        self.assertTrue(result["needs_human_review"])
        self.assertEqual(result["ml_category"], "Performance")

    def test_tier_one_rule_still_precedes_case_reader(self):
        result = issue_category_model.predict_issue_category_hybrid(
            {
                "ips_title": "[ICPS5.0] Link Sense issue",
                "technology": "Software",
                "case_reader_category": "Connectivity",
            }
        )
        self.assertEqual(result["primary_category"], "ICPS/Killer")
        self.assertEqual(result["routing_tier"], "Tier1_Rule")

    def test_reviewed_category_override_changes_weight(self):
        with patch.object(
            issue_category_model, "classify_issue_title", return_value=("Connectivity", 0.91)
        ):
            result = issue_category_model.classify_and_weight_rows(
                [{"ips_case_number": "00123", "title": "Reconnect failure", "technology": "WiFi"}],
                model_bundle={"feature_mode": "legacy"},
                category_weights={"connectivity": 1.2, "audio": 2.5},
                category_technology_weights={},
                default_weight=1.0,
                category_overrides={"123": "Audio"},
            )[0]
        self.assertEqual(result["predicted_human_category"], "Audio")
        self.assertEqual(result["category_confidence"], 1.0)
        self.assertEqual(result["issue_weight"], 2.5)

    def test_non_wireless_override_has_zero_weight(self):
        with patch.object(
            issue_category_model, "classify_issue_title", return_value=("Connectivity", 0.8)
        ):
            result = issue_category_model.classify_and_weight_rows(
                [{"ips_case_number": "00123", "title": "Non-wireless complaint", "technology": "WiFi"}],
                model_bundle={"feature_mode": "legacy"},
                category_weights={"connectivity": 1.9},
                category_technology_weights={},
                default_weight=1.0,
                category_overrides={"123": issue_category_model.NON_WIRELESS_OVERRIDE},
            )[0]
        self.assertEqual(result["predicted_human_category"], "Not Wireless")
        self.assertEqual(result["issue_weight"], 0.0)

    def test_jira_only_category_override_changes_weight(self):
        with patch.object(
            issue_category_model, "classify_issue_title", return_value=("Connectivity", 0.8)
        ):
            result = issue_category_model.classify_and_weight_rows(
                [{"jira_id": "wifi-983799", "title": "Cannot bring up WLAN", "technology": "WiFi"}],
                model_bundle={"feature_mode": "legacy"},
                category_weights={"connectivity": 1.9, "yb/lost": 2.2},
                category_technology_weights={},
                default_weight=1.0,
                category_overrides={"WIFI-983799": "YB/Lost"},
            )[0]
        self.assertEqual(result["predicted_human_category"], "YB/Lost")
        self.assertEqual(result["issue_weight"], 2.2)


if __name__ == "__main__":
    unittest.main()
