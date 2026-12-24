"""Render and send Wireless CE loading-quality notification emails."""

from __future__ import annotations

import argparse
import json
import logging
import os
import smtplib
import sys
from collections.abc import Mapping, Sequence
from email.message import EmailMessage
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv
from jinja2 import Environment, StrictUndefined, select_autoescape

from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)
LOG = logging.getLogger("send_notification")

EMAIL_TEMPLATE = r"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Wireless CE Loading Quality Review</title>
</head>
<body style="margin:0;padding:20px;background-color:#f4f6f9;color:#24292e;font-family:Arial,Helvetica,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;border-collapse:collapse;">
    <tr>
      <td align="center" style="padding:0;">
        <table role="presentation" width="650" cellspacing="0" cellpadding="0" border="0" style="width:100%;max-width:650px;border:1px solid #e1e4e8;border-collapse:separate;background-color:#ffffff;">
          <tr>
            <td style="padding:24px;background-color:#a8201a;color:#ffffff;">
              <div style="margin:0;font-size:20px;font-weight:700;line-height:1.3;">Wireless CE Loading Quality Review</div>
              <div style="margin:4px 0 0 0;font-size:14px;line-height:1.4;">Loading 品質檢查</div>
            </td>
          </tr>
          <tr>
            <td style="padding:16px 24px;background-color:#f8f9fa;border-bottom:1px solid #e1e4e8;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;border-collapse:collapse;">
                <tr>
                  <td valign="top" width="25%" style="padding:0 12px 0 0;font-size:12px;line-height:1.4;color:#586069;">Owner / 負責人<br><strong style="display:inline-block;margin-top:3px;font-size:14px;color:#24292e;">{{ owner_name }}</strong></td>
                  <td valign="top" width="25%" style="padding:0 12px;font-size:12px;line-height:1.4;color:#586069;">Status / 狀態<br><strong style="display:inline-block;margin-top:3px;padding:2px 7px;background-color:#ffeef0;color:#b31d28;font-size:12px;">{{ status }}</strong></td>
                  <td valign="top" width="25%" style="padding:0 12px;font-size:12px;line-height:1.4;color:#586069;">待確認項目<br><strong style="display:inline-block;margin-top:3px;font-size:14px;color:#24292e;">{{ items_count }} Item(s)</strong></td>
                  <td valign="top" width="25%" style="padding:0 0 0 12px;font-size:12px;line-height:1.4;color:#586069;">資料時間<br><strong style="display:inline-block;margin-top:3px;font-size:13px;color:#24292e;">{{ snapshot_time }}</strong></td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:24px;">
              {% if issues %}
              {% set feedback_issues = issues | selectattr('links.feedback') | list %}
              {% if feedback_issues %}
              <div style="margin:0 0 24px;padding:14px 18px;background-color:#fff5f5;border:1px solid #ffc9c9;border-left:5px solid #c92a2a;color:#7a1c1c;font-size:14px;line-height:1.5;">
                <strong>Action Required — Response Mandatory (5-Day Deadline):</strong> You must submit a reason for each flagged issue below within 5 days. If no reply is received after 5 days, the issue will automatically stop being counted in your active loading.<br>
                <strong>必要動作（必填・5 天期限）：</strong>請務必於 5 天內針對下列標記問題回覆原因。若 5 天後仍未回覆，該問題將自動不再計入您的有效 loading。
              </div>
              {% else %}
              <div style="margin:0 0 24px;padding:12px 16px;background-color:#fff9db;border-left:4px solid #f59f00;color:#664d03;font-size:13px;line-height:1.5;">
                <strong>Please verify the items below before relying on the loading data.</strong><br>
                請先確認下列項目，再使用 loading 資料。
              </div>
              {% endif %}
              {% for issue in issues %}
              <table class="card" role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;margin:0 0 24px;border:1px solid #e1e4e8;border-collapse:separate;background-color:#fafbfc;">
                <tr>
                  <td style="padding:20px;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;border-collapse:collapse;">
                      <tr>
                        <td style="font-size:16px;font-weight:700;line-height:1.4;color:#0366d6;">Issue {{ issue.id }}{% if issue.jira_id %} / {{ issue.jira_id }}{% endif %}</td>
                        <td align="right" style="font-size:11px;line-height:1.4;"><span style="display:inline-block;padding:2px 7px;border:1px solid #ffc9c9;background-color:#fff5f5;color:#c92a2a;font-weight:700;">{{ issue.status_tag }}</span></td>
                      </tr>
                    </table>

                    {% if issue.links.feedback %}
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;margin:14px 0 6px;border:2px solid #137333;border-collapse:separate;background-color:#edf7f1;">
                      <tr>
                        <td style="padding:16px 18px;">
                          <div style="margin:0 0 12px;font-size:14px;line-height:1.5;color:#123822;">
                            <strong style="color:#a8201a;">Reason Required (Reply within 5 days):</strong> If no reply is received after 5 days, this issue will automatically not be counted in your active loading.<br>
                            <strong style="color:#a8201a;">必須填寫原因（請於 5 天內回覆）：</strong>若 5 天後仍未回覆，此問題將自動不再計入您的有效 loading。
                          </div>
                          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;border-collapse:separate;">
                            <tr>
                              <td align="center" bgcolor="#137333" style="background-color:#137333;border-radius:6px;">
                                <a href="{{ issue.links.feedback }}" style="display:block;padding:16px 28px;background-color:#137333;color:#ffffff;font-size:17px;font-weight:700;line-height:1.3;text-align:center;text-decoration:none;letter-spacing:0.2px;">&#9998;&nbsp; Respond &amp; Submit Reason / 立即回覆原因 &rarr;</a>
                              </td>
                            </tr>
                          </table>
                        </td>
                      </tr>
                    </table>
                    {% endif %}

                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;margin:12px 0 0;border-collapse:collapse;font-size:13px;line-height:1.45;border-bottom:1px solid #eaecef;">
                      <tr>
                        <td valign="top" width="120" style="padding:4px 12px 4px 0;color:#6a737d;font-weight:600;">Title / 標題:</td>
                        <td valign="top" style="padding:4px 0;color:#24292e;font-weight:600;">{{ issue.title }}</td>
                      </tr>
                      <tr>
                        <td valign="top" width="120" style="padding:4px 12px 4px 0;color:#6a737d;font-weight:600;">Category / 分類:</td>
                        <td valign="top" style="padding:4px 0;color:#24292e;">{{ issue.category }} (Weight / 權重: <strong>{{ issue.weight }}</strong>)</td>
                      </tr>
                      <tr>
                        <td valign="top" width="120" style="padding:4px 12px 12px 0;color:#6a737d;font-weight:600;">IDs / 識別碼:</td>
                        <td valign="top" style="padding:4px 0 12px;color:#24292e;">{{ issue.id }}{% if issue.jira_id %}; {{ issue.jira_id }}{% endif %}</td>
                      </tr>
                    </table>

                    <div style="margin:12px 0 6px;font-size:13px;font-weight:700;color:#444d56;text-transform:uppercase;">Why flagged / 通知原因</div>
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;border-collapse:collapse;font-size:13px;line-height:1.5;color:#24292e;">
                      <tr><td width="16" valign="top" style="padding:0 0 6px;">&#8226;</td><td style="padding:0 0 6px;"><strong>EN:</strong> {{ issue.flagged_reasons.en }}</td></tr>
                      <tr><td width="16" valign="top" style="padding:0;">&#8226;</td><td style="padding:0;"><strong>ZH:</strong> {{ issue.flagged_reasons.zh }}</td></tr>
                    </table>

                    <div style="margin:14px 0 6px;font-size:13px;font-weight:700;color:#444d56;text-transform:uppercase;">Impact &amp; Action / 建議處理</div>
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;border-collapse:collapse;font-size:13px;line-height:1.5;color:#586069;">
                      <tr><td width="16" valign="top" style="padding:0 0 6px;">&#8226;</td><td style="padding:0 0 6px;"><strong>Impact:</strong> {{ issue.impact_action.impact }}</td></tr>
                      <tr><td width="16" valign="top" style="padding:0;">&#8226;</td><td style="padding:0;"><strong>Action:</strong> {{ issue.impact_action.action }}</td></tr>
                    </table>

                    <div style="margin-top:16px;padding:12px 16px;background-color:#f1f8ff;border-left:4px solid #0366d6;">
                      <div style="margin-bottom:4px;font-size:13px;font-weight:700;color:#0366d6;">AI Recommendation: INVESTIGATE{% if issue.ai_review.confidence %} ({{ issue.ai_review.confidence }}){% endif %}</div>
                      <div style="font-size:12px;line-height:1.5;color:#444d56;">{{ issue.ai_review.en }}<br><span style="font-size:11px;color:#6a737d;">* AI 研判僅供參考，請人工確認。</span></div>
                    </div>

                    {% if issue.links.source_issue or issue.links.dashboard %}
                    <table role="presentation" cellspacing="0" cellpadding="0" border="0" style="margin-top:20px;border-collapse:separate;">
                      <tr>
                        {% if issue.links.source_issue %}<td style="padding:0 10px 0 0;"><a href="{{ issue.links.source_issue }}" target="_blank" style="display:inline-block;padding:10px 16px;background-color:#0366d6;color:#ffffff;font-size:13px;font-weight:700;text-decoration:none;">Open IPS Case</a></td>{% endif %}
                        {% if issue.links.dashboard %}<td style="padding:0;"><a href="{{ issue.links.dashboard }}" target="_blank" style="display:inline-block;padding:9px 16px;border:1px solid #d1d5da;background-color:#ffffff;color:#24292e;font-size:13px;font-weight:700;text-decoration:none;">Bug Dashboard</a></td>{% endif %}
                      </tr>
                    </table>
                    {% endif %}
                  </td>
                </tr>
              </table>
              {% endfor %}
              {% else %}
              <div style="padding:24px;background-color:#f0fff4;border:1px solid #b7ebc6;border-left:4px solid #2b8a3e;color:#216e39;font-size:14px;line-height:1.5;">
                <strong>No loading items require review.</strong><br>
                目前沒有需要確認的 loading 項目。
              </div>
              {% endif %}
            </td>
          </tr>
          <tr>
            <td style="padding:16px 24px;background-color:#fafbfc;border-top:1px solid #e1e4e8;text-align:center;font-size:11px;line-height:1.5;color:#6a737d;">
              <strong>AI Checks Applied:</strong> title detail; category-weight consistency; age and active status; duplicate titles; source type/owner.<br>
              Intel Wireless CE Systems Automation
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


def _as_text(value: Any, fallback: str = "") -> str:
    return str(value if value is not None else fallback).strip()


def _safe_url(value: Any) -> str:
    candidate = _as_text(value)
    parsed = urlsplit(candidate)
    return candidate if parsed.scheme in {"http", "https"} and parsed.netloc else ""


def normalize_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    raw_issues = payload.get("issues")
    issues = list(raw_issues) if isinstance(raw_issues, Sequence) and not isinstance(raw_issues, (str, bytes)) else []
    try:
        if int(payload.get("items_count", len(issues))) == 0:
            issues = []
    except (TypeError, ValueError):
        pass
    normalized_issues: list[dict[str, Any]] = []
    for raw_issue in issues:
        if not isinstance(raw_issue, Mapping):
            continue
        flagged = raw_issue.get("flagged_reasons") if isinstance(raw_issue.get("flagged_reasons"), Mapping) else {}
        impact_action = raw_issue.get("impact_action") if isinstance(raw_issue.get("impact_action"), Mapping) else {}
        ai_review = raw_issue.get("ai_review") if isinstance(raw_issue.get("ai_review"), Mapping) else {}
        links = raw_issue.get("links") if isinstance(raw_issue.get("links"), Mapping) else {}
        normalized_issues.append({
            "id": _as_text(raw_issue.get("id"), "(unknown)"),
            "jira_id": _as_text(raw_issue.get("jira_id")),
            "status_tag": _as_text(raw_issue.get("status_tag"), "WARNING").upper(),
            "title": _as_text(raw_issue.get("title"), "(no title)"),
            "category": _as_text(raw_issue.get("category"), "unclassified / 未分類"),
            "weight": raw_issue.get("weight") if raw_issue.get("weight") is not None else "missing / 缺少",
            "flagged_reasons": {
                "en": _as_text(flagged.get("en"), "This loading item requires review."),
                "zh": _as_text(flagged.get("zh"), "此 loading 項目需要確認。"),
            },
            "impact_action": {
                "impact": _as_text(impact_action.get("impact"), "Category, count, or weight may be inaccurate. / loading 分類、數量或權重可能失真。"),
                "action": _as_text(impact_action.get("action"), "Open the source issue and confirm its status, category, and weight. / 請開啟來源問題並確認狀態、分類及權重。"),
            },
            "ai_review": {
                "confidence": _as_text(ai_review.get("confidence")),
                "en": _as_text(ai_review.get("en"), "Deterministic quality signals require human review."),
            },
            "links": {
                "source_issue": _safe_url(links.get("source_issue")),
                "dashboard": _safe_url(links.get("dashboard")),
              "feedback": _safe_url(links.get("feedback")),
            },
        })
    return {
        "owner_name": _as_text(payload.get("owner_name"), "Unassigned"),
        "status": _as_text(payload.get("status"), "OK").upper() or "OK",
        "items_count": len(normalized_issues),
        "snapshot_time": _as_text(payload.get("snapshot_time"), "(unknown)"),
        "issues": normalized_issues,
    }


_ENVIRONMENT = Environment(
    autoescape=select_autoescape(default_for_string=True, enabled_extensions=("html",)),
    undefined=StrictUndefined,
)
_TEMPLATE = _ENVIRONMENT.from_string(EMAIL_TEMPLATE)


def render_notification_html(payload: Mapping[str, Any]) -> str:
    """Render a complete, inline-styled HTML notification from a JSON payload."""
    return _TEMPLATE.render(**normalize_payload(payload))


def render_notification_text(payload: Mapping[str, Any]) -> str:
    data = normalize_payload(payload)
    lines = [
        "Wireless CE Loading Quality Review / Loading 品質檢查",
        f"Owner / 負責人: {data['owner_name']} | Status / 狀態: {data['status']}",
        f"Snapshot / 資料時間: {data['snapshot_time']} | Items to review / 待確認: {data['items_count']}",
    ]
    if not data["issues"]:
        lines.append("No loading items require review. / 目前沒有需要確認的 loading 項目。")
        return "\n".join(lines)
    if any(issue["links"]["feedback"] for issue in data["issues"]):
        lines.append(
            "Action Required — Response Mandatory (5-Day Deadline): You must submit a reason for each flagged issue below within 5 days. "
            "If no reply is received after 5 days, the issue will automatically stop being counted in your active loading. / "
            "必要動作（必填・5 天期限）：請務必於 5 天內針對下列標記問題回覆原因。若 5 天後仍未回覆，該問題將自動不再計入您的有效 loading。"
        )
    else:
        lines.append("Please verify the items below before relying on the loading data. / 請先確認下列項目，再使用 loading 資料。")
    for issue in data["issues"]:
        identifiers = "; ".join(value for value in (issue["id"], issue["jira_id"]) if value)
        lines.extend([
            "",
            f"Issue {issue['id']}{' / ' + issue['jira_id'] if issue['jira_id'] else ''} [{issue['status_tag']}]",
        ])
        if issue["links"]["feedback"]:
            lines.extend([
                "REASON REQUIRED (Reply within 5 days): If no reply is received after 5 days, this issue will automatically not be counted in your active loading. / "
                "必須填寫原因（請於 5 天內回覆）：若 5 天後仍未回覆，此問題將自動不再計入您的有效 loading。",
                f"Respond & Submit Reason / 立即回覆原因: {issue['links']['feedback']}",
            ])
        lines.extend([
            f"Identifiers / 識別碼: {identifiers}",
            f"Title / 標題: {issue['title']}",
            f"Category / 分類: {issue['category']} | Weight / 權重: {issue['weight']}",
            "Why flagged / 通知原因:",
            f"- {issue['flagged_reasons']['en']}",
            f"- {issue['flagged_reasons']['zh']}",
            "Impact / 可能影響:",
            f"- {issue['impact_action']['impact']}",
            "Action / 建議處理:",
            f"- {issue['impact_action']['action']}",
            f"AI review / AI 判讀: INVESTIGATE {issue['ai_review']['confidence']}: {issue['ai_review']['en']}",
            "AI checks / AI 檢查條件: "
            "title detail / 標題資訊; category-weight consistency / 分類與權重一致性; "
            "age and active status / 問題年齡與狀態; duplicate titles or assignments / 重複標題或指派; "
            "source type and identifiers / 來源類型與識別碼; owner and assignment / 負責人與指派",
        ])
        if issue["links"]["source_issue"]:
            lines.append(f"Open source issue / 開啟來源問題: {issue['links']['source_issue']}")
        if issue["links"]["dashboard"]:
            lines.append(f"Open bug dashboard / 開啟問題儀表板: {issue['links']['dashboard']}")
    return "\n".join(unescape(line) for line in lines)


def _addresses(values: Sequence[str] | str) -> list[str]:
    candidates = values.split(",") if isinstance(values, str) else values
    return list(dict.fromkeys(value.strip() for value in candidates if "@" in value.strip()))


def build_notification_message(
    payload: Mapping[str, Any],
    recipients: Sequence[str] | str,
    *,
    sender: str,
    cc: Sequence[str] | str = (),
) -> EmailMessage:
    data = normalize_payload(payload)
    to_addresses = _addresses(recipients)
    if not to_addresses:
        raise ValueError("At least one valid recipient email address is required.")
    message = EmailMessage()
    message["Subject"] = f"[Action Required] Wireless CE loading quality / 需要確認: {data['owner_name']}"
    message["From"] = sender
    message["To"] = ", ".join(to_addresses)
    cc_addresses = [address for address in _addresses(cc) if address.casefold() not in {item.casefold() for item in to_addresses}]
    if cc_addresses:
        message["Cc"] = ", ".join(cc_addresses)
    message.set_content(render_notification_text(data))
    message.add_alternative(render_notification_html(data), subtype="html")
    return message


def send_notification(
    payload: Mapping[str, Any],
    recipients: Sequence[str] | str,
    *,
    cc: Sequence[str] | str = (),
    settings: Mapping[str, Any] | None = None,
) -> int:
    """Send one notification. A zero-item payload is handled as a successful no-op."""
    data = normalize_payload(payload)
    if not data["issues"]:
        LOG.info("No loading items require review for %s; no email sent.", data["owner_name"])
        return 0
    smtp_settings = dict(settings or load_smtp_settings())
    require_sending_settings(smtp_settings)
    message = build_notification_message(data, recipients, sender=smtp_settings["SMTP_FROM"], cc=cc)
    return send_messages([message], smtp_settings)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True, help="Path to the JSON notification payload.")
    parser.add_argument("--to", default=os.environ.get("LOADING_QUALITY_ALERT_TO", ""), help="Comma-separated recipient addresses.")
    parser.add_argument("--cc", default="", help="Comma-separated CC addresses.")
    parser.add_argument("--dry-run", action="store_true", help="Render the HTML without connecting to SMTP.")
    parser.add_argument("--output-html", type=Path, help="Write rendered HTML to this path in dry-run mode.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    try:
        payload = json.loads(args.payload.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("Payload JSON must be an object.")
        data = normalize_payload(payload)
        if args.dry_run:
            rendered = render_notification_html(data)
            if args.output_html:
                args.output_html.write_text(rendered, encoding="utf-8")
                LOG.info("Rendered HTML to %s", args.output_html)
            else:
                print(rendered)
            if not data["issues"]:
                LOG.info("Payload has no review items; notification is a no-op when sent.")
            return 0
        return 1 if send_notification(data, args.to, cc=args.cc) else 0
    except (OSError, ValueError, json.JSONDecodeError, smtplib.SMTPException) as exc:
        LOG.error("Notification failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
