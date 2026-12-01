"""Email each engineer the current-year IPS issues still waiting for a category review."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import loading_dashboard as dashboard
from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("category_review_reminder")
DEFAULT_PAGE_URL = "https://wireless-ce-dashboard.intel.com/category_prediction.html"


def pending_issues_by_engineer(rows: list[tuple], reviews: dict[str, dict]) -> dict[str, list[dict]]:
    pending: dict[str, list[dict]] = {}
    for case_number, title, url, _status, engineer, created, technology in rows:
        # Same exclusions as the page's "To review" list.
        if dashboard._field_issue_text(technology).lower() == "software" or case_number in reviews:
            continue
        name = dashboard._field_issue_text(engineer)
        if not name:
            continue
        pending.setdefault(name, []).append({
            "ips_case_number": case_number,
            "ips_title": dashboard._field_issue_text(title),
            "ips_url": dashboard._field_issue_text(url),
            "created": created.date().isoformat() if created else "",
        })
    for issues in pending.values():
        issues.sort(key=lambda issue: (issue["created"], issue["ips_case_number"]), reverse=True)
    return pending


def load_email_map(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        str(name).strip().casefold(): str(email).strip()
        for name, email in (data.get("reporter_email_map") or {}).items()
        if "@" in str(email)
    }


def build_message(
    engineer: str,
    issues: list[dict],
    *,
    page_url: str,
    sender: str,
    recipient: str,
    cc: list[str],
    subject: str,
    max_issues: int,
) -> EmailMessage:
    review_url = f"{page_url}?reviewer={quote(engineer)}"
    shown = issues[:max_issues]
    hidden = len(issues) - len(shown)
    count = f"{len(issues)} issue{'s' if len(issues) != 1 else ''}"

    text_lines = [
        f"Hi {engineer},",
        "",
        f"You have {count} waiting for a category review on the Issue Category Prediction page.",
        f"Open your list: {review_url}",
        "",
        *(f"- IPS {issue['ips_case_number']} ({issue['created']}): {issue['ips_title']}" for issue in shown),
    ]
    if hidden:
        text_lines.append(f"...and {hidden} more on the page.")
    text_lines += ["", "Each review becomes a training example for the next model retrain. Thank you!"]

    def case_cell(issue: dict) -> str:
        label = html.escape(issue["ips_case_number"])
        url = issue["ips_url"]
        return f'<a href="{html.escape(url)}">{label}</a>' if url.lower().startswith("https://") else label

    rows_html = "".join(
        f"<tr><td style='padding:4px 10px 4px 0;white-space:nowrap'>{case_cell(issue)}</td>"
        f"<td style='padding:4px 10px 4px 0;white-space:nowrap'>{html.escape(issue['created'])}</td>"
        f"<td style='padding:4px 0'>{html.escape(issue['ips_title'])}</td></tr>"
        for issue in shown
    )
    more_html = f"<p>...and {hidden} more on the page.</p>" if hidden else ""
    body_html = (
        "<html><body style='font-family:Segoe UI,Arial,sans-serif;font-size:14px'>"
        f"<p>Hi {html.escape(engineer)},</p>"
        f"<p>You have <strong>{count}</strong> waiting for a category review on the Issue Category Prediction page.</p>"
        f"<p><a href=\"{html.escape(review_url)}\" style='font-weight:700'>Open my review list</a></p>"
        "<table style='border-collapse:collapse'><thead><tr>"
        "<th style='text-align:left;padding-right:10px'>IPS case</th>"
        "<th style='text-align:left;padding-right:10px'>Created</th>"
        "<th style='text-align:left'>Title</th></tr></thead>"
        f"<tbody>{rows_html}</tbody></table>{more_html}"
        "<p>Each review becomes a training example for the next model retrain. Thank you!</p>"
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
    parser.add_argument("--recipients", default=str(ROOT / "recipients.json"), help="JSON file with reporter_email_map.")
    parser.add_argument("--page-url", default=os.environ.get("CATEGORY_PREDICTION_URL", DEFAULT_PAGE_URL))
    parser.add_argument("--subject", default=f"Reminder: IPS issues waiting for your category review ({dashboard.CURRENT_YEAR})")
    parser.add_argument("--cc", default=os.environ.get("CATEGORY_REMINDER_CC", ""), help="Comma-separated CC addresses.")
    parser.add_argument("--engineer", action="append", default=[], help="Only remind this engineer (repeatable).")
    parser.add_argument("--max-issues", type=int, default=30, help="Most issues listed per email.")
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

    rows, _reviewers = dashboard._fetch_category_issue_rows()
    pending = pending_issues_by_engineer(rows, dashboard._read_category_reviews())
    email_map = load_email_map(Path(args.recipients))
    only = {name.strip().casefold() for name in args.engineer if name.strip()}
    cc = [address.strip() for address in args.cc.split(",") if "@" in address]

    messages: list[EmailMessage] = []
    for engineer, issues in sorted(pending.items(), key=lambda item: item[0].casefold()):
        if only and engineer.casefold() not in only:
            continue
        address = email_map.get(engineer.casefold())
        if not address:
            LOG.warning("No email for %s in %s; skipped %d pending issue(s).", engineer, Path(args.recipients).name, len(issues))
            continue
        messages.append(build_message(
            engineer,
            issues,
            page_url=args.page_url,
            sender=sender or "dry-run@localhost",
            recipient=args.to_override or address,
            cc=[] if args.to_override else cc,
            subject=args.subject,
            max_issues=args.max_issues,
        ))
        LOG.info("%s (%s): %d pending issue(s)", engineer, address, len(issues))

    if not messages:
        LOG.info("No pending reviews for mapped engineers; nothing to send.")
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
