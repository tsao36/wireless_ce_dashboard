import unittest
from unittest.mock import patch

import issue_category_model


class PredictedCategoryNormalizationTests(unittest.TestCase):
    def test_loading_can_disable_llm_backend(self):
        with (patch.object(issue_category_model, "_PREDICT_BACKEND", "llm"),
              patch.object(issue_category_model, "_llm_predict_category", side_effect=AssertionError("LLM called")),
              patch.object(issue_category_model, "_predict_with_confidence", return_value=("Connectivity", 0.9))):
            result = issue_category_model.classify_and_weight_rows(
                [{"title": "Generic symptom", "technology": "WiFi"}],
                model_bundle={"pipeline": object()}, category_weights={},
                category_technology_weights={}, default_weight=1.0, use_llm=False,
            )
        self.assertEqual(result[0]["predicted_human_category"], "Connectivity")
        self.assertEqual(result[0]["category_method"], "Machine learning")

    def test_case_reader_only_never_uses_rules_models_or_human_overrides(self):
        with patch.object(issue_category_model, "classify_issue_title", side_effect=AssertionError("unexpected classifier")):
            result = issue_category_model.classify_and_weight_rows(
                [{"ips_case_number": "00123", "title": "Bluetooth mute", "technology": "BT", "is_field_issue": True},
                 {"jira_id": "WIFI-1", "title": "[ICPS5.0] Link Sense issue", "technology": "Software"}],
                model_bundle={}, category_weights={"connectivity": 2.0},
                category_technology_weights={}, default_weight=1.0,
                category_overrides={"123": "Audio"},
                case_reader_predictions={"123": {"category": "Connectivity", "reasoning": "Connection drops.", "confidence": 0.8}},
            )
        self.assertEqual(result[0]["predicted_human_category"], "Connectivity")
        self.assertEqual(result[0]["category_method"], "Case Reader (microsoft-decision-1.1)")
        self.assertEqual(result[0]["issue_weight"], 2.0)
        self.assertEqual(result[1]["predicted_human_category"], "Pending Case Reader")
        self.assertEqual(result[1]["issue_weight"], 0.0)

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
        self.assertEqual(result["category_method"], "Human review")

    def test_decision_methods_follow_final_category(self):
        rows = [
            {"title": "[ICPS5.0] Link Sense issue", "technology": "Software"},
            {"title": "Bluetooth mute failure", "technology": "BT"},
            {"title": "Customer issue", "technology": "WiFi", "is_field_issue": True},
            {"title": "Customer issue", "technology": "WiFi"},
        ]
        result = issue_category_model.classify_and_weight_rows(
            rows, model_bundle={"pipeline": None}, category_weights={},
            category_technology_weights={}, default_weight=1.0,
        )
        self.assertEqual([row["category_method"] for row in result],
                         ["Rule", "BT title rule", "Field issue rule", "Fallback"])
        self.assertEqual([row["predicted_human_category"] for row in result],
                         ["ICPS/Killer", "Audio", "Field Issue", "Need-Triage"])

    def test_llm_reasoning_is_preserved(self):
        decision = {}
        with patch.object(issue_category_model, "_PREDICT_BACKEND", "llm"), patch.object(
            issue_category_model, "_llm_predict_category_response",
            return_value={"primary_category": "Audio", "confidence": 0.8, "reasoning": "Audio playback fails."},
        ):
            result = issue_category_model.classify_issue_title(
                {"pipeline": None}, "Playback issue", decision=decision,
            )
        self.assertEqual(result, ("Audio", 0.8))
        self.assertEqual(decision, {"method": "LLM", "reason": "Audio playback fails."})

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
