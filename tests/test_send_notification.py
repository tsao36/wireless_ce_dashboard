import unittest
from unittest.mock import patch

from send_notification import (
    build_notification_message,
    normalize_payload,
    render_notification_html,
    send_notification,
)


def issue(identifier="IPS 1033992"):
    return {
        "id": identifier,
        "jira_id": "WIFI-972814",
        "status_tag": "WARNING",
        "title": "Throughput failure <while testing>",
        "category": "Performance",
        "weight": 2.64,
        "flagged_reasons": {
            "en": "Issue remains active after 33 days.",
            "zh": "此問題已超過有效期限。",
        },
        "impact_action": {
            "impact": "Loading may be inaccurate.",
            "action": "Confirm the actual status and weight.",
        },
        "ai_review": {
            "confidence": "86%",
            "en": "Verify the current status and ownership.",
        },
        "links": {
            "source_issue": "https://example.com/case/1",
            "dashboard": "https://example.com/dashboard",
        },
    }


class NotificationTemplateTests(unittest.TestCase):
    def test_loops_over_every_issue_and_uses_inline_styles(self):
        payload = {
            "owner_name": "Frank Lee",
            "status": "ERROR",
            "items_count": 2,
            "snapshot_time": "2026-12-02 13:33",
            "issues": [issue("IPS 1"), issue("IPS 2")],
        }

        html = render_notification_html(payload)

        self.assertEqual(html.count('class="card"'), 2)
        self.assertIn("IPS 1", html)
        self.assertIn("IPS 2", html)
        self.assertIn("&lt;while testing&gt;", html)
        self.assertNotIn("<style", html)
        self.assertIn("style=", html)

    def test_rejects_non_http_links(self):
        payload = {
            "owner_name": "Frank Lee",
            "status": "ERROR",
            "items_count": 1,
            "snapshot_time": "2026-12-02 13:33",
            "issues": [issue()],
        }
        payload["issues"][0]["links"]["source_issue"] = "javascript:alert(1)"

        html = render_notification_html(payload)

        self.assertNotIn("javascript:", html)
        self.assertNotIn("Open IPS Case", html)

    def test_zero_items_render_empty_state_and_send_nothing(self):
        payload = {
            "owner_name": "Frank Lee",
            "status": "OK",
            "items_count": 0,
            "snapshot_time": "2026-12-02 13:33",
            "issues": [issue()],
        }

        self.assertEqual(normalize_payload(payload)["issues"], [])
        self.assertIn("No loading items require review.", render_notification_html(payload))
        with patch("send_notification.send_messages") as send_messages:
            result = send_notification(payload, ["engineer@example.com"])
        self.assertEqual(result, 0)
        send_messages.assert_not_called()

    def test_builds_plain_and_html_alternatives(self):
        payload = {
            "owner_name": "Frank Lee",
            "status": "ERROR",
            "items_count": 1,
            "snapshot_time": "2026-12-02 13:33",
            "issues": [issue()],
        }

        message = build_notification_message(
            payload,
            ["engineer@example.com"],
            sender="monitor@example.com",
        )

        self.assertIn("Issue IPS 1033992 / WIFI-972814", message.get_body(("plain",)).get_content())
        self.assertIn('class="card"', message.get_body(("html",)).get_content())

    def test_feedback_link_is_in_both_email_alternatives(self):
        item = issue()
        item["links"]["feedback"] = "https://example.com/loading-feedback.html#token"
        message = build_notification_message({"issues": [item]}, ["engineer@example.com"], sender="monitor@example.com")
        plain = message.get_body(("plain",)).get_content()
        html = message.get_body(("html",)).get_content()
        self.assertIn("https://example.com/loading-feedback.html#token", plain)
        self.assertIn('href="https://example.com/loading-feedback.html#token"', html)
        self.assertLess(html.index('href="https://example.com/loading-feedback.html#token"'), html.index("Title / 標題"))
        self.assertLess(plain.index("https://example.com/loading-feedback.html#token"), plain.index("Title / 標題"))
        self.assertIn("5 days", html)
        self.assertIn("automatically", html)
        self.assertIn("5 天", html)
        self.assertIn("5 days", plain)
        self.assertIn("automatically", plain)
        self.assertIn("5 天", plain)


if __name__ == "__main__":
    unittest.main()
