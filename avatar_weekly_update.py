"""Send a Sunday weekly AVATAR usage & quality briefing using AI to analyze weekly telemetry and recommend who needs to do what."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import smtplib
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import loading_dashboard as dashboard
from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("avatar_weekly_update")
DEFAULT_BASE_URL = "https://wireless-ce-dashboard.intel.com"
DEFAULT_FEEDBACK_GOAL_PCT = 80.0
DEFAULT_GNAI_URL = "https://gnai.intel.com/api/providers/openai/v1"
DEFAULT_AI_MODEL = "gpt-5.6-luna"
FALLBACK_AI_MODELS = ("gpt-5.6-luna", "gpt-6-luna", "gpt-6-sol")

TEAM_MEMBERS = {
    "WiFi": {
        "zhiqiang cai", "charles chu", "kj fang", "timdaway lai",
        "frank lee", "jackx lee", "frank yang", "brenton wu",
    },
    "BT": {
        "matt chen", "steven1 chen", "yu-wei chen", "wesley kuo",
        "bingyue sun", "juan zou", "brenton wu",
    },
    "Software": {"sam hsu"},
}


def load_recipients(path: Path) -> tuple[list[str], list[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    to_list = [str(addr).strip() for addr in (data.get("to") or []) if "@" in str(addr)]
    cc_list = [str(addr).strip() for addr in (data.get("cc") or []) if "@" in str(addr)]
    return to_list, cc_list


def _feedback_pct(period_data: dict[str, Any]) -> tuple[float | None, int, int, int]:
    fb = period_data.get("feedback") or {}
    positive = int(fb.get("positive") or 0)
    negative = int(fb.get("negative") or 0)
    signals = int(fb.get("signals") or (positive + negative))
    if signals <= 0:
        return None, positive, negative, 0
    return round(positive * 100.0 / signals, 1), positive, negative, signals


def _useful_pct(period_data: dict[str, Any]) -> tuple[float | None, int, int, int, int, int]:
    useful = int(period_data.get("useful_result_issues") or 0)
    partial = int(period_data.get("partial_result_issues") or 0)
    not_useful = int(period_data.get("not_useful_result_issues") or 0)
    rated = int(period_data.get("rated_result_issues") or (useful + partial + not_useful))
    avatar_issues = int(period_data.get("avatar_issues") or 0)
    unrated = int(period_data.get("unrated_result_issues") if period_data.get("unrated_result_issues") is not None else max(0, avatar_issues - rated))
    if rated <= 0:
        return None, useful, partial, not_useful, rated, unrated
    rate = period_data.get("useful_result_rate")
    pct = float(rate) if rate is not None else round(useful * 100.0 / rated, 1)
    return pct, useful, partial, not_useful, rated, unrated


def _goal_status_text(pct: float | None, goal_pct: float) -> tuple[str, str, str]:
    """Return (label, bg_color, text_color) for a goal badge."""
    if pct is None:
        return f"Goal: {goal_pct:.0f}% useful", "#E3E8EE", "#455568"
    if pct >= goal_pct:
        return f"Met (+{pct - goal_pct:.1f}% vs {goal_pct:.0f}% goal)", "#D6EEE8", "#0E5A47"
    return f"{goal_pct - pct:.1f}% to {goal_pct:.0f}% goal", "#FDE6CE", "#9A470A"


def summarize_teams(period_data: dict[str, Any]) -> list[dict[str, Any]]:
    engineers = period_data.get("engineers") or []
    rows: list[dict[str, Any]] = []
    for team_name, members in TEAM_MEMBERS.items():
        all_cases: set[str] = set()
        avatar_cases: set[str] = set()
        ineligible_cases: set[str] = set()
        matched_engineers = 0
        for eng in engineers:
            name = str(eng.get("engineer") or "").strip().casefold()
            if name not in members:
                continue
            matched_engineers += 1
            for issue in eng.get("issues") or []:
                ips = str(issue.get("ips_case_number") or "").strip()
                if not ips:
                    continue
                all_cases.add(ips)
                if issue.get("used_avatar"):
                    avatar_cases.add(ips)
                else:
                    code = ((issue.get("non_use_reason") or {}).get("reason_code") or "").strip()
                    if code in dashboard.AVATAR_INELIGIBLE_REASON_CODES:
                        ineligible_cases.add(ips)
        total = len(all_cases)
        avatar = len(avatar_cases)
        eligible = max(0, total - len(ineligible_cases))
        rows.append({
            "team": team_name,
            "engineers": matched_engineers,
            "total_issues": total,
            "avatar_issues": avatar,
            "eligible_issues": eligible,
            "raw_rate": round(avatar * 100.0 / total, 1) if total else 0.0,
            "eligible_rate": round(avatar * 100.0 / eligible, 1) if eligible else 0.0,
        })
    return rows


def _format_period_range(period_data: dict[str, Any]) -> str:
    start = str(period_data.get("start") or "")
    end_excl = str(period_data.get("end_exclusive") or "")
    if not start:
        return "-"
    try:
        start_d = date.fromisoformat(start[:10])
        end_d = date.fromisoformat(end_excl[:10]) - timedelta(days=1) if end_excl else start_d
        return f"{start_d.isoformat()} to {end_d.isoformat()}"
    except ValueError:
        return start


def _text(value: Any) -> str:
    return str(value or "").strip()


def _safe_json(text: str) -> Any:
    cleaned = _text(text)
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _period_bounds(period_data: dict[str, Any]) -> tuple[date, date]:
    start_raw = _text(period_data.get("start"))
    end_raw = _text(period_data.get("end_exclusive"))
    today = date.today()
    default_start = today - timedelta(days=today.weekday())
    default_end = default_start + timedelta(days=7)
    try:
        start_d = date.fromisoformat(start_raw[:10]) if start_raw else default_start
    except ValueError:
        start_d = default_start
    try:
        end_d = date.fromisoformat(end_raw[:10]) if end_raw else (start_d + timedelta(days=7))
    except ValueError:
        end_d = default_end
    return start_d, end_d


def load_weekly_telemetry(week_start: date, week_end: date) -> dict[str, Any]:
    """Query detailed AVATAR telemetry tables for [week_start, week_end)."""
    telemetry: dict[str, Any] = {
        "window": {"start": week_start.isoformat(), "end_exclusive": week_end.isoformat()},
        "feedback_insights": [],
        "skill_feedback": [],
        "handsfree_by_owner": [],
        "handsfree_totals": {},
        "usage_by_user": [],
        "activity_errors": [],
    }
    conn, pooled = dashboard._yearly_db_connection()
    try:
        with conn.cursor() as cur:
            # 1. Detailed feedback insights (thumbs, complaints, why_wrong, should_be, root_cause)
            try:
                cur.execute(
                    """
                    SELECT day, engineer, domain, case_nbr, case_subject, signal, verdict,
                           skill_id, step_label, why_wrong, should_be, note, root_cause,
                           correct_approach, feedback_layer, result_type
                    FROM avatar_gold_feedback_insight
                    WHERE day >= %s AND day < %s
                    ORDER BY day DESC, submitted_at DESC
                    LIMIT 120
                    """,
                    (week_start, week_end),
                )
                for row in cur.fetchall():
                    (
                        day_v, eng, domain, case_nbr, subject, signal, verdict,
                        skill_id, step_label, why_wrong, should_be, note, root_cause,
                        correct_approach, feedback_layer, result_type,
                    ) = row
                    has_detail = any(_text(v) for v in (why_wrong, should_be, note, root_cause, correct_approach))
                    telemetry["feedback_insights"].append({
                        "day": day_v.isoformat() if isinstance(day_v, date) else _text(day_v),
                        "engineer": _text(eng),
                        "domain": _text(domain),
                        "case_nbr": _text(case_nbr),
                        "case_subject": _text(subject)[:140],
                        "signal": _text(signal),
                        "verdict": _text(verdict),
                        "skill_id": _text(skill_id),
                        "step_label": _text(step_label)[:100],
                        "why_wrong": _text(why_wrong)[:240],
                        "should_be": _text(should_be)[:240],
                        "note": _text(note)[:240],
                        "root_cause": _text(root_cause)[:240],
                        "correct_approach": _text(correct_approach)[:240],
                        "feedback_layer": _text(feedback_layer),
                        "result_type": _text(result_type),
                        "missing_explanation": (_text(verdict).casefold() == "down" and not has_detail),
                    })
            except Exception as exc:
                LOG.warning("Could not query avatar_gold_feedback_insight: %s", exc)

            # 2. Skill-level feedback aggregation
            try:
                cur.execute(
                    """
                    SELECT skill_id, technology,
                           SUM(COALESCE(thumbs_up, 0)) AS up_cnt,
                           SUM(COALESCE(thumbs_down, 0)) AS down_cnt,
                           SUM(COALESCE(rated_helpful, 0)) AS helpful_cnt,
                           SUM(COALESCE(rated_wrong, 0)) AS wrong_cnt,
                           SUM(COALESCE(complaints, 0)) AS complaint_cnt
                    FROM avatar_gold_skill_feedback
                    WHERE day >= %s AND day < %s
                    GROUP BY skill_id, technology
                    ORDER BY down_cnt DESC, wrong_cnt DESC, up_cnt DESC
                    LIMIT 40
                    """,
                    (week_start, week_end),
                )
                for skill_id, tech, up_cnt, down_cnt, helpful_cnt, wrong_cnt, complaint_cnt in cur.fetchall():
                    telemetry["skill_feedback"].append({
                        "skill_id": _text(skill_id) or "(unspecified)",
                        "technology": _text(tech),
                        "thumbs_up": int(up_cnt or 0),
                        "thumbs_down": int(down_cnt or 0),
                        "rated_helpful": int(helpful_cnt or 0),
                        "rated_wrong": int(wrong_cnt or 0),
                        "complaints": int(complaint_cnt or 0),
                    })
            except Exception as exc:
                LOG.warning("Could not query avatar_gold_skill_feedback: %s", exc)

            # 3. Handsfree draft funnel by case owner
            try:
                cur.execute(
                    """
                    SELECT COALESCE(NULLIF(TRIM(case_owner), ''), 'Unassigned') AS owner,
                           COUNT(*) AS drafts,
                           SUM(COALESCE(viewed, 0)) AS viewed,
                           SUM(COALESCE(posted, 0)) AS posted,
                           SUM(COALESCE(posted_as_suggested, 0)) AS posted_as_suggested,
                           SUM(COALESCE(posted_after_edit, 0)) AS posted_after_edit,
                           SUM(COALESCE(rejected, 0)) AS rejected,
                           SUM(COALESCE(unseen_backlog, 0)) AS unseen_backlog,
                           ROUND(AVG(edit_similarity)::numeric, 3) AS avg_edit_similarity,
                           ROUND(AVG(hours_to_first_view)::numeric, 1) AS avg_hours_to_view
                    FROM avatar_gold_handsfree_draft
                    WHERE day >= %s AND day < %s
                    GROUP BY owner
                    ORDER BY drafts DESC
                    LIMIT 30
                    """,
                    (week_start, week_end),
                )
                totals = {
                    "drafts": 0,
                    "viewed": 0,
                    "posted": 0,
                    "posted_as_suggested": 0,
                    "posted_after_edit": 0,
                    "rejected": 0,
                    "unseen_backlog": 0,
                }
                for row in cur.fetchall():
                    (
                        owner, drafts, viewed, posted, posted_sugg, posted_edit,
                        rejected, unseen, avg_sim, avg_hrs,
                    ) = row
                    rec = {
                        "owner": _text(owner),
                        "drafts": int(drafts or 0),
                        "viewed": int(viewed or 0),
                        "posted": int(posted or 0),
                        "posted_as_suggested": int(posted_sugg or 0),
                        "posted_after_edit": int(posted_edit or 0),
                        "rejected": int(rejected or 0),
                        "unseen_backlog": int(unseen or 0),
                        "avg_edit_similarity": float(avg_sim) if avg_sim is not None else None,
                        "avg_hours_to_view": float(avg_hrs) if avg_hrs is not None else None,
                    }
                    telemetry["handsfree_by_owner"].append(rec)
                    for key in totals:
                        totals[key] += rec[key]
                telemetry["handsfree_totals"] = totals
            except Exception as exc:
                LOG.warning("Could not query avatar_gold_handsfree_draft: %s", exc)

            # 4. Usage depth & friction by user (cancelled questions, attachments)
            try:
                cur.execute(
                    """
                    SELECT COALESCE(NULLIF(TRIM(user_name), ''), 'Unknown') AS uname,
                           SUM(COALESCE(uses, 0)) AS uses,
                           SUM(COALESCE(analyses, 0)) AS analyses,
                           SUM(COALESCE(chats, 0)) AS chats,
                           COUNT(DISTINCT NULLIF(TRIM(case_nbr), '')) AS cases_touched,
                           SUM(COALESCE(questions, 0)) AS questions,
                           SUM(COALESCE(answered_questions, 0)) AS answered_q,
                           SUM(COALESCE(cancelled_questions, 0)) AS cancelled_q,
                           SUM(COALESCE(attachments_picked, 0)) AS att_picked,
                           SUM(COALESCE(attachments_downloaded, 0)) AS att_downloaded
                    FROM avatar_gold_use
                    WHERE day >= %s AND day < %s
                    GROUP BY uname
                    ORDER BY uses DESC
                    LIMIT 30
                    """,
                    (week_start, week_end),
                )
                for row in cur.fetchall():
                    uname, uses, analyses, chats, cases_t, q, aq, cq, ap, ad = row
                    telemetry["usage_by_user"].append({
                        "user_name": _text(uname),
                        "uses": int(uses or 0),
                        "analyses": int(analyses or 0),
                        "chats": int(chats or 0),
                        "cases_touched": int(cases_t or 0),
                        "questions": int(q or 0),
                        "answered_questions": int(aq or 0),
                        "cancelled_questions": int(cq or 0),
                        "attachments_picked": int(ap or 0),
                        "attachments_downloaded": int(ad or 0),
                    })
            except Exception as exc:
                LOG.warning("Could not query avatar_gold_use: %s", exc)

            # 5. Activity errors / failures
            try:
                cur.execute(
                    """
                    SELECT status, COALESCE(error_code, '') AS error_code,
                           feature, agent, COUNT(*) AS cnt,
                           ROUND(AVG(latency_ms)::numeric, 0) AS avg_latency_ms
                    FROM avatar_gold_activity
                    WHERE day >= %s AND day < %s
                      AND (LOWER(COALESCE(status, '')) NOT IN ('ok', 'success', '')
                           OR NULLIF(TRIM(COALESCE(error_code, '')), '') IS NOT NULL)
                    GROUP BY status, error_code, feature, agent
                    ORDER BY cnt DESC
                    LIMIT 20
                    """,
                    (week_start, week_end),
                )
                for status, error_code, feature, agent, cnt, avg_lat in cur.fetchall():
                    telemetry["activity_errors"].append({
                        "status": _text(status),
                        "error_code": _text(error_code),
                        "feature": _text(feature),
                        "agent": _text(agent),
                        "count": int(cnt or 0),
                        "avg_latency_ms": int(avg_lat or 0),
                    })
            except Exception as exc:
                LOG.warning("Could not query avatar_gold_activity errors: %s", exc)
    finally:
        if pooled:
            dashboard.YEARLY_DB_POOL.putconn(conn, close=bool(conn.closed))
        else:
            conn.close()
    return telemetry


def build_telemetry_digest(
    payload: dict[str, Any],
    telemetry: dict[str, Any] | None = None,
    *,
    goal_pct: float = DEFAULT_FEEDBACK_GOAL_PCT,
) -> dict[str, Any]:
    """Assemble a compact, structured weekly telemetry digest for AI analysis."""
    periods = payload.get("periods") or {}
    week = periods.get("week") or {}
    month = periods.get("month") or {}
    year = periods.get("year") or {}
    tel = telemetry or {}

    week_fb_pct, week_pos, week_neg, week_sig = _feedback_pct(week)
    month_fb_pct, month_pos, month_neg, month_sig = _feedback_pct(month)
    week_useful_pct, week_useful, week_partial, week_not_useful, week_rated, week_unrated = _useful_pct(week)
    month_useful_pct, month_useful, month_partial, month_not_useful, month_rated, month_unrated = _useful_pct(month)

    engineer_gaps_week: list[dict[str, Any]] = []
    rated_negative_cases: list[dict[str, Any]] = []
    for eng in week.get("engineers") or []:
        name = _text(eng.get("engineer"))
        issues = eng.get("issues") or []
        unrated_cases: list[str] = []
        missing_reason_cases: list[str] = []
        manual_eligible_cases: list[str] = []
        non_use_codes: dict[str, int] = {}
        for issue in issues:
            ips = _text(issue.get("ips_case_number"))
            if issue.get("used_avatar"):
                rf = issue.get("result_feedback")
                if not rf:
                    if ips:
                        unrated_cases.append(ips)
                elif _text(rf.get("feedback_code")) in {"partial", "not_useful"}:
                    rated_negative_cases.append({
                        "engineer": name,
                        "ips_case_number": ips,
                        "title": _text(issue.get("title"))[:120],
                        "feedback_code": _text(rf.get("feedback_code")),
                        "failure_reason": _text(rf.get("failure_reason_label") or rf.get("failure_reason_code")),
                        "skill_area": _text(rf.get("skill_area")),
                        "note": _text(rf.get("note"))[:240],
                    })
            else:
                reason = issue.get("non_use_reason")
                code = _text((reason or {}).get("reason_code"))
                if not code:
                    if ips:
                        missing_reason_cases.append(ips)
                        manual_eligible_cases.append(ips)
                else:
                    non_use_codes[code] = non_use_codes.get(code, 0) + 1
                    if code not in dashboard.AVATAR_INELIGIBLE_REASON_CODES and ips:
                        manual_eligible_cases.append(ips)
        engineer_gaps_week.append({
            "engineer": name,
            "total_issues": int(eng.get("total_issues") or 0),
            "eligible_issues": int(eng.get("eligible_issues", eng.get("total_issues", 0)) or 0),
            "avatar_issues": int(eng.get("avatar_issues") or 0),
            "eligible_adoption_rate": float(eng.get("eligible_adoption_rate", eng.get("adoption_rate", 0)) or 0),
            "unrated_avatar_cases": unrated_cases[:10],
            "missing_non_use_reason_cases": missing_reason_cases[:10],
            "manual_eligible_cases": manual_eligible_cases[:10],
            "non_use_reasons": non_use_codes,
        })

    # Also summarize month-level unrated & missing-reason backlogs by engineer for continuity
    month_engineer_backlog: list[dict[str, Any]] = []
    for eng in month.get("engineers") or []:
        name = _text(eng.get("engineer"))
        unrated_cnt = int(eng.get("unrated_result_issues") or 0)
        missing_reason_cnt = sum(
            1 for issue in (eng.get("issues") or [])
            if not issue.get("used_avatar") and not issue.get("non_use_reason")
        )
        if unrated_cnt > 0 or missing_reason_cnt > 0:
            month_engineer_backlog.append({
                "engineer": name,
                "month_avatar_issues": int(eng.get("avatar_issues") or 0),
                "month_eligible_issues": int(eng.get("eligible_issues", eng.get("total_issues", 0)) or 0),
                "month_eligible_adoption_rate": float(eng.get("eligible_adoption_rate", eng.get("adoption_rate", 0)) or 0),
                "month_unrated_avatar_cases": unrated_cnt,
                "month_missing_non_use_reasons": missing_reason_cnt,
            })

    trend = (payload.get("trend") or [])[-4:]

    return {
        "goal_pct": goal_pct,
        "week_range": _format_period_range(week),
        "month_range": _format_period_range(month),
        "team_roster": {team: sorted(members) for team, members in TEAM_MEMBERS.items()},
        "week_summary": {
            "total_issues": int(week.get("total_issues") or 0),
            "eligible_issues": int(week.get("eligible_issues", week.get("total_issues", 0)) or 0),
            "avatar_issues": int(week.get("avatar_issues") or 0),
            "eligible_adoption_rate": float(week.get("eligible_adoption_rate", week.get("adoption_rate", 0)) or 0),
            "uses": int(week.get("uses") or 0),
            "analyses": int(week.get("analyses") or 0),
            "chats": int(week.get("chats") or 0),
            "active_users": int(week.get("active_users") or 0),
            "feedback_pct": week_fb_pct,
            "feedback_positive": week_pos,
            "feedback_negative": week_neg,
            "feedback_signals": week_sig,
            "per_ips_useful_pct": week_useful_pct,
            "per_ips_useful": week_useful,
            "per_ips_partial": week_partial,
            "per_ips_not_useful": week_not_useful,
            "per_ips_unrated": week_unrated,
            "non_use_reasons": week.get("non_use_reasons") or [],
            "technologies": week.get("technologies") or [],
        },
        "month_summary": {
            "eligible_adoption_rate": float(month.get("eligible_adoption_rate", month.get("adoption_rate", 0)) or 0),
            "avatar_issues": int(month.get("avatar_issues") or 0),
            "eligible_issues": int(month.get("eligible_issues", month.get("total_issues", 0)) or 0),
            "feedback_pct": month_fb_pct,
            "feedback_signals": month_sig,
            "per_ips_useful_pct": month_useful_pct,
            "per_ips_useful": month_useful,
            "per_ips_partial": month_partial,
            "per_ips_not_useful": month_not_useful,
            "per_ips_unrated": month_unrated,
            "team_breakdown": summarize_teams(month),
        },
        "year_summary": {
            "eligible_adoption_rate": float(year.get("eligible_adoption_rate", year.get("adoption_rate", 0)) or 0),
            "uses": int(year.get("uses") or 0),
        },
        "recent_4w_trend": trend,
        "week_engineers": engineer_gaps_week,
        "month_engineer_backlog": month_engineer_backlog,
        "week_negative_case_feedback": rated_negative_cases,
        "telemetry_feedback_insights": tel.get("feedback_insights") or [],
        "telemetry_skill_feedback": tel.get("skill_feedback") or [],
        "telemetry_handsfree_totals": tel.get("handsfree_totals") or {},
        "telemetry_handsfree_by_owner": tel.get("handsfree_by_owner") or [],
        "telemetry_usage_by_user": tel.get("usage_by_user") or [],
        "telemetry_activity_errors": tel.get("activity_errors") or [],
    }


def _call_gnai_windows_transport(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Fallback HTTPS POST via Windows PowerShell for Intel corporate TLS root."""
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.Encoding]::UTF8
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::ServerCertificateValidationCallback = {
    param($sender, $certificate, $chain, $errors)
    if (($errors -band [Net.Security.SslPolicyErrors]::RemoteCertificateNameMismatch) -ne 0) { return $false }
    if (($errors -band [Net.Security.SslPolicyErrors]::RemoteCertificateNotAvailable) -ne 0) { return $false }
    $expectedRoot = '8F119801FCA4C259089C1A81AF5C6832C8085061'
    return [bool]($chain.ChainElements | Where-Object { $_.Certificate.Thumbprint -eq $expectedRoot } | Select-Object -First 1)
}
$request = [Net.HttpWebRequest]::Create($env:GNAI_REQUEST_URL)
$request.Method = 'POST'
$request.ContentType = 'application/json'
$request.Accept = 'application/json'
$request.Headers['Authorization'] = 'Bearer ' + $env:GNAI_TOKEN
$request.Proxy = $null
$request.Timeout = 120000
$request.ReadWriteTimeout = 120000
$body = [Text.Encoding]::UTF8.GetBytes([Console]::In.ReadToEnd())
$request.ContentLength = $body.Length
$stream = $request.GetRequestStream()
try { $stream.Write($body, 0, $body.Length) } finally { $stream.Dispose() }
try {
    $response = $request.GetResponse()
    try {
        $reader = New-Object IO.StreamReader($response.GetResponseStream())
        try { [Console]::Out.Write($reader.ReadToEnd()) } finally { $reader.Dispose() }
    } finally { $response.Dispose() }
} catch [Net.WebException] {
    $errResp = $_.Exception.Response
    $statusCode = 0
    $errBody = $_.Exception.Message
    if ($errResp -ne $null) {
        try { $statusCode = [int]$errResp.StatusCode } catch {}
        try {
            $errReader = New-Object IO.StreamReader($errResp.GetResponseStream())
            try { $errBody = $errReader.ReadToEnd() } finally { $errReader.Dispose() }
        } catch {}
    }
    [Console]::Error.Write("HTTP $statusCode`: $errBody")
    exit 1
}
"""
    env = os.environ.copy()
    env["GNAI_REQUEST_URL"] = url
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=130,
        check=False,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Windows GNAI transport failed: {result.stderr.strip()[:300]}")
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Windows GNAI transport returned invalid JSON: {result.stdout[:200]}") from exc
    return parsed if isinstance(parsed, dict) else {}


def _normalize_briefing_fields(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "headline": "",
            "executive_summary": "",
            "action_items": [],
            "skill_quality_findings": [],
            "adoption_and_workflow_gaps": [],
            "bright_spots": [],
        }

    valid_priorities = {"high", "medium", "low"}
    valid_categories = {"adoption", "feedback", "skill_quality", "handsfree_review", "tooling"}
    valid_statuses = {"needs_fix", "monitor", "working_well"}

    actions: list[dict[str, str]] = []
    for item in raw.get("action_items") or []:
        if not isinstance(item, dict):
            continue
        owner = _text(item.get("owner"))
        action = _text(item.get("action"))
        if not owner or not action:
            continue
        priority = _text(item.get("priority")).casefold()
        if priority not in valid_priorities:
            priority = "medium"
        category = _text(item.get("category")).casefold()
        if category not in valid_categories:
            category = "feedback"
        actions.append({
            "owner": owner,
            "priority": priority,
            "category": category,
            "action": action,
            "evidence": _text(item.get("evidence")),
            "expected_impact": _text(item.get("expected_impact")),
        })

    priority_rank = {"high": 0, "medium": 1, "low": 2}
    actions.sort(key=lambda r: (priority_rank.get(r["priority"], 1), r["owner"].casefold()))

    skills: list[dict[str, str]] = []
    for item in raw.get("skill_quality_findings") or []:
        if not isinstance(item, dict):
            continue
        skill = _text(item.get("skill"))
        finding = _text(item.get("finding"))
        if not skill or not finding:
            continue
        status = _text(item.get("status")).casefold()
        if status not in valid_statuses:
            status = "monitor"
        skills.append({
            "skill": skill,
            "status": status,
            "finding": finding,
            "recommended_fix": _text(item.get("recommended_fix")),
        })

    gaps = [_text(x) for x in (raw.get("adoption_and_workflow_gaps") or []) if _text(x)]
    bright_spots = [_text(x) for x in (raw.get("bright_spots") or []) if _text(x)]

    return {
        "headline": _text(raw.get("headline")),
        "executive_summary": _text(raw.get("executive_summary")),
        "action_items": actions[:12],
        "skill_quality_findings": skills[:10],
        "adoption_and_workflow_gaps": gaps[:6],
        "bright_spots": bright_spots[:6],
    }


def _normalize_ai_briefing(raw: Any, *, model: str = "", ai_generated: bool = True) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "ai_generated": False,
            "model": model,
            "headline": "",
            "executive_summary": "",
            "action_items": [],
            "skill_quality_findings": [],
            "adoption_and_workflow_gaps": [],
            "bright_spots": [],
            "zh": None,
        }

    base = _normalize_briefing_fields(raw)
    zh_raw = raw.get("zh")
    zh_norm = _normalize_briefing_fields(zh_raw) if isinstance(zh_raw, dict) else None
    if zh_norm and not (zh_norm["headline"] or zh_norm["executive_summary"] or zh_norm["action_items"]):
        zh_norm = None

    return {
        "ai_generated": ai_generated,
        "model": model,
        **base,
        "zh": zh_norm,
    }


def build_fallback_briefing(digest: dict[str, Any]) -> dict[str, Any]:
    """Deterministic fallback briefing when AI is disabled or unreachable."""
    week = digest.get("week_summary") or {}
    goal_pct = float(digest.get("goal_pct") or DEFAULT_FEEDBACK_GOAL_PCT)
    actions: list[dict[str, str]] = []
    skills: list[dict[str, str]] = []
    gaps: list[str] = []
    bright_spots: list[str] = []

    # 1. Downvotes missing explanation
    unexplained_by_eng: dict[str, list[str]] = {}
    for row in digest.get("telemetry_feedback_insights") or []:
        if row.get("missing_explanation"):
            eng = _text(row.get("engineer")) or "Engineer"
            case_nbr = _text(row.get("case_nbr"))
            if case_nbr:
                unexplained_by_eng.setdefault(eng, []).append(case_nbr)
    for eng, cases in sorted(unexplained_by_eng.items()):
        unique_cases = sorted(set(cases))[:5]
        actions.append({
            "owner": eng,
            "priority": "high",
            "category": "feedback",
            "action": f"Add why_wrong / should_be notes for downvoted case(s): {', '.join(unique_cases)}.",
            "evidence": f"{len(unique_cases)} thumbs-down vote(s) recorded this week without an explanation.",
            "expected_impact": "Gives skill maintainers concrete failure details to fix skill.md accuracy.",
        })

    # 2. Skills with negative feedback
    for sk in digest.get("telemetry_skill_feedback") or []:
        down = int(sk.get("thumbs_down") or 0) + int(sk.get("rated_wrong") or 0)
        up = int(sk.get("thumbs_up") or 0) + int(sk.get("rated_helpful") or 0)
        skill_id = _text(sk.get("skill_id"))
        tech = _text(sk.get("technology"))
        if down > 0:
            skills.append({
                "skill": skill_id,
                "status": "needs_fix",
                "finding": f"{down} negative vs {up} positive signal(s) this week ({tech or 'general'}).",
                "recommended_fix": "Review downvoted cases with the reporting engineer and update skill.md rules.",
            })
            actions.append({
                "owner": f"AVATAR Skill Maintainers ({tech.upper() if tech else 'Core'})",
                "priority": "high",
                "category": "skill_quality",
                "action": f"Audit and refine skill '{skill_id}' based on this week's negative feedback.",
                "evidence": f"{down} negative signal(s) on {skill_id} this week.",
                "expected_impact": f"Improves skill precision toward the {goal_pct:.0f}% useful target.",
            })
        elif up > 0:
            skills.append({
                "skill": skill_id,
                "status": "working_well",
                "finding": f"{up} positive signal(s) with 0 negative signals this week.",
                "recommended_fix": "Keep current skill logic; use as reference pattern.",
            })

    # 3. Handsfree unseen backlog
    hf_totals = digest.get("telemetry_handsfree_totals") or {}
    if int(hf_totals.get("unseen_backlog") or 0) > 0:
        gaps.append(
            f"Handsfree generated {int(hf_totals.get('drafts') or 0)} draft(s) this week, "
            f"with {int(hf_totals.get('viewed') or 0)} viewed, {int(hf_totals.get('posted') or 0)} posted, "
            f"and {int(hf_totals.get('unseen_backlog') or 0)} still unseen."
        )
        for owner_row in (digest.get("telemetry_handsfree_by_owner") or [])[:4]:
            unseen = int(owner_row.get("unseen_backlog") or 0)
            if unseen >= 3:
                actions.append({
                    "owner": _text(owner_row.get("owner")),
                    "priority": "medium",
                    "category": "handsfree_review",
                    "action": f"Review and post or reject your {unseen} unseen Handsfree draft(s).",
                    "evidence": f"{owner_row.get('drafts', 0)} drafts generated this week; {owner_row.get('viewed', 0)} viewed, {unseen} unseen.",
                    "expected_impact": "Converts queued drafts into real edit/rejection quality signal.",
                })

    # 4. Per-engineer unrated & missing non-use reasons
    for eng in digest.get("week_engineers") or []:
        name = _text(eng.get("engineer"))
        unrated = eng.get("unrated_avatar_cases") or []
        missing_reasons = eng.get("missing_non_use_reason_cases") or []
        if unrated:
            actions.append({
                "owner": name,
                "priority": "medium",
                "category": "feedback",
                "action": f"Rate AVATAR usefulness on {len(unrated)} unrated case(s): {', '.join(unrated[:5])}.",
                "evidence": f"{len(unrated)} AVATAR-assisted IPS case(s) this week have no usefulness rating.",
                "expected_impact": "Closes blind spots in per-IPS useful rate tracking.",
            })
        if missing_reasons:
            actions.append({
                "owner": name,
                "priority": "medium",
                "category": "adoption",
                "action": f"Try AVATAR or log non-use reasons for {len(missing_reasons)} manual case(s): {', '.join(missing_reasons[:5])}.",
                "evidence": f"{len(missing_reasons)} manual IPS case(s) this week have no non-use reason recorded.",
                "expected_impact": "Reveals whether gaps are missing skills, log issues, or workflow habits.",
            })
        if int(eng.get("avatar_issues") or 0) > 0 and float(eng.get("eligible_adoption_rate") or 0) >= 80.0:
            bright_spots.append(
                f"{name} achieved {float(eng.get('eligible_adoption_rate') or 0):.0f}% eligible AVATAR adoption "
                f"({int(eng.get('avatar_issues') or 0)}/{int(eng.get('eligible_issues') or 0)} IPS cases)."
            )

    # 5. Activity errors
    for err in (digest.get("telemetry_activity_errors") or [])[:3]:
        actions.append({
            "owner": f"AVATAR Platform / Dev ({_text(err.get('agent')) or 'Core'})",
            "priority": "high",
            "category": "tooling",
            "action": f"Investigate {err.get('count', 0)} '{err.get('status')}' error(s) in {err.get('feature')}.",
            "evidence": f"Error code: '{err.get('error_code') or 'none'}', avg latency {err.get('avg_latency_ms', 0)} ms.",
            "expected_impact": "Eliminates runtime friction that pushes engineers back to manual triage.",
        })

    fb_pct = week.get("feedback_pct")
    fb_str = f"{fb_pct:.1f}%" if fb_pct is not None else "no rated signals"
    headline = (
        f"Week of {digest.get('week_range', '-')}: {float(week.get('eligible_adoption_rate') or 0):.1f}% eligible adoption, "
        f"feedback quality at {fb_str} vs {goal_pct:.0f}% goal."
    )
    summary = (
        "Deterministic telemetry summary (AI analysis unavailable or disabled). "
        "Focus this week on closing unexplained negative feedback, reviewing Handsfree draft backlogs, "
        "and rating unrated AVATAR cases so skill maintainers can target the highest-impact fixes."
    )
    zh_actions = [
        {
            "owner": item["owner"],
            "priority": item["priority"],
            "category": item["category"],
            "action": item["action"],
            "evidence": item["evidence"],
            "expected_impact": item["expected_impact"],
        }
        for item in actions
    ]
    zh_skills = [
        {
            "skill": sk["skill"],
            "status": sk["status"],
            "finding": sk["finding"],
            "recommended_fix": sk["recommended_fix"],
        }
        for sk in skills
    ]
    zh_fb_str = f"{fb_pct:.1f}%" if fb_pct is not None else "尚無評分訊號"
    zh_section = {
        "headline": (
            f"本週 ({digest.get('week_range', '-')})：合格採用率 {float(week.get('eligible_adoption_rate') or 0):.1f}%，"
            f"回饋品質 {zh_fb_str}（目標 {goal_pct:.0f}%）。"
        ),
        "executive_summary": (
            "系統規則摘要（AI 分析停用或暫時無法連線）。"
            "本週請優先補齊未填寫原因的負評、審閱積壓的 Handsfree 草稿，並為尚未評分的 AVATAR 案件完成評分，"
            "協助 Skill 維護者聚焦最高效益的修正項目。"
        ),
        "action_items": zh_actions,
        "skill_quality_findings": zh_skills,
        "adoption_and_workflow_gaps": gaps,
        "bright_spots": bright_spots,
    }
    return _normalize_ai_briefing(
        {
            "headline": headline,
            "executive_summary": summary,
            "action_items": actions,
            "skill_quality_findings": skills,
            "adoption_and_workflow_gaps": gaps,
            "bright_spots": bright_spots,
            "zh": zh_section,
        },
        model="deterministic-fallback",
        ai_generated=False,
    )


def analyze_weekly_telemetry_with_ai(
    digest: dict[str, Any],
    *,
    model: str = "",
) -> dict[str, Any]:
    """Send the weekly telemetry digest to the internal GNAI LLM for structured action analysis."""
    load_dotenv(ROOT / ".env", override=False)
    api_key = _text(os.environ.get("GNAI_TOKEN"))
    if not api_key:
        raise RuntimeError("GNAI_TOKEN is required for AI weekly briefing analysis")

    base_url = _text(os.environ.get("GNAI_URL")) or DEFAULT_GNAI_URL
    preferred = (
        _text(model)
        or _text(os.environ.get("AVATAR_WEEKLY_AI_MODEL"))
        or _text(os.environ.get("GNAI_MODEL"))
        or DEFAULT_AI_MODEL
    )
    candidate_models: list[str] = [preferred]
    for fb_model in FALLBACK_AI_MODELS:
        if fb_model not in candidate_models:
            candidate_models.append(fb_model)

    system_prompt = (
        "You are an engineering operations analyst preparing the Sunday Weekly AVATAR Usage & Quality Briefing "
        "for the Intel Wireless Customer Engineering (CE) team.\n"
        "Your job is NOT just to restate numbers — your job is to diagnose the week's telemetry and tell the team "
        "WHO needs to do WHAT next week to improve AVATAR quality toward the 80% useful goal.\n\n"
        "Rules:\n"
        "1. Base every claim strictly on the supplied JSON telemetry. Never invent case numbers, names, skills, or counts.\n"
        "2. Map short usernames (e.g. 'chenmatt', 'caizhiqi', 'bingyues') to full names using team_roster when obvious, "
        "or keep the exact identifier if uncertain.\n"
        "3. Prioritize concrete, high-leverage actions grouped by specific owners (named engineers AND/OR specific roles like "
        "'AVATAR Skill Maintainers (BT)', 'AVATAR Skill Maintainers (WiFi)', 'AVATAR Tooling / Platform Team'):\n"
        "   - Engineers who gave thumbs-down without why_wrong/should_be/note -> ask them to add a 1-sentence root cause note on those exact IPS cases.\n"
        "   - Skill maintainers -> point to exact skill_ids with thumbs-down, rated_wrong, or failure notes and state what to fix.\n"
        "   - Engineers with large Handsfree unseen_backlog -> ask them to review/post/reject queued drafts so we measure real draft quality.\n"
        "   - Engineers with unrated AVATAR-assisted cases or manual eligible cases missing non-use reasons -> ask for 1-click ratings / blocker tags.\n"
        "   - Tooling/Platform team -> flag any activity_errors, high cancelled_questions, or attachment download drops.\n"
        "4. Tone: constructive, concise, executive-ready, coaching-oriented (never scolding).\n"
        "5. Return ONLY valid JSON with these exact keys (including the Traditional Chinese 'zh' translation):\n"
        "{\n"
        '  "headline": "1 crisp sentence summarizing the main quality takeaway for the week",\n'
        '  "executive_summary": "2-3 sentences diagnosing the week\'s telemetry and the #1 lever to improve AVATAR quality",\n'
        '  "action_items": [\n'
        "    {\n"
        '      "owner": "Specific engineer name or role",\n'
        '      "priority": "high | medium | low",\n'
        '      "category": "adoption | feedback | skill_quality | handsfree_review | tooling",\n'
        '      "action": "Specific, concrete action to take next week",\n'
        '      "evidence": "Exact telemetry numbers, case numbers, or skill IDs",\n'
        '      "expected_impact": "How this directly improves AVATAR quality"\n'
        "    }\n"
        "  ],\n"
        '  "skill_quality_findings": [\n'
        "    {\n"
        '      "skill": "Skill name or domain",\n'
        '      "status": "needs_fix | monitor | working_well",\n'
        '      "finding": "What the week\'s telemetry showed",\n'
        '      "recommended_fix": "Specific skill.md or workflow change"\n'
        "    }\n"
        "  ],\n"
        '  "adoption_and_workflow_gaps": ["Short concrete gap bullet"],\n'
        '  "bright_spots": ["Short recognition bullet for engineers/skills doing well"],\n'
        '  "zh": {\n'
        '    "headline": "Natural Traditional Chinese (繁體中文) translation of headline",\n'
        '    "executive_summary": "Natural Traditional Chinese (繁體中文) translation of executive_summary",\n'
        '    "action_items": [\n'
        "      {\n"
        '        "owner": "Keep engineer names exact; translate role names into Traditional Chinese",\n'
        '        "priority": "high | medium | low",\n'
        '        "category": "adoption | feedback | skill_quality | handsfree_review | tooling",\n'
        '        "action": "Traditional Chinese translation of action (keep IPS case numbers and skill IDs exact)",\n'
        '        "evidence": "Traditional Chinese translation of evidence (keep numbers and IDs exact)",\n'
        '        "expected_impact": "Traditional Chinese translation of expected_impact"\n'
        "      }\n"
        "    ],\n"
        '    "skill_quality_findings": [\n'
        "      {\n"
        '        "skill": "Exact skill ID",\n'
        '        "status": "needs_fix | monitor | working_well",\n'
        '        "finding": "Traditional Chinese translation of finding",\n'
        '        "recommended_fix": "Traditional Chinese translation of recommended_fix"\n'
        "      }\n"
        "    ],\n"
        '    "adoption_and_workflow_gaps": ["Traditional Chinese translation of each gap bullet"],\n'
        '    "bright_spots": ["Traditional Chinese translation of each bright spot bullet"]\n'
        "  }\n"
        "}\n"
    )

    url = base_url.rstrip("/") + "/chat/completions"
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if ".intel.com" in base_url
        else urllib.request.build_opener()
    )

    def _post_chat(payload_obj: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload_obj).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        try:
            with opener.open(req, timeout=120) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            err_text = str(exc)
            if os.name != "nt" or "certificate" not in err_text.casefold():
                raise RuntimeError(f"AI briefing transport failed: {err_text}") from exc
            return _call_gnai_windows_transport(url, payload_obj)

    response_body: dict[str, Any] = {}
    chosen_model = candidate_models[0]
    last_error: Exception | None = None
    for cand_model in candidate_models:
        request_payload: dict[str, Any] = {
            "model": cand_model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(digest, ensure_ascii=True)},
            ],
        }
        for temp_attempt in range(2):
            try:
                response_body = _post_chat(request_payload)
                chosen_model = cand_model
                last_error = None
                break
            except RuntimeError as exc:
                err_msg = str(exc)
                last_error = exc
                if temp_attempt == 0 and "HTTP 400" in err_msg and "temperature" in err_msg.casefold():
                    request_payload.pop("temperature", None)
                    continue
                if "HTTP 404" in err_msg:
                    LOG.warning("Model '%s' not found on GNAI; trying next fallback model.", cand_model)
                    break
                raise
        if last_error is None:
            break

    if last_error is not None:
        raise last_error
        err_text = str(exc)
        if os.name != "nt" or "certificate" not in err_text.casefold():
            raise RuntimeError(f"AI briefing transport failed: {err_text}") from exc
        response_body = _call_gnai_windows_transport(url, request_payload)

    choices = response_body.get("choices") or []
    raw_content = _text((choices[0].get("message") or {}).get("content")) if choices else ""
    parsed = _safe_json(raw_content)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"AI briefing returned non-JSON content: {raw_content[:200]}")
    return _normalize_ai_briefing(parsed, model=chosen_model, ai_generated=True)


def build_weekly_update_message(
    payload: dict[str, Any],
    *,
    base_url: str,
    sender: str,
    to_list: list[str],
    cc_list: list[str],
    goal_pct: float = DEFAULT_FEEDBACK_GOAL_PCT,
    subject: str = "",
    telemetry: dict[str, Any] | None = None,
    ai_briefing: dict[str, Any] | None = None,
) -> EmailMessage:
    periods = payload.get("periods") or {}
    week = periods.get("week") or {}
    month = periods.get("month") or {}
    year = periods.get("year") or {}

    week_start = str(week.get("start") or date.today().isoformat())
    week_range = _format_period_range(week)
    month_range = _format_period_range(month)
    dashboard_url = f"{base_url.rstrip('/')}/index.html?view=avatar&period=month"

    briefing = ai_briefing
    if briefing is None:
        digest = build_telemetry_digest(payload, telemetry, goal_pct=goal_pct)
        briefing = build_fallback_briefing(digest)

    email_subject = subject or (
        f"Weekly AVATAR Usage & Quality Briefing (Week of {week_start}) — Action Plan to {goal_pct:.0f}% Useful"
    )

    week_fb_pct, week_pos, week_neg, week_sig = _feedback_pct(week)
    month_fb_pct, month_pos, month_neg, month_sig = _feedback_pct(month)
    year_fb_pct, year_pos, year_neg, year_sig = _feedback_pct(year)

    month_useful_pct, month_useful, month_partial, month_not_useful, month_rated, month_unrated = _useful_pct(month)
    year_useful_pct, year_useful, year_partial, year_not_useful, year_rated, year_unrated = _useful_pct(year)

    hf_totals = (telemetry or {}).get("handsfree_totals") or {}
    hf_drafts = int(hf_totals.get("drafts") or 0)
    hf_viewed = int(hf_totals.get("viewed") or 0)
    hf_posted = int(hf_totals.get("posted") or 0)
    hf_unseen = int(hf_totals.get("unseen_backlog") or 0)

    month_engineers = sorted(
        (month.get("engineers") or []),
        key=lambda r: (-float(r.get("eligible_adoption_rate", r.get("adoption_rate", 0))), -int(r.get("avatar_issues") or 0), str(r.get("engineer") or "").casefold()),
    )
    month_leaders = [r for r in month_engineers if int(r.get("avatar_issues") or 0) > 0][:8]
    week_adopters = [
        r for r in sorted(
            (week.get("engineers") or []),
            key=lambda r: (-int(r.get("avatar_issues") or 0), -float(r.get("adoption_rate") or 0), str(r.get("engineer") or "").casefold()),
        )
        if int(r.get("avatar_issues") or 0) > 0
    ]
    team_rows = summarize_teams(month)

    action_items = briefing.get("action_items") or []
    skill_findings = briefing.get("skill_quality_findings") or []
    workflow_gaps = briefing.get("adoption_and_workflow_gaps") or []
    bright_spots = briefing.get("bright_spots") or []
    headline = _text(briefing.get("headline"))
    executive_summary = _text(briefing.get("executive_summary"))
    ai_badge_label = (
        f"AI Telemetry Analysis ({briefing.get('model') or DEFAULT_AI_MODEL})"
        if briefing.get("ai_generated")
        else "Telemetry Analysis (Deterministic Fallback)"
    )

    def _pct_str(val: float | None) -> str:
        return f"{val:.1f}%" if val is not None else "—"

    # Plain-text version
    text_lines = [
        "Hi Wireless CE Team,",
        "",
        f"Here is our Sunday Weekly AVATAR Usage & Quality Briefing (Week of {week_start}, {week_range}).",
        f"[{ai_badge_label}]",
        f"Our shared Feedback Quality goal is {goal_pct:.0f}% useful.",
        "",
        f"Dashboard: {dashboard_url} (AVATAR usage tab)",
        "",
    ]
    if headline or executive_summary:
        text_lines.append("=== EXECUTIVE DIAGNOSIS ===")
        if headline:
            text_lines.append(f"Takeaway: {headline}")
        if executive_summary:
            text_lines.append(executive_summary)
        text_lines.append("")

    text_lines.append("=== WHO NEEDS TO DO WHAT THIS WEEK (ACTION PLAN) ===")
    if action_items:
        for idx, item in enumerate(action_items, 1):
            prio = str(item.get("priority") or "medium").upper()
            cat = str(item.get("category") or "feedback").replace("_", " ").title()
            text_lines.append(f"{idx}. [{prio} | {cat}] {item['owner']}: {item['action']}")
            if item.get("evidence"):
                text_lines.append(f"   Evidence: {item['evidence']}")
            if item.get("expected_impact"):
                text_lines.append(f"   Impact: {item['expected_impact']}")
    else:
        text_lines.append("- No specific action items flagged this week. Keep running AVATAR first and rating results!")
    text_lines.append("")

    if skill_findings:
        text_lines.append("=== SKILL QUALITY FINDINGS ===")
        for sk in skill_findings:
            st = str(sk.get("status") or "monitor").replace("_", " ").upper()
            text_lines.append(f"- [{st}] {sk['skill']}: {sk['finding']}")
            if sk.get("recommended_fix"):
                text_lines.append(f"  Fix: {sk['recommended_fix']}")
        text_lines.append("")

    if workflow_gaps:
        text_lines.append("=== WORKFLOW & ADOPTION GAPS ===")
        for g in workflow_gaps:
            text_lines.append(f"- {g}")
        text_lines.append("")

    if bright_spots:
        text_lines.append("=== BRIGHT SPOTS THIS WEEK ===")
        for b in bright_spots:
            text_lines.append(f"- {b}")
        text_lines.append("")

    text_lines.extend([
        f"=== THIS WEEK ({week_range}) ===",
        f"- Eligible adoption: {float(week.get('eligible_adoption_rate', week.get('adoption_rate', 0))):.1f}% "
        f"({int(week.get('avatar_issues') or 0)} / {int(week.get('eligible_issues', week.get('total_issues', 0)))} eligible IPS; {int(week.get('total_issues') or 0)} total)",
        f"- AVATAR activity: {int(week.get('uses') or 0)} uses ({int(week.get('analyses') or 0)} analyses, {int(week.get('chats') or 0)} chats) across {int(week.get('active_users') or 0)} active users",
        f"- Feedback quality (thumbs/skill ratings): {_pct_str(week_fb_pct)} ({week_pos} helpful / {week_neg} not helpful, {week_sig} signals) | Goal: {goal_pct:.0f}%",
    ])
    if hf_drafts > 0:
        text_lines.append(
            f"- Handsfree drafts: {hf_drafts} generated, {hf_viewed} viewed, {hf_posted} posted, {hf_unseen} unseen backlog"
        )
    text_lines.extend([
        "",
        f"=== THIS MONTH ({month_range}) ===",
        f"- Eligible adoption: {float(month.get('eligible_adoption_rate', month.get('adoption_rate', 0))):.1f}% "
        f"({int(month.get('avatar_issues') or 0)} / {int(month.get('eligible_issues', month.get('total_issues', 0)))} eligible IPS; {int(month.get('total_issues') or 0)} total)",
        f"- AVATAR activity: {int(month.get('uses') or 0)} uses ({int(month.get('analyses') or 0)} analyses, {int(month.get('chats') or 0)} chats) across {int(month.get('active_users') or 0)} active users",
        f"- Feedback quality (thumbs/skill ratings): {_pct_str(month_fb_pct)} ({month_pos} helpful / {month_neg} not helpful, {month_sig} signals) | Goal: {goal_pct:.0f}%",
        f"- Per-IPS useful analysis: {_pct_str(month_useful_pct)} ({month_useful} useful, {month_partial} partial, {month_not_useful} not useful, {month_unrated} unrated) | Goal: {goal_pct:.0f}%",
        "",
        "=== 2026 YTD ===",
        f"- Eligible adoption: {float(year.get('eligible_adoption_rate', year.get('adoption_rate', 0))):.1f}% "
        f"({int(year.get('avatar_issues') or 0)} / {int(year.get('eligible_issues', year.get('total_issues', 0)))} eligible IPS)",
        f"- Total AVATAR uses: {int(year.get('uses') or 0):,} across {int(year.get('active_users') or 0)} active users",
        f"- Feedback quality (thumbs/skill ratings): {_pct_str(year_fb_pct)} ({year_pos} helpful / {year_neg} not helpful, {year_sig} signals) | Goal: {goal_pct:.0f}%",
        "",
        "=== TEAM BREAKDOWN (THIS MONTH) ===",
    ])
    for trow in team_rows:
        text_lines.append(
            f"- {trow['team']}: {trow['eligible_rate']:.1f}% eligible adoption "
            f"({trow['avatar_issues']}/{trow['eligible_issues']} eligible IPS; {trow['total_issues']} total)"
        )
    if month_leaders:
        text_lines.append("")
        text_lines.append("=== TOP ADOPTERS THIS MONTH ===")
        for eng in month_leaders:
            text_lines.append(
                f"- {eng['engineer']}: {float(eng.get('eligible_adoption_rate', eng.get('adoption_rate', 0))):.1f}% "
                f"({int(eng.get('avatar_issues') or 0)}/{int(eng.get('eligible_issues', eng.get('total_issues', 0)))} eligible IPS)"
            )
    text_lines.extend([
        "",
        "Thank you for driving AVATAR adoption and quality!",
    ])

    # HTML helpers
    def _goal_badge_html(pct: float | None) -> str:
        label, bg, fg = _goal_status_text(pct, goal_pct)
        return (
            f"<span style='display:inline-block;margin-top:4px;padding:2px 7px;border-radius:3px;"
            f"background:{bg};color:{fg};font-size:11px;font-weight:700'>{html.escape(label)}</span>"
        )

    def _meter_html(pct: float | None, positive: int, negative: int) -> str:
        width = max(0.0, min(100.0, pct or 0.0))
        fill = "#138A72" if (pct is not None and pct >= goal_pct) else "#C86A2B"
        return (
            "<div style='width:100%;max-width:340px;height:12px;background:#E3E8EE;border-radius:4px;overflow:hidden;margin:4px 0'>"
            f"<div style='width:{width:.1f}%;height:12px;background:{fill}'></div>"
            "</div>"
            f"<div style='font-size:11px;color:#4F5D70'>Helpful: <strong>{positive}</strong> &middot; Not helpful: <strong>{negative}</strong> &middot; Target: <strong>{goal_pct:.0f}%</strong></div>"
        )

    def _priority_badge_html(priority: str) -> str:
        styles = {
            "high": ("#FDE2E1", "#9B1C1C", "HIGH"),
            "medium": ("#FEF3C7", "#92400E", "MED"),
            "low": ("#E0F2FE", "#075985", "LOW"),
        }
        bg, fg, label = styles.get(priority.casefold(), ("#E3E8EE", "#334155", priority.upper()))
        return (
            f"<span style='display:inline-block;padding:2px 6px;border-radius:3px;"
            f"background:{bg};color:{fg};font-size:10px;font-weight:700'>{label}</span>"
        )

    def _category_badge_html(category: str) -> str:
        label = category.replace("_", " ").title()
        return (
            f"<span style='display:inline-block;margin-left:4px;padding:2px 6px;border-radius:3px;"
            f"background:#EEF2F7;color:#334155;font-size:10px;font-weight:600'>{html.escape(label)}</span>"
        )

    def _skill_status_badge_html(status: str) -> str:
        styles = {
            "needs_fix": ("#FDE2E1", "#9B1C1C", "Needs Fix"),
            "monitor": ("#FEF3C7", "#92400E", "Monitor"),
            "working_well": ("#D6EEE8", "#0E5A47", "Working Well"),
        }
        bg, fg, label = styles.get(status.casefold(), ("#E3E8EE", "#334155", status))
        return (
            f"<span style='display:inline-block;padding:2px 7px;border-radius:3px;"
            f"background:{bg};color:{fg};font-size:11px;font-weight:700'>{html.escape(label)}</span>"
        )

    # Executive Diagnosis HTML
    diagnosis_html = ""
    if headline or executive_summary:
        diagnosis_html = (
            "<div style='margin:0 0 18px;padding:14px 16px;background:#F0F6FC;border-left:4px solid #0873B9;border-radius:4px'>"
            f"<div style='font-size:11px;font-weight:700;text-transform:uppercase;color:#0873B9;letter-spacing:0.4px'>{html.escape(ai_badge_label)}</div>"
            + (f"<div style='font-size:15px;font-weight:700;color:#152536;margin:4px 0 6px'>{html.escape(headline)}</div>" if headline else "")
            + (f"<div style='font-size:13px;color:#1E293B;line-height:1.5'>{html.escape(executive_summary)}</div>" if executive_summary else "")
            + "</div>"
        )

    # Action Plan Table HTML ("Who Needs to Do What")
    action_rows_html = "".join(
        "<tr>"
        f"<td style='padding:9px 10px;border-bottom:1px solid #D8DCE4;vertical-align:top;width:22%'>"
        f"<div style='font-weight:700;color:#152536'>{html.escape(item['owner'])}</div>"
        f"<div style='margin-top:4px'>{_priority_badge_html(item['priority'])}{_category_badge_html(item['category'])}</div>"
        "</td>"
        f"<td style='padding:9px 10px;border-bottom:1px solid #D8DCE4;vertical-align:top;width:48%;line-height:1.45'>"
        f"<div style='color:#151C27;font-weight:600'>{html.escape(item['action'])}</div>"
        + (
            f"<div style='font-size:11px;color:#0E5A47;margin-top:4px'><strong>Impact:</strong> {html.escape(item['expected_impact'])}</div>"
            if item.get("expected_impact") else ""
        )
        + "</td>"
        f"<td style='padding:9px 10px;border-bottom:1px solid #D8DCE4;vertical-align:top;width:30%;font-size:12px;color:#4F5D70;line-height:1.4'>"
        f"{html.escape(item.get('evidence') or '—')}"
        "</td>"
        "</tr>"
        for item in action_items
    ) or (
        "<tr><td colspan='3' style='padding:10px;color:#4F5D70'>No specific action items flagged this week — keep running AVATAR first and rating results!</td></tr>"
    )

    action_section_html = (
        "<h3 style='margin:0 0 8px;color:#152536;font-size:16px'>Who Needs to Do What This Week</h3>"
        "<table style='width:100%;border-collapse:collapse;margin-bottom:18px;border:1px solid #D5DCE4'>"
        "<thead><tr style='background:#152536;color:#FAF9F3'>"
        "<th style='text-align:left;padding:8px 10px'>Owner &amp; Priority</th>"
        "<th style='text-align:left;padding:8px 10px'>Concrete Action to Improve Quality</th>"
        "<th style='text-align:left;padding:8px 10px'>Weekly Telemetry Evidence</th>"
        "</tr></thead>"
        f"<tbody>{action_rows_html}</tbody></table>"
    )

    # Skill Quality Findings HTML
    skill_section_html = ""
    if skill_findings:
        skill_rows_html = "".join(
            "<tr>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-weight:700;color:#152536'>{html.escape(sk['skill'])}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'>{_skill_status_badge_html(sk['status'])}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-size:12px;color:#1E293B'>{html.escape(sk['finding'])}</td>"
            f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-size:12px;color:#334155'>{html.escape(sk.get('recommended_fix') or '—')}</td>"
            "</tr>"
            for sk in skill_findings
        )
        skill_section_html = (
            "<h3 style='margin:16px 0 8px;color:#152536;font-size:15px'>Skill Quality Findings</h3>"
            "<table style='width:100%;border-collapse:collapse;margin-bottom:16px;border:1px solid #D5DCE4'>"
            "<thead><tr style='background:#233952;color:#FAF9F3'>"
            "<th style='text-align:left;padding:7px 10px'>Skill / Domain</th>"
            "<th style='text-align:left;padding:7px 10px'>Status</th>"
            "<th style='text-align:left;padding:7px 10px'>Weekly Signal</th>"
            "<th style='text-align:left;padding:7px 10px'>Recommended Fix</th>"
            "</tr></thead>"
            f"<tbody>{skill_rows_html}</tbody></table>"
        )

    # Gaps & Bright Spots HTML
    gaps_bright_html = ""
    if workflow_gaps or bright_spots:
        gaps_li = "".join(f"<li style='margin-bottom:4px'>{html.escape(g)}</li>" for g in workflow_gaps) or "<li>None flagged this week.</li>"
        bright_li = "".join(f"<li style='margin-bottom:4px'>{html.escape(b)}</li>" for b in bright_spots) or "<li>Keep sharing wins and rating cases!</li>"
        gaps_bright_html = (
            "<table style='width:100%;border-collapse:collapse;margin-bottom:16px'><tr>"
            "<td style='width:50%;vertical-align:top;padding:12px 14px;background:#FFF8F1;border:1px solid #F3D5B5'>"
            "<div style='font-size:13px;font-weight:700;color:#9A470A;margin-bottom:6px'>Workflow &amp; Adoption Gaps</div>"
            f"<ul style='margin:0;padding-left:18px;font-size:12px;color:#334155;line-height:1.5'>{gaps_li}</ul>"
            "</td>"
            "<td style='width:50%;vertical-align:top;padding:12px 14px;background:#ECF9F5;border:1px solid #B7E4D8'>"
            "<div style='font-size:13px;font-weight:700;color:#0E5A47;margin-bottom:6px'>Bright Spots This Week</div>"
            f"<ul style='margin:0;padding-left:18px;font-size:12px;color:#1E293B;line-height:1.5'>{bright_li}</ul>"
            "</td>"
            "</tr></table>"
        )

    kpi_cards = [
        (
            "This Week Adoption",
            f"{float(week.get('eligible_adoption_rate', week.get('adoption_rate', 0))):.1f}%",
            f"{int(week.get('avatar_issues') or 0)} / {int(week.get('eligible_issues', week.get('total_issues', 0)))} eligible IPS",
            f"{int(week.get('uses') or 0)} uses &middot; {int(week.get('active_users') or 0)} active users",
        ),
        (
            "This Month Adoption",
            f"{float(month.get('eligible_adoption_rate', month.get('adoption_rate', 0))):.1f}%",
            f"{int(month.get('avatar_issues') or 0)} / {int(month.get('eligible_issues', month.get('total_issues', 0)))} eligible IPS",
            f"{int(month.get('uses') or 0)} uses &middot; {int(month.get('active_users') or 0)} active users",
        ),
        (
            "Feedback Quality (Month)",
            _pct_str(month_fb_pct),
            f"{month_pos} helpful / {month_sig} rated signals",
            _goal_badge_html(month_fb_pct),
        ),
        (
            "Per-IPS Useful (Month)",
            _pct_str(month_useful_pct),
            f"{month_useful} useful &middot; {month_partial} partial &middot; {month_not_useful} not useful ({month_unrated} unrated)",
            _goal_badge_html(month_useful_pct),
        ),
    ]
    kpi_cells_html = "".join(
        "<td style='width:25%;padding:12px 14px;border:1px solid #D5DCE4;background:#FFFFFF;vertical-align:top'>"
        f"<div style='font-size:11px;font-weight:700;text-transform:uppercase;color:#4F5D70'>{html.escape(title)}</div>"
        f"<div style='font-size:24px;font-weight:700;color:#152536;margin:4px 0'>{html.escape(value)}</div>"
        f"<div style='font-size:11px;color:#4F5D70;line-height:1.4'>{sub}</div>"
        f"<div style='font-size:11px;color:#152536;margin-top:4px'>{extra}</div>"
        "</td>"
        for title, value, sub, extra in kpi_cards
    )

    handsfree_strip_html = ""
    if hf_drafts > 0:
        handsfree_strip_html = (
            "<p style='margin:0 0 12px;padding:9px 12px;background:#F8FAFC;border:1px solid #D5DCE4;font-size:12px;color:#1E293B'>"
            f"<strong>Handsfree Weekly Funnel:</strong> {hf_drafts} drafts generated &middot; "
            f"{hf_viewed} viewed &middot; {hf_posted} posted &middot; "
            f"<strong style='color:#9A470A'>{hf_unseen} unseen backlog</strong>"
            "</p>"
        )

    team_rows_html = "".join(
        "<tr>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-weight:700'>{html.escape(r['team'])}</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;text-align:right'>{r['avatar_issues']} / {r['eligible_issues']}</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;text-align:right'>{r['total_issues']}</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;text-align:right;font-weight:700;color:#136A58'>{r['eligible_rate']:.1f}%</td>"
        "</tr>"
        for r in team_rows
    )

    leaders_rows_html = "".join(
        "<tr>"
        f"<td style='padding:7px 10px;border-bottom:1px solid #D8DCE4;font-weight:600'>{html.escape(str(eng.get('engineer') or ''))}</td>"
        f"<td style='padding:7px 10px;border-bottom:1px solid #D8DCE4;text-align:right'>{int(eng.get('avatar_issues') or 0)} / {int(eng.get('eligible_issues', eng.get('total_issues', 0)))}</td>"
        f"<td style='padding:7px 10px;border-bottom:1px solid #D8DCE4;text-align:right;font-weight:700;color:#136A58'>{float(eng.get('eligible_adoption_rate', eng.get('adoption_rate', 0))):.1f}%</td>"
        "</tr>"
        for eng in month_leaders
    ) or "<tr><td colspan='3' style='padding:8px 10px;color:#4F5D70'>No AVATAR-covered IPS cases recorded yet this month.</td></tr>"

    week_shoutout_html = ""
    if week_adopters:
        names = ", ".join(
            f"<strong>{html.escape(str(e['engineer']))}</strong> ({int(e['avatar_issues'])}/{int(e['total_issues'])})"
            for e in week_adopters
        )
        week_shoutout_html = (
            "<p style='margin:10px 0 0;padding:10px 12px;background:#E5F6F0;border-left:3px solid #138A72;color:#12493D;font-size:12px'>"
            f"<strong>This week's AVATAR adopters:</strong> {names} — thank you for leading the way!"
            "</p>"
        )

    body_html = (
        "<html><body style='font-family:Segoe UI,Arial,sans-serif;font-size:13px;color:#151C27;background:#F7F9FB;margin:0;padding:18px'>"
        "<div style='max-width:860px;margin:0 auto;background:#FFFFFF;border:1px solid #D5DCE4;border-radius:6px;overflow:hidden'>"
        "<div style='background:#152536;color:#FAF9F3;padding:18px 22px'>"
        "<h2 style='margin:0;font-size:19px'>Sunday Weekly AVATAR Usage &amp; Quality Briefing</h2>"
        f"<p style='margin:5px 0 0;font-size:12px;color:#D0DCE8'>Week of {html.escape(week_start)} ({html.escape(week_range)}) &middot; Feedback Quality Goal: <strong>{goal_pct:.0f}% Useful</strong></p>"
        "</div>"
        "<div style='padding:18px 22px'>"
        "<p style='margin:0 0 12px;line-height:1.5'>Hi Wireless CE Team,</p>"
        "<p style='margin:0 0 14px;line-height:1.5'>Every Sunday we analyze the week's AVATAR telemetry with AI to highlight not just where our metrics stand, "
        f"but <strong>who needs to do what next week</strong> so we continuously improve AVATAR quality toward our <strong>{goal_pct:.0f}% useful</strong> goal.</p>"
        f"{diagnosis_html}"
        f"{action_section_html}"
        f"{skill_section_html}"
        f"{gaps_bright_html}"
        f"<p style='margin:0 0 14px'><a href='{html.escape(dashboard_url)}' style='display:inline-block;padding:9px 16px;border-radius:5px;background:#0873B9;color:#FFFFFF;font-weight:700;text-decoration:none'>Open AVATAR Usage Dashboard</a><br><span style='font-size:12px;color:#4F5D70'>Opens the engineer list: click your name, then <strong>Rate result</strong> or <strong>Why not used?</strong></span></p>"
        "<h3 style='margin:16px 0 8px;color:#152536;font-size:15px'>Supporting Weekly &amp; Monthly Metrics</h3>"
        "<table style='width:100%;border-collapse:collapse;margin-bottom:12px'><tr>"
        f"{kpi_cells_html}"
        "</tr></table>"
        f"{handsfree_strip_html}"
        f"{week_shoutout_html}"
        "<h3 style='margin:20px 0 8px;color:#152536;font-size:15px'>Feedback Quality vs. Goal (Target: "
        f"{goal_pct:.0f}% Useful)</h3>"
        "<table style='width:100%;border-collapse:collapse;margin-bottom:14px'>"
        "<thead><tr style='background:#152536;color:#FAF9F3'>"
        "<th style='text-align:left;padding:8px 10px'>Period</th>"
        "<th style='text-align:left;padding:8px 10px'>Thumbs / Skill Ratings</th>"
        "<th style='text-align:left;padding:8px 10px'>Status vs. Goal</th>"
        "</tr></thead><tbody>"
        "<tr>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-weight:600'>This Week<br><span style='font-size:11px;color:#4F5D70'>{html.escape(week_range)}</span></td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'><strong>{_pct_str(week_fb_pct)}</strong>{_meter_html(week_fb_pct, week_pos, week_neg)}</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'>{_goal_badge_html(week_fb_pct)}</td>"
        "</tr>"
        "<tr>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-weight:600'>This Month<br><span style='font-size:11px;color:#4F5D70'>{html.escape(month_range)}</span></td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'><strong>{_pct_str(month_fb_pct)}</strong>{_meter_html(month_fb_pct, month_pos, month_neg)}</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'>{_goal_badge_html(month_fb_pct)}</td>"
        "</tr>"
        "<tr>"
        "<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4;font-weight:600'>2026 YTD</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'><strong>{_pct_str(year_fb_pct)}</strong>{_meter_html(year_fb_pct, year_pos, year_neg)}</td>"
        f"<td style='padding:8px 10px;border-bottom:1px solid #D8DCE4'>{_goal_badge_html(year_fb_pct)}</td>"
        "</tr>"
        "</tbody></table>"
        "<table style='width:100%;border-collapse:collapse'><tr>"
        "<td style='width:48%;vertical-align:top;padding-right:10px'>"
        "<h3 style='margin:14px 0 8px;color:#152536;font-size:15px'>Team Breakdown (This Month)</h3>"
        "<table style='width:100%;border-collapse:collapse'>"
        "<thead><tr style='background:#152536;color:#FAF9F3'>"
        "<th style='text-align:left;padding:7px 10px'>Team</th>"
        "<th style='text-align:right;padding:7px 10px'>AVATAR / Elig.</th>"
        "<th style='text-align:right;padding:7px 10px'>Total IPS</th>"
        "<th style='text-align:right;padding:7px 10px'>Adoption</th>"
        "</tr></thead>"
        f"<tbody>{team_rows_html}</tbody></table>"
        "</td>"
        "<td style='width:52%;vertical-align:top;padding-left:10px'>"
        "<h3 style='margin:14px 0 8px;color:#152536;font-size:15px'>Top Adopters (This Month)</h3>"
        "<table style='width:100%;border-collapse:collapse'>"
        "<thead><tr style='background:#136A58;color:#FAF9F3'>"
        "<th style='text-align:left;padding:7px 10px'>Engineer</th>"
        "<th style='text-align:right;padding:7px 10px'>AVATAR / Elig.</th>"
        "<th style='text-align:right;padding:7px 10px'>Adoption</th>"
        "</tr></thead>"
        f"<tbody>{leaders_rows_html}</tbody></table>"
        "</td>"
        "</tr></table>"
        "<p style='margin:16px 0 0;font-size:12px;color:#4F5D70'>You can review full details anytime on the <a href='"
        f"{html.escape(dashboard_url)}' style='color:#0873B9;font-weight:700'>AVATAR Usage Dashboard</a>. Thank you for helping make AVATAR better every week!</p>"
        "</div></div></body></html>"
    )

    message = EmailMessage()
    message["Subject"] = email_subject
    message["From"] = sender
    message["To"] = ", ".join(to_list)
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    message.set_content("\n".join(text_lines))
    message.add_alternative(body_html, subtype="html")
    return message


def _format_short_duration(start_d: date, end_inclusive: date) -> str:
    return f"{start_d.month}/{start_d.day} to {end_inclusive.month}/{end_inclusive.day}"


def save_latest_weekly_briefing(
    briefing: dict[str, Any],
    *,
    week_start: date,
    week_end_exclusive: date,
    goal_pct: float = DEFAULT_FEEDBACK_GOAL_PCT,
    digest: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Persist only the latest weekly AVATAR briefing JSON for the dashboard tab."""
    end_inclusive = week_end_exclusive - timedelta(days=1) if week_end_exclusive > week_start else week_start
    record: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "week_start": week_start.isoformat(),
        "week_end": end_inclusive.isoformat(),
        "duration_label": _format_short_duration(week_start, end_inclusive),
        "goal_pct": float(goal_pct),
        "ai_generated": bool(briefing.get("ai_generated")),
        "model": _text(briefing.get("model")),
        "headline": _text(briefing.get("headline")),
        "executive_summary": _text(briefing.get("executive_summary")),
        "action_items": list(briefing.get("action_items") or []),
        "skill_quality_findings": list(briefing.get("skill_quality_findings") or []),
        "adoption_and_workflow_gaps": list(briefing.get("adoption_and_workflow_gaps") or []),
        "bright_spots": list(briefing.get("bright_spots") or []),
        "zh": briefing.get("zh") if isinstance(briefing.get("zh"), dict) else None,
        "week_summary": (digest or {}).get("week_summary") or {},
        "handsfree_totals": (telemetry or {}).get("handsfree_totals") or {},
    }
    target = output_path or dashboard.AVATAR_WEEKLY_BRIEFING_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, target)
    LOG.info("Saved latest weekly AVATAR briefing (%s) to %s", record["duration_label"], target)
    return record


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipients", default=str(ROOT / "recipients.json"), help="JSON file with 'to' and 'cc' lists.")
    parser.add_argument("--base-url", default=os.environ.get("AVATAR_DASHBOARD_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--goal-pct", type=float, default=DEFAULT_FEEDBACK_GOAL_PCT, help="Feedback quality useful target percentage.")
    parser.add_argument("--subject", default="", help="Optional custom email subject.")
    parser.add_argument("--to-override", default="", help="Send only to this address instead of recipients.json (testing).")
    parser.add_argument("--ai-model", default="", help="Override LLM model for weekly telemetry analysis.")
    parser.add_argument("--no-ai", action="store_true", help="Skip AI analysis and use deterministic fallback briefing.")
    parser.add_argument("--save-only", action="store_true", help="Generate and save the latest dashboard report without sending email.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plain-text email without sending.")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO), format="%(asctime)s [%(levelname)s] %(message)s")

    skip_email = args.dry_run or args.save_only
    try:
        smtp_settings = load_smtp_settings()
        if not skip_email:
            require_sending_settings(smtp_settings)
    except ValueError as exc:
        LOG.error("SMTP configuration error: %s", exc)
        return 1
    sender = smtp_settings["SMTP_FROM"]

    to_list, cc_list = load_recipients(Path(args.recipients))
    if args.to_override:
        to_list = [addr.strip() for addr in args.to_override.split(",") if "@" in addr]
        cc_list = []
    if not to_list and not args.save_only:
        LOG.error("No valid recipients found.")
        return 1

    payload = dashboard._load_avatar_usage()
    week_period = (payload.get("periods") or {}).get("week") or {}
    week_start, week_end = _period_bounds(week_period)

    telemetry = load_weekly_telemetry(week_start, week_end)
    digest = build_telemetry_digest(payload, telemetry, goal_pct=args.goal_pct)

    if args.no_ai:
        LOG.info("AI analysis skipped via --no-ai; using deterministic briefing.")
        ai_briefing = build_fallback_briefing(digest)
    else:
        try:
            LOG.info("Running AI analysis on weekly AVATAR telemetry (%s to %s)...", week_start, week_end - timedelta(days=1))
            ai_briefing = analyze_weekly_telemetry_with_ai(digest, model=args.ai_model)
            LOG.info(
                "AI briefing ready (%s): %d action item(s), %d skill finding(s).",
                ai_briefing.get("model"),
                len(ai_briefing.get("action_items") or []),
                len(ai_briefing.get("skill_quality_findings") or []),
            )
        except Exception as exc:
            LOG.warning("AI analysis failed (%s); falling back to deterministic briefing.", exc)
            ai_briefing = build_fallback_briefing(digest)

    if not args.dry_run:
        save_latest_weekly_briefing(
            ai_briefing,
            week_start=week_start,
            week_end_exclusive=week_end,
            goal_pct=args.goal_pct,
            digest=digest,
            telemetry=telemetry,
        )

    if args.save_only:
        LOG.info("Saved latest weekly briefing for dashboard; skipping email (--save-only).")
        return 0

    message = build_weekly_update_message(
        payload,
        base_url=args.base_url,
        sender=sender or "dry-run@localhost",
        to_list=to_list,
        cc_list=cc_list,
        goal_pct=args.goal_pct,
        subject=args.subject,
        telemetry=telemetry,
        ai_briefing=ai_briefing,
    )

    if args.dry_run:
        print(f"Subject: {message['Subject']}")
        print(f"To: {message['To']}")
        if message["Cc"]:
            print(f"Cc: {message['Cc']}")
        print("-" * 72)
        print(message.get_body(("plain",)).get_content())
        LOG.info("Dry run complete; no email sent.")
        return 0

    try:
        failures = send_messages([message], smtp_settings)
    except (OSError, smtplib.SMTPException) as exc:
        LOG.error("SMTP send failed: %s", exc)
        return 1
    if failures:
        LOG.error("Weekly AVATAR briefing failed to send.")
        return 2
    LOG.info("Sent weekly AVATAR briefing to %d recipient(s).", len(to_list))
    return 0


if __name__ == "__main__":
    sys.exit(main())
