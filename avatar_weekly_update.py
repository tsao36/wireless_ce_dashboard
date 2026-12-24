"""Send a weekly AVATAR usage status update to the team to drive adoption and 80% useful feedback quality."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import smtplib
import sys
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import loading_dashboard as dashboard
from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("avatar_weekly_update")
DEFAULT_BASE_URL = "https://wireless-ce-dashboard.intel.com"
DEFAULT_FEEDBACK_GOAL_PCT = 80.0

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


def build_weekly_update_message(
    payload: dict[str, Any],
    *,
    base_url: str,
    sender: str,
    to_list: list[str],
    cc_list: list[str],
    goal_pct: float = DEFAULT_FEEDBACK_GOAL_PCT,
    subject: str = "",
) -> EmailMessage:
    periods = payload.get("periods") or {}
    week = periods.get("week") or {}
    month = periods.get("month") or {}
    year = periods.get("year") or {}

    week_start = str(week.get("start") or date.today().isoformat())
    week_range = _format_period_range(week)
    month_range = _format_period_range(month)
    dashboard_url = f"{base_url.rstrip('/')}/index.html"

    email_subject = subject or (
        f"Weekly AVATAR Usage Update (Week of {week_start}) — Feedback Quality Goal: {goal_pct:.0f}% Useful"
    )

    week_fb_pct, week_pos, week_neg, week_sig = _feedback_pct(week)
    month_fb_pct, month_pos, month_neg, month_sig = _feedback_pct(month)
    year_fb_pct, year_pos, year_neg, year_sig = _feedback_pct(year)

    month_useful_pct, month_useful, month_partial, month_not_useful, month_rated, month_unrated = _useful_pct(month)
    year_useful_pct, year_useful, year_partial, year_not_useful, year_rated, year_unrated = _useful_pct(year)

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

    def _pct_str(val: float | None) -> str:
        return f"{val:.1f}%" if val is not None else "—"

    # Plain-text version
    text_lines = [
        "Hi Wireless CE Team,",
        "",
        f"Here is our weekly AVATAR Usage & Feedback Quality status update (Week of {week_start}).",
        "We are tracking AVATAR adoption and feedback quality every week so we can triage faster and continuously improve AVATAR skills together.",
        f"Our shared Feedback Quality goal is {goal_pct:.0f}% useful.",
        "",
        f"Dashboard: {dashboard_url} (AVATAR usage tab)",
        "",
        f"=== THIS WEEK ({week_range}) ===",
        f"- Eligible adoption: {float(week.get('eligible_adoption_rate', week.get('adoption_rate', 0))):.1f}% "
        f"({int(week.get('avatar_issues') or 0)} / {int(week.get('eligible_issues', week.get('total_issues', 0)))} eligible IPS; {int(week.get('total_issues') or 0)} total)",
        f"- AVATAR activity: {int(week.get('uses') or 0)} uses ({int(week.get('analyses') or 0)} analyses, {int(week.get('chats') or 0)} chats) across {int(week.get('active_users') or 0)} active users",
        f"- Feedback quality (thumbs/skill ratings): {_pct_str(week_fb_pct)} ({week_pos} helpful / {week_neg} not helpful, {week_sig} signals) | Goal: {goal_pct:.0f}%",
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
    ]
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
        "=== HOW TO HELP US HIT 80% USEFUL ===",
        "1. Try AVATAR first on every eligible IPS issue with debug logs.",
        "2. Rate every AVATAR analysis (Useful / Partially useful / Not useful) — it takes one click from the dashboard or reminder email.",
        "3. When AVATAR misses something, tell us which skill or evidence was missing so we can improve skill.md and reach our 80% useful goal.",
        "",
        "Thank you for driving AVATAR adoption and quality!",
    ])

    # HTML version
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
        "<div style='max-width:820px;margin:0 auto;background:#FFFFFF;border:1px solid #D5DCE4;border-radius:6px;overflow:hidden'>"
        "<div style='background:#152536;color:#FAF9F3;padding:18px 22px'>"
        "<h2 style='margin:0;font-size:19px'>Weekly AVATAR Usage &amp; Feedback Quality Update</h2>"
        f"<p style='margin:5px 0 0;font-size:12px;color:#D0DCE8'>Week of {html.escape(week_start)} ({html.escape(week_range)}) &middot; Feedback Quality Goal: <strong>{goal_pct:.0f}% Useful</strong></p>"
        "</div>"
        "<div style='padding:18px 22px'>"
        "<p style='margin:0 0 12px;line-height:1.5'>Hi Wireless CE Team,</p>"
        "<p style='margin:0 0 14px;line-height:1.5'>We are tracking <strong>AVATAR adoption</strong> and <strong>feedback quality</strong> every week to help everyone triage IPS cases faster and continuously improve AVATAR's accuracy. "
        f"Our shared quality target is <strong>{goal_pct:.0f}% useful</strong> — every rating and short note you submit directly guides our next <code>skill.md</code> and prompt improvements.</p>"
        f"<p style='margin:0 0 16px'><a href='{html.escape(dashboard_url)}' style='display:inline-block;padding:9px 16px;border-radius:5px;background:#0873B9;color:#FFFFFF;font-weight:700;text-decoration:none'>Open AVATAR Usage Dashboard</a></p>"
        "<table style='width:100%;border-collapse:collapse;margin-bottom:14px'><tr>"
        f"{kpi_cells_html}"
        "</tr></table>"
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
        "<div style='margin-top:20px;padding:14px 16px;background:#F0F4F8;border:1px solid #CFD9E3;border-radius:5px'>"
        f"<h3 style='margin:0 0 8px;color:#152536;font-size:14px'>How we can reach our {goal_pct:.0f}% Useful Goal together</h3>"
        "<ol style='margin:0;padding-left:18px;line-height:1.6;color:#1E293B'>"
        "<li><strong>Run AVATAR first</strong> on every eligible IPS issue with debug logs — and use the WiFi / BT / Software filter on the dashboard to see your team's progress.</li>"
        "<li><strong>Rate the result</strong> (<em>Useful</em>, <em>Partially useful</em>, or <em>Not useful</em>) so we have accurate quality tracking per IPS case.</li>"
        "<li><strong>Give specific feedback</strong> when an analysis falls short (missing <code>skill.md</code>, missed log evidence, or inaccurate rule) — concrete notes are the fastest way to make AVATAR genuinely useful for everyone.</li>"
        "</ol>"
        "</div>"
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipients", default=str(ROOT / "recipients.json"), help="JSON file with 'to' and 'cc' lists.")
    parser.add_argument("--base-url", default=os.environ.get("AVATAR_DASHBOARD_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--goal-pct", type=float, default=DEFAULT_FEEDBACK_GOAL_PCT, help="Feedback quality useful target percentage.")
    parser.add_argument("--subject", default="", help="Optional custom email subject.")
    parser.add_argument("--to-override", default="", help="Send only to this address instead of recipients.json (testing).")
    parser.add_argument("--dry-run", action="store_true", help="Print the plain-text email without sending.")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO), format="%(asctime)s [%(levelname)s] %(message)s")

    try:
        smtp_settings = load_smtp_settings()
        if not args.dry_run:
            require_sending_settings(smtp_settings)
    except ValueError as exc:
        LOG.error("SMTP configuration error: %s", exc)
        return 1
    sender = smtp_settings["SMTP_FROM"]

    to_list, cc_list = load_recipients(Path(args.recipients))
    if args.to_override:
        to_list = [addr.strip() for addr in args.to_override.split(",") if "@" in addr]
        cc_list = []
    if not to_list:
        LOG.error("No valid recipients found.")
        return 1

    payload = dashboard._load_avatar_usage()
    message = build_weekly_update_message(
        payload,
        base_url=args.base_url,
        sender=sender or "dry-run@localhost",
        to_list=to_list,
        cc_list=cc_list,
        goal_pct=args.goal_pct,
        subject=args.subject,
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
        LOG.error("Weekly AVATAR update failed to send.")
        return 2
    LOG.info("Sent weekly AVATAR usage update to %d recipient(s).", len(to_list))
    return 0


if __name__ == "__main__":
    sys.exit(main())
