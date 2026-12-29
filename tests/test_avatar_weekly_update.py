import json
import urllib.request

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
                    {
                        "engineer": "Bingyue Sun",
                        "total_issues": 2,
                        "avatar_issues": 0,
                        "eligible_issues": 2,
                        "adoption_rate": 0.0,
                        "eligible_adoption_rate": 0.0,
                        "issues": [
                            {"ips_case_number": "2010", "used_avatar": False},
                            {"ips_case_number": "2011", "used_avatar": False},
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


def _sample_telemetry():
    return {
        "window": {"start": "2026-12-21", "end_exclusive": "2026-12-28"},
        "feedback_insights": [
            {
                "day": "2026-12-22",
                "engineer": "bingyues",
                "domain": "bt",
                "case_nbr": "01040107",
                "verdict": "down",
                "skill_id": "Bluetooth_Connection_Lifecycle_Analysis",
                "why_wrong": "",
                "should_be": "",
                "note": "",
                "root_cause": "",
                "correct_approach": "",
                "missing_explanation": True,
            },
        ],
        "skill_feedback": [
            {
                "skill_id": "Bluetooth_Connection_Lifecycle_Analysis",
                "technology": "bt",
                "thumbs_up": 1,
                "thumbs_down": 2,
                "rated_helpful": 0,
                "rated_wrong": 1,
                "complaints": 1,
            },
        ],
        "handsfree_totals": {
            "drafts": 14,
            "viewed": 2,
            "posted": 0,
            "posted_as_suggested": 0,
            "posted_after_edit": 0,
            "rejected": 0,
            "unseen_backlog": 10,
        },
        "handsfree_by_owner": [
            {
                "owner": "Timdaway Lai",
                "drafts": 8,
                "viewed": 0,
                "posted": 0,
                "unseen_backlog": 6,
            },
        ],
        "usage_by_user": [],
        "activity_errors": [
            {
                "status": "error",
                "error_code": "timeout",
                "feature": "chatbot_turn",
                "agent": "wifi",
                "count": 3,
                "avg_latency_ms": 45000,
            },
        ],
    }


def test_build_weekly_update_message_includes_goal_action_plan_and_team_breakdown():
    ai_briefing = weekly._normalize_ai_briefing(
        {
            "headline": "Close unexplained BT downvotes and clear Handsfree draft backlog.",
            "executive_summary": "Adoption held at 30%, but BT skill downvotes lack notes and 10 Handsfree drafts remain unseen.",
            "action_items": [
                {
                    "owner": "Bingyue Sun",
                    "priority": "high",
                    "category": "feedback",
                    "action": "Add why_wrong notes on case 01040107 for Bluetooth_Connection_Lifecycle_Analysis.",
                    "evidence": "Downvoted 01040107 without explanation.",
                    "expected_impact": "Enables BT skill authors to fix the failing rule.",
                },
                {
                    "owner": "Timdaway Lai",
                    "priority": "medium",
                    "category": "handsfree_review",
                    "action": "Review 6 unseen Handsfree drafts and post or reject them.",
                    "evidence": "8 drafts generated, 0 viewed, 6 unseen.",
                    "expected_impact": "Generates edit/rejection quality signal for Handsfree.",
                },
            ],
            "skill_quality_findings": [
                {
                    "skill": "Bluetooth_Connection_Lifecycle_Analysis",
                    "status": "needs_fix",
                    "finding": "2 thumbs-down and 1 rated_wrong this week.",
                    "recommended_fix": "Audit disconnect/reconnect state transition checks.",
                }
            ],
            "adoption_and_workflow_gaps": ["10 of 14 Handsfree drafts remain unseen."],
            "bright_spots": ["KJ Fang reached 100% eligible adoption (2/2 cases)."],
        },
        model="gpt-5.4-mini",
        ai_generated=True,
    )

    msg = weekly.build_weekly_update_message(
        _sample_payload(),
        base_url="https://wireless-ce-dashboard.intel.com",
        sender="jonathan.tsao@intel.com",
        to_list=["team@intel.com"],
        cc_list=["lead@intel.com"],
        goal_pct=80.0,
        telemetry=_sample_telemetry(),
        ai_briefing=ai_briefing,
    )

    assert "80% Useful" in msg["Subject"]
    assert msg["To"] == "team@intel.com"
    assert msg["Cc"] == "lead@intel.com"

    plain = msg.get_body(("plain",)).get_content()
    html_body = msg.get_body(("html",)).get_content()

    assert "WHO NEEDS TO DO WHAT THIS WEEK" in plain
    assert "Bingyue Sun" in plain
    assert "01040107" in plain
    assert "Bluetooth_Connection_Lifecycle_Analysis" in plain
    assert "Handsfree drafts: 14 generated, 2 viewed, 0 posted, 10 unseen backlog" in plain
    assert "Goal: 80%" in plain
    assert "WiFi: 100.0% eligible adoption (4/4 eligible IPS; 4 total)" in plain
    assert "BT: 50.0% eligible adoption (1/2 eligible IPS; 3 total)" in plain
    assert "Who Needs to Do What This Week" in html_body
    assert "AI Telemetry Analysis (gpt-5.4-mini)" in html_body
    assert "KJ Fang" in html_body
    assert "Met (+0.0% vs 80% goal)" in html_body
    assert "10.0% to 80% goal" in html_body


def test_build_fallback_briefing_surfaces_unexplained_downvotes_backlog_and_errors():
    digest = weekly.build_telemetry_digest(_sample_payload(), _sample_telemetry(), goal_pct=80.0)
    fallback = weekly.build_fallback_briefing(digest)

    assert fallback["ai_generated"] is False
    owners = {item["owner"] for item in fallback["action_items"]}
    assert "bingyues" in owners
    assert "Timdaway Lai" in owners
    assert "KJ Fang" in owners
    assert "Bingyue Sun" in owners
    assert any("AVATAR Skill Maintainers" in o for o in owners)
    assert any("AVATAR Platform" in o for o in owners)
    assert any(s["skill"] == "Bluetooth_Connection_Lifecycle_Analysis" for s in fallback["skill_quality_findings"])


def test_analyze_weekly_telemetry_with_ai_parses_llm_json(monkeypatch):
    monkeypatch.setenv("GNAI_TOKEN", "test-token")
    monkeypatch.setenv("GNAI_URL", "https://example.test/v1")

    fake_llm_json = {
        "headline": "Fix BT skill accuracy and clear unseen drafts.",
        "executive_summary": "Two clear bottlenecks this week.",
        "action_items": [
            {
                "owner": "Bingyue Sun",
                "priority": "high",
                "category": "feedback",
                "action": "Document why case 01040107 was downvoted.",
                "evidence": "Case 01040107 had thumbs-down with empty note.",
                "expected_impact": "Unblocks skill.md fix.",
            }
        ],
        "skill_quality_findings": [],
        "adoption_and_workflow_gaps": ["Handsfree backlog growing."],
        "bright_spots": ["KJ Fang 100% adoption."],
    }

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            body = {"choices": [{"message": {"content": json.dumps(fake_llm_json)}}]}
            return json.dumps(body).encode("utf-8")

    class _FakeOpener:
        def open(self, req, timeout=0):
            return _FakeResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FakeOpener())

    digest = weekly.build_telemetry_digest(_sample_payload(), _sample_telemetry(), goal_pct=80.0)
    result = weekly.analyze_weekly_telemetry_with_ai(digest, model="gpt-5.4-mini")

    assert result["ai_generated"] is True
    assert result["model"] == "gpt-5.4-mini"
    assert result["headline"] == "Fix BT skill accuracy and clear unseen drafts."
    assert len(result["action_items"]) == 1
    assert result["action_items"][0]["owner"] == "Bingyue Sun"


def test_save_latest_weekly_briefing_overwrites_and_formats_duration(tmp_path):
    from datetime import date
    import loading_dashboard as dashboard

    out_path = tmp_path / "avatar_weekly_briefing_latest.json"

    first = weekly._normalize_ai_briefing(
        {"headline": "Old week report", "executive_summary": "Older summary", "action_items": []},
        model="gpt-5.6-luna",
        ai_generated=True,
    )
    weekly.save_latest_weekly_briefing(
        first,
        week_start=date(2026, 12, 14),
        week_end_exclusive=date(2026, 12, 21),
        output_path=out_path,
    )

    second = weekly._normalize_ai_briefing(
        {
            "headline": "Latest week report",
            "executive_summary": "Newest summary",
            "action_items": [
                {
                    "owner": "Bingyue Sun",
                    "priority": "high",
                    "category": "feedback",
                    "action": "Rate case 1043352.",
                    "evidence": "1 unrated case.",
                    "expected_impact": "Improves tracking.",
                }
            ],
            "zh": {
                "headline": "本週最新簡報",
                "executive_summary": "本週摘要",
                "action_items": [
                    {
                        "owner": "Bingyue Sun",
                        "priority": "high",
                        "category": "feedback",
                        "action": "請為案件 1043352 完成評分。",
                        "evidence": "1 筆未評分案件。",
                        "expected_impact": "提升品質追蹤覆蓋率。",
                    }
                ],
                "skill_quality_findings": [],
                "adoption_and_workflow_gaps": [],
                "bright_spots": [],
            },
        },
        model="gpt-5.6-luna",
        ai_generated=True,
    )
    saved = weekly.save_latest_weekly_briefing(
        second,
        week_start=date(2026, 12, 21),
        week_end_exclusive=date(2026, 12, 28),
        output_path=out_path,
    )

    assert saved["duration_label"] == "12/21 to 12/27"
    assert saved["zh"]["headline"] == "本週最新簡報"
    loaded = dashboard._read_avatar_weekly_briefing(out_path)
    assert loaded is not None
    assert loaded["headline"] == "Latest week report"
    assert loaded["duration_label"] == "12/21 to 12/27"
    assert loaded["zh"]["action_items"][0]["action"] == "請為案件 1043352 完成評分。"
    assert len(list(tmp_path.glob("*.json"))) == 1
