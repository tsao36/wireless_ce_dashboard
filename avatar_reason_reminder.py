"""Email each engineer every 2 days with IPS issues missing a non-use reason or AVATAR usefulness rating, with direct 1-click feedback buttons."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlencode

import loading_dashboard as dashboard
from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("avatar_reason_reminder")
DEFAULT_BASE_URL = "https://wireless-ce-dashboard.intel.com"

EMAIL_BUTTON_LABELS = {
    "missing_skill": "No matching skill.md",
    "skill_inaccurate": "skill.md inaccurate",
    "auto_apply_failed": "Auto-trigger failed",
    "insufficient_debug_data": "Waiting on logs",
    "unsupported_log_format": "Unsupported log format",
    "simple_or_known_issue": "Known / trivial issue",
    "non_technical_or_admin": "Non-technical / admin",
    "forgot_or_habit": "Forgot / manual habit",
    "tool_access_or_slow": "AVATAR slow / unavailable",
    "other": "Other / Add note",
}

EMAIL_FAILURE_REASON_LABELS = (
    ("missing_skill", "Missing skill.md"),
    ("inaccurate_skill", "Inaccurate skill.md"),
    ("missed_log_evidence", "Missed log evidence"),
    ("log_parse_failure", "Log parse fail"),
    ("wrong_root_cause", "Wrong root cause"),
    ("too_generic", "Too generic"),
)


def pending_non_use_issues_by_engineer(payload: dict, period: str = "month") -> dict[str, list[dict]]:
    period_data = (payload.get("periods") or {}).get(period) or {}
    pending: dict[str, list[dict]] = {}
    for row in period_data.get("engineers") or []:
        engineer = str(row.get("engineer") or "").strip()
        if not engineer:
            continue
        missing = [
            {
                "ips_case_number": str(issue.get("ips_case_number") or ""),
                "created": str(issue.get("created") or ""),
                "title": str(issue.get("title") or ""),
                "url": str(issue.get("url") or ""),
            }
            for issue in (row.get("issues") or [])
            if not issue.get("used_avatar") and not issue.get("non_use_reason")
        ]
        if missing:
            missing.sort(key=lambda item: (item["created"], item["ips_case_number"]), reverse=True)
            pending[engineer] = missing
    return pending


def pending_result_feedback_issues_by_engineer(payload: dict, period: str = "month") -> dict[str, list[dict]]:
    period_data = (payload.get("periods") or {}).get(period) or {}
    pending: dict[str, list[dict]] = {}
    for row in period_data.get("engineers") or []:
        engineer = str(row.get("engineer") or "").strip()
        if not engineer:
            continue
        missing = [
            {
                "ips_case_number": str(issue.get("ips_case_number") or ""),
                "created": str(issue.get("created") or ""),
                "title": str(issue.get("title") or ""),
                "url": str(issue.get("url") or ""),
                "technology": str(issue.get("avatar_technology") or ""),
                "use_kind": str(issue.get("avatar_use_kind") or ""),
            }
            for issue in (row.get("issues") or [])
            if issue.get("used_avatar") and not issue.get("result_feedback")
        ]
        if missing:
            missing.sort(key=lambda item: (item["created"], item["ips_case_number"]), reverse=True)
            pending[engineer] = missing
    return pending


def load_email_map(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        str(name).strip().casefold(): str(email).strip()
        for name, email in (data.get("reporter_email_map") or {}).items()
        if "@" in str(email)
    }


def resolve_engineer_email(engineer: str, email_map: dict[str, str]) -> str:
    key = engineer.strip().casefold()
    if key in email_map:
        return email_map[key]
    # Handle Intel contractor names like "Jackx Lee" -> "Jack Lee".
    normalized = re.sub(r"^([a-z0-9-]+)x\s+", r"\1 ", key)
    return email_map.get(normalized, "")


def build_message(
    engineer: str,
    issues: list[dict],
    *,
    base_url: str,
    sender: str,
    recipient: str,
    cc: list[str],
    subject: str,
    max_issues: int,
    period: str,
    unrated_used_issues: list[dict] | None = None,
) -> EmailMessage:
    clean_base = base_url.rstrip("/")
    submit_url = f"{clean_base}/api/avatar-non-use-reason-submit"
    result_submit_url = f"{clean_base}/api/avatar-result-feedback-submit"
    dashboard_url = f"{clean_base}/index.html?{urlencode({'view': 'avatar', 'period': period, 'engineer': engineer})}"
    shown = issues[:max_issues]
    hidden = len(issues) - len(shown)
    used_list = list(unrated_used_issues or [])
    shown_used = used_list[:max_issues]
    hidden_used = len(used_list) - len(shown_used)
    count = f"{len(issues)} IPS issue{'s' if len(issues) != 1 else ''}"
    used_count = f"{len(used_list)} AVATAR-used IPS issue{'s' if len(used_list) != 1 else ''}"

    summary_parts: list[str] = []
    if issues:
        summary_parts.append(f"{count} without AVATAR activity and no non-use reason recorded yet")
    if used_list:
        summary_parts.append(f"{used_count} awaiting your usefulness rating")

    text_lines = [
        f"Hi {engineer},",
        "",
        f"AVATAR feedback reminder (every 2 days): in this {period} you have {' and '.join(summary_parts)}.",
        "Click any link below to submit your feedback directly — no need to open the dashboard.",
        f"Or open your pending feedback list in the dashboard (opens straight to your highlighted issues): {dashboard_url}",
        "",
    ]
    if shown:
        text_lines.append("Non-AVATAR issues missing a reason:")
        for issue in shown:
            fallback_qs = urlencode({
                "ips_case_number": issue["ips_case_number"],
                "engineer": engineer,
                "issue_created": issue["created"],
                "issue_title": issue["title"][:200],
            })
            text_lines.append(
                f"- IPS {issue['ips_case_number']} ({issue['created']}): {issue['title']}\n"
                f"  Select reason: {submit_url}?{fallback_qs}"
            )
        if hidden:
            text_lines.append(f"...and {hidden} more on the AVATAR Usage dashboard.")
        text_lines.append("")
    if shown_used:
        text_lines.append("AVATAR-used issues awaiting usefulness feedback:")
        for issue in shown_used:
            base_qs = urlencode({
                "ips_case_number": issue["ips_case_number"],
                "engineer": engineer,
                "issue_created": issue["created"],
                "issue_title": issue["title"][:200],
                "issue_url": issue.get("url", ""),
                "technology": issue.get("technology", ""),
                "use_kind": issue.get("use_kind", ""),
            })
            text_lines.append(
                f"- IPS {issue['ips_case_number']} ({issue['created']}): {issue['title']}\n"
                f"  Useful (1-click): {result_submit_url}?{base_qs}&feedback_code=useful\n"
                f"  Partially useful / Not useful: {result_submit_url}?{base_qs}"
            )
        if hidden_used:
            text_lines.append(f"...and {hidden_used} more on the AVATAR Usage dashboard.")
        text_lines.append("")
    text_lines.append("Your feedback helps us improve AVATAR and build missing skill.md coverage. Thank you!")

    sections_html: list[str] = []
    if shown:
        rows_html_parts: list[str] = []
        for issue in shown:
            ips = issue["ips_case_number"]
            created = issue["created"]
            title = issue["title"]
            url = issue["url"]
            case_html = (
                f'<a href="{html.escape(url)}" style="color:#0873B9;font-weight:700;text-decoration:none">IPS {html.escape(ips)}</a>'
                if url.lower().startswith("https://")
                else f"<strong>IPS {html.escape(ips)}</strong>"
            )
            base_params = {
                "ips_case_number": ips,
                "engineer": engineer,
                "issue_created": created,
                "issue_title": title[:200],
            }
            button_parts: list[str] = []
            for code, full_label in dashboard.AVATAR_NON_USE_REASONS:
                short_label = EMAIL_BUTTON_LABELS.get(code, full_label)
                if code == "other":
                    href = f"{submit_url}?{urlencode(base_params)}"
                    style = "display:inline-block;margin:0 5px 5px 0;padding:4px 9px;border:1px solid #9AA7B8;border-radius:4px;background-color:#FFFFFF;color:#151C27;font-size:12px;font-weight:600;text-decoration:none"
                else:
                    href = f"{submit_url}?{urlencode({**base_params, 'reason_code': code})}"
                    if code == dashboard.AVATAR_WAITING_LOGS_REASON_CODE:
                        style = "display:inline-block;margin:0 5px 5px 0;padding:4px 9px;border:1px solid #E5C77B;border-radius:4px;background-color:#FBECC9;color:#7A4F01;font-size:12px;font-weight:600;text-decoration:none"
                    elif code in dashboard.AVATAR_INELIGIBLE_REASON_CODES:
                        style = "display:inline-block;margin:0 5px 5px 0;padding:4px 9px;border:1px solid #C4CED9;border-radius:4px;background-color:#E3E8EE;color:#455568;font-size:12px;font-weight:600;text-decoration:none"
                    else:
                        style = "display:inline-block;margin:0 5px 5px 0;padding:4px 9px;border:1px solid #B6D4EA;border-radius:4px;background-color:#EBF4FB;color:#0B568A;font-size:12px;font-weight:600;text-decoration:none"
                button_parts.append(
                    f'<a href="{html.escape(href)}" title="{html.escape(full_label)}" style="{style}">{html.escape(short_label)}</a>'
                )
            buttons_html = " ".join(button_parts)
            rows_html_parts.append(
                "<tr>"
                f"<td style='padding:10px 10px 10px 0;border-bottom:1px solid #d8dce4;white-space:nowrap;vertical-align:top'>{case_html}<br><span style='color:#667085;font-size:11px'>{html.escape(created)}</span></td>"
                f"<td style='padding:10px 12px 10px 0;border-bottom:1px solid #d8dce4;vertical-align:top'>"
                f"<div style='margin-bottom:8px;font-weight:600'>{html.escape(title or '-')}</div>"
                f"<div>{buttons_html}</div>"
                "</td>"
                "</tr>"
            )
        more_html = f"<p>...and {hidden} more on the AVATAR Usage dashboard.</p>" if hidden else ""
        sections_html.append(
            "<h3 style='margin:18px 0 8px;color:#152536;font-size:15px'>Why was AVATAR not used?</h3>"
            "<table style='border-collapse:collapse;width:100%;max-width:920px'>"
            "<thead><tr style='background:#152536;color:#FAF9F3'>"
            "<th style='text-align:left;padding:8px 10px'>IPS Case</th>"
            "<th style='text-align:left;padding:8px 10px'>Issue &amp; One-Click Reason (click to submit)</th>"
            "</tr></thead>"
            f"<tbody>{''.join(rows_html_parts)}</tbody></table>{more_html}"
        )

    if shown_used:
        used_rows_parts: list[str] = []
        rating_buttons = (
            ("useful", "Useful", "display:inline-block;margin:0 5px 5px 0;padding:4px 10px;border:1px solid #8CCBB9;border-radius:4px;background-color:#D6EEE8;color:#0E5A47;font-size:12px;font-weight:600;text-decoration:none"),
            ("partial", "Partially useful", "display:inline-block;margin:0 5px 5px 0;padding:4px 10px;border:1px solid #E5C77B;border-radius:4px;background-color:#FBECC9;color:#7A4F01;font-size:12px;font-weight:600;text-decoration:none"),
            ("not_useful", "Not useful", "display:inline-block;margin:0 5px 5px 0;padding:4px 10px;border:1px solid #E4B297;border-radius:4px;background-color:#FDE6CE;color:#9A470A;font-size:12px;font-weight:600;text-decoration:none"),
        )
        quick_reason_style = (
            "display:inline-block;margin:0 4px 4px 0;padding:2px 7px;border:1px solid #D5DCE4;"
            "border-radius:3px;background-color:#F8FAFC;color:#475467;font-size:11px;font-weight:600;text-decoration:none"
        )
        for issue in shown_used:
            ips = issue["ips_case_number"]
            created = issue["created"]
            title = issue["title"]
            url = issue["url"]
            case_html = (
                f'<a href="{html.escape(url)}" style="color:#0873B9;font-weight:700;text-decoration:none">IPS {html.escape(ips)}</a>'
                if url.lower().startswith("https://")
                else f"<strong>IPS {html.escape(ips)}</strong>"
            )
            base_params = {
                "ips_case_number": ips,
                "engineer": engineer,
                "issue_created": created,
                "issue_title": title[:200],
                "issue_url": url,
                "technology": issue.get("technology", ""),
                "use_kind": issue.get("use_kind", ""),
            }
            btn_html = " ".join(
                f'<a href="{html.escape(f"{result_submit_url}?{urlencode({**base_params, **dict(feedback_code=code)})}")}" style="{style}">{html.escape(label)}</a>'
                for code, label, style in rating_buttons
            )
            quick_reason_html = " ".join(
                f'<a href="{html.escape(f"{result_submit_url}?{urlencode({**base_params, **dict(feedback_code=dashboard.AVATAR_RESULT_NOT_USEFUL_CODE, failure_reason_code=rcode)})}")}" style="{quick_reason_style}">{html.escape(rlabel)}</a>'
                for rcode, rlabel in EMAIL_FAILURE_REASON_LABELS
            )
            used_rows_parts.append(
                "<tr>"
                f"<td style='padding:10px 10px 10px 0;border-bottom:1px solid #d8dce4;white-space:nowrap;vertical-align:top'>{case_html}<br><span style='color:#667085;font-size:11px'>{html.escape(created)}</span></td>"
                f"<td style='padding:10px 12px 10px 0;border-bottom:1px solid #d8dce4;vertical-align:top'>"
                f"<div style='margin-bottom:8px;font-weight:600'>{html.escape(title or '-')}</div>"
                f"<div style='margin-bottom:4px'>{btn_html}</div>"
                f"<div style='color:#667085;font-size:11px'><span style='margin-right:4px'>Not useful — quick reason:</span>{quick_reason_html}</div>"
                "</td>"
                "</tr>"
            )
        more_used_html = f"<p>...and {hidden_used} more on the AVATAR Usage dashboard.</p>" if hidden_used else ""
        sections_html.append(
            "<h3 style='margin:22px 0 8px;color:#152536;font-size:15px'>Was AVATAR's analysis useful?</h3>"
            "<table style='border-collapse:collapse;width:100%;max-width:920px'>"
            "<thead><tr style='background:#136A58;color:#FAF9F3'>"
            "<th style='text-align:left;padding:8px 10px'>IPS Case</th>"
            "<th style='text-align:left;padding:8px 10px'>AVATAR-Used Issue &amp; One-Click Rating (click to submit)</th>"
            "</tr></thead>"
            f"<tbody>{''.join(used_rows_parts)}</tbody></table>{more_used_html}"
        )

    body_html = (
        "<html><body style='font-family:Segoe UI,Arial,sans-serif;font-size:13px;color:#151C27'>"
        f"<p>Hi {html.escape(engineer)},</p>"
        f"<p>AVATAR feedback reminder (every 2 days): in this {html.escape(period)} you have <strong>{html.escape(' and '.join(summary_parts))}</strong>.</p>"
        "<p>Click any button below an issue to <strong>save your feedback immediately</strong> — no need to navigate the dashboard website (you can optionally add a skill or note on the confirmation page).</p>"
        f"<p><a href=\"{html.escape(dashboard_url)}\" style='font-weight:700;color:#0873B9'>Open AVATAR Usage Dashboard</a>"
        "<br><span style='font-size:12px;color:#4F5D70'>Opens straight to your IPS issues, with the ones that still need feedback highlighted at the top.</span></p>"
        f"{''.join(sections_html)}"
        "<p style='margin-top:16px;color:#4F5D70'>Your feedback helps us improve AVATAR and add missing <code>skill.md</code> coverage. Thank you!</p>"
        "</body></html>"
    )

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    if cc:
        message["Cc"] = ", ".join(cc)
    message.set_content("\n".join(text_lines))
    message.add_alternative(body_html, subtype="html")
    return message


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=("week", "month", "year"), default="month", help="AVATAR period to check for uncategorized non-AVATAR issues.")
    parser.add_argument("--recipients", default=str(ROOT / "recipients.json"), help="JSON file with reporter_email_map.")
    parser.add_argument("--base-url", default=os.environ.get("AVATAR_DASHBOARD_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--subject", default="", help="Override email subject (default adapts to pending non-use vs usefulness items).")
    parser.add_argument("--cc", default=os.environ.get("AVATAR_REMINDER_CC", ""), help="Comma-separated CC addresses.")
    parser.add_argument("--engineer", action="append", default=[], help="Only remind this engineer (repeatable).")
    parser.add_argument("--max-issues", type=int, default=25, help="Most issues listed per email.")
    parser.add_argument("--to-override", default="", help="Send every reminder to this address instead (testing).")
    parser.add_argument("--dry-run", action="store_true", help="Print the reminders without sending.")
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

    payload = dashboard._load_avatar_usage()
    pending_non_use = pending_non_use_issues_by_engineer(payload, period=args.period)
    pending_used_unrated = pending_result_feedback_issues_by_engineer(payload, period=args.period)
    email_map = load_email_map(Path(args.recipients))
    only = {name.strip().casefold() for name in args.engineer if name.strip()}
    cc = [address.strip() for address in args.cc.split(",") if "@" in address]

    all_engineers = sorted(set(pending_non_use) | set(pending_used_unrated), key=str.casefold)
    messages: list[EmailMessage] = []
    for engineer in all_engineers:
        if only and engineer.casefold() not in only:
            continue
        non_use_issues = pending_non_use.get(engineer, [])
        used_unrated_issues = pending_used_unrated.get(engineer, [])
        address = resolve_engineer_email(engineer, email_map)
        if not address:
            LOG.warning(
                "No email for %s in %s; skipped %d non-use and %d unrated AVATAR issue(s).",
                engineer,
                Path(args.recipients).name,
                len(non_use_issues),
                len(used_unrated_issues),
            )
            continue
        if args.subject:
            email_subject = args.subject
        elif non_use_issues and used_unrated_issues:
            email_subject = "AVATAR Feedback Reminder: Share non-use reasons and usefulness ratings"
        elif used_unrated_issues:
            email_subject = "AVATAR Feedback Reminder: Rate whether AVATAR analysis was useful"
        else:
            email_subject = "AVATAR Feedback Reminder: Select why AVATAR was not used on your IPS issues"
        messages.append(build_message(
            engineer,
            non_use_issues,
            base_url=args.base_url,
            sender=sender or "dry-run@localhost",
            recipient=args.to_override or address,
            cc=[] if args.to_override else cc,
            subject=email_subject,
            max_issues=args.max_issues,
            period=args.period,
            unrated_used_issues=used_unrated_issues,
        ))
        LOG.info(
            "%s (%s): %d pending non-AVATAR issue(s), %d unrated AVATAR-used issue(s)",
            engineer,
            address,
            len(non_use_issues),
            len(used_unrated_issues),
        )

    if not messages:
        LOG.info("No pending AVATAR reasons or usefulness ratings for mapped engineers; nothing to send.")
        return 0
    if args.dry_run:
        print(messages[0].get_body(("plain",)).get_content())
        LOG.info("Dry run: %d reminder(s) prepared, none sent.", len(messages))
        return 0
    try:
        failures = send_messages(messages, smtp_settings)
    except (OSError, smtplib.SMTPException) as exc:
        LOG.error("SMTP send failed: %s", exc)
        return 1
    LOG.info("Sent %d of %d reminder(s).", len(messages) - failures, len(messages))
    return 2 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
