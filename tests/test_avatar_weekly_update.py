import avatar_weekly_update as weekly


def _sample_payload():
    return {
        "periods": {
            "week": {
                "start": "2026-12-21",
                "end_exclusive": "2026-12-28",
                "total_issues": 10,
                "avatar_issues": 3,
                "eligible_issues": 10,
                "adoption_rate": 30.0,
                "eligible_adoption_rate": 30.0,
                "uses": 25,
                "analyses": 18,
                "chats": 7,
                "active_users": 6,
                "feedback": {"positive": 4, "negative": 1, "signals": 5},
                "useful_result_issues": 2,
                "partial_result_issues": 1,
                "not_useful_result_issues": 0,
                "rated_result_issues": 3,
                "unrated_result_issues": 0,
                "useful_result_rate": 66.7,
                "engineers": [
                    {
                        "engineer": "KJ Fang",
                        "total_issues": 2,
                        "avatar_issues": 2,
                        "eligible_issues": 2,
                        "adoption_rate": 100.0,
                        "eligible_adoption_rate": 100.0,
                        "issues": [
                            {"ips_case_number": "1001", "used_avatar": True},
                            {"ips_case_number": "1002", "used_avatar": True},
                        ],
                    },
                ],
            },
            "month": {
                "start": "2026-12-01",
                "end_exclusive": "2027-01-01",
                "total_issues": 40,
                "avatar_issues": 12,
                "eligible_issues": 38,
                "adoption_rate": 30.0,
                "eligible_adoption_rate": 31.6,
                "uses": 120,
                "analyses": 80,
                "chats": 40,
                "active_users": 15,
                "feedback": {"positive": 16, "negative": 4, "signals": 20},
                "useful_result_issues": 4,
                "partial_result_issues": 1,
                "not_useful_result_issues": 1,
                "rated_result_issues": 6,
                "unrated_result_issues": 6,
                "useful_result_rate": 66.7,
                "engineers": [
                    {
                        "engineer": "KJ Fang",
                        "total_issues": 4,
                        "avatar_issues": 4,
                        "eligible_issues": 4,
                        "adoption_rate": 100.0,
                        "eligible_adoption_rate": 100.0,
                        "issues": [
                            {"ips_case_number": "1001", "used_avatar": True},
                            {"ips_case_number": "1002", "used_avatar": True},
                            {"ips_case_number": "1003", "used_avatar": True},
                            {"ips_case_number": "1004", "used_avatar": True},
                        ],
                    },
                    {
                        "engineer": "Bingyue Sun",
                        "total_issues": 3,
                        "avatar_issues": 1,
                        "eligible_issues": 2,
                        "adoption_rate": 33.3,
                        "eligible_adoption_rate": 50.0,
                        "issues": [
                            {"ips_case_number": "2001", "used_avatar": True},
                            {"ips_case_number": "2002", "used_avatar": False},
                            {
                                "ips_case_number": "2003",
                                "used_avatar": False,
                                "non_use_reason": {"reason_code": "insufficient_debug_data"},
                            },
                        ],
                    },
                ],
            },
            "year": {
                "start": "2026-01-01",
                "end_exclusive": "2027-01-01",
                "total_issues": 500,
                "avatar_issues": 100,
                "eligible_issues": 490,
                "adoption_rate": 20.0,
                "eligible_adoption_rate": 20.4,
                "uses": 900,
                "analyses": 600,
                "chats": 300,
                "active_users": 25,
                "feedback": {"positive": 70, "negative": 30, "signals": 100},
                "useful_result_issues": 10,
                "partial_result_issues": 5,
                "not_useful_result_issues": 5,
                "rated_result_issues": 20,
                "unrated_result_issues": 80,
                "useful_result_rate": 50.0,
                "engineers": [],
            },
        }
    }


def test_build_weekly_update_message_includes_goal_and_team_breakdown():
    msg = weekly.build_weekly_update_message(
        _sample_payload(),
        base_url="https://wireless-ce-dashboard.intel.com",
        sender="jonathan.tsao@intel.com",
        to_list=["team@intel.com"],
        cc_list=["lead@intel.com"],
        goal_pct=80.0,
    )

    assert "80% Useful" in msg["Subject"]
    assert msg["To"] == "team@intel.com"
    assert msg["Cc"] == "lead@intel.com"

    plain = msg.get_body(("plain",)).get_content()
    html_body = msg.get_body(("html",)).get_content()

    assert "Goal: 80%" in plain
    assert "WiFi: 100.0% eligible adoption (4/4 eligible IPS; 4 total)" in plain
    assert "BT: 50.0% eligible adoption (1/2 eligible IPS; 3 total)" in plain
    assert "KJ Fang" in html_body
    assert "Met (+0.0% vs 80% goal)" in html_body
    assert "10.0% to 80% goal" in html_body
