import unittest
from datetime import date

from loading_dashboard import _build_avatar_usage_payload, _normalize_avatar_case_number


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


if __name__ == "__main__":
    unittest.main()
