import ssl
import tempfile
import unittest
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

import category_review_reminder as reminder
import smtp_mailer


class PendingIssuesTests(unittest.TestCase):
    def test_excludes_reviewed_software_and_unassigned_and_sorts_newest_first(self):
        rows = [
            ("100", "Older", "https://ips/100", "New", "KJ Fang", datetime(2026, 3, 1), "WiFi"),
            ("101", "Newer", "https://ips/101", "New", "KJ Fang", datetime(2026, 5, 1), "WiFi"),
            ("102", "Reviewed", "", "New", "KJ Fang", datetime(2026, 6, 1), "WiFi"),
            ("103", "Software", "", "New", "KJ Fang", datetime(2026, 6, 1), "Software"),
            ("104", "No owner", "", "New", "NA", datetime(2026, 6, 1), "BT"),
        ]
        pending = reminder.pending_issues_by_engineer(rows, {"102": {}})
        self.assertEqual(list(pending), ["KJ Fang"])
        self.assertEqual([issue["ips_case_number"] for issue in pending["KJ Fang"]], ["101", "100"])


class BuildMessageTests(unittest.TestCase):
    def build(self, issues, max_issues=30):
        return reminder.build_message(
            "Yu-Wei Chen",
            issues,
            page_url="https://dash/category_prediction.html",
            sender="bot@intel.com",
            recipient="yu-wei.chen@intel.com",
            cc=["lead@intel.com"],
            subject="Reminder",
            max_issues=max_issues,
        )

    def test_links_to_reviewer_list_and_escapes_titles(self):
        message = self.build([{"ips_case_number": "1", "ips_title": "<b>Drop</b>", "ips_url": "javascript:alert(1)", "created": "2026-10-01"}])
        body = message.get_body(("html",)).get_content()
        self.assertIn("https://dash/category_prediction.html?reviewer=Yu-Wei%20Chen", body)
        self.assertIn("&lt;b&gt;Drop&lt;/b&gt;", body)
        self.assertNotIn("javascript:", body)
        self.assertEqual(message["Cc"], "lead@intel.com")

    def test_truncates_long_lists(self):
        issues = [{"ips_case_number": str(n), "ips_title": "t", "ips_url": "", "created": "2026-10-01"} for n in range(5)]
        text = self.build(issues, max_issues=2).get_body(("plain",)).get_content()
        self.assertIn("You have 5 issues waiting", text)
        self.assertIn("...and 3 more on the page.", text)


class SmtpSettingsTests(unittest.TestCase):
    FAKE_SECRET = "fake-test-secret-not-real"

    def env_file(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / ".env"
        path.write_text(text, encoding="utf-8")
        return path

    def test_loads_all_smtp_fields_from_env_file(self):
        path = self.env_file(
            "SMTP_HOST=smtp.example.com\nSMTP_PORT=587\nSMTP_USER=bot@example.com\n"
            f"SMTP_PASS={self.FAKE_SECRET}\nSMTP_FROM=bot@example.com\n"
        )
        settings = smtp_mailer.load_smtp_settings(path, environ={})
        self.assertEqual(settings["SMTP_HOST"], "smtp.example.com")
        self.assertEqual(settings["SMTP_PORT"], 587)
        self.assertEqual(settings["SMTP_USER"], "bot@example.com")
        self.assertEqual(settings["SMTP_PASS"], self.FAKE_SECRET)
        self.assertEqual(settings["SMTP_PASSWORD"], self.FAKE_SECRET)
        self.assertEqual(settings["SMTP_FROM"], "bot@example.com")
        self.assertEqual(settings["SMTP_SECURITY"], "starttls")

    def test_loads_smtp_password_alias(self):
        path = self.env_file(
            f"SMTP_HOST=smtp.example.com\nSMTP_USER=bot@example.com\n"
            f"SMTP_PASSWORD={self.FAKE_SECRET}\nSMTP_FROM=bot@example.com\n"
        )
        settings = smtp_mailer.load_smtp_settings(path, environ={})
        self.assertEqual(settings["SMTP_PASSWORD"], self.FAKE_SECRET)
        self.assertEqual(settings["SMTP_PASS"], self.FAKE_SECRET)

    def test_environment_values_do_not_override_saved_env_file(self):
        path = self.env_file("SMTP_HOST=smtp.example.com\nSMTP_FROM=bot@example.com\n")
        settings = smtp_mailer.load_smtp_settings(path, environ={
            "SMTP_HOST": "stale.example.net", "SMTP_FROM": "stale@example.com",
        })
        self.assertEqual(settings["SMTP_HOST"], "smtp.example.com")
        self.assertEqual(settings["SMTP_FROM"], "bot@example.com")

    def test_explicit_blank_env_value_blocks_stale_credentials(self):
        path = self.env_file("SMTP_HOST=smtp.example.com\nSMTP_USER=\nSMTP_PASS=\nSMTP_FROM=bot@example.com\n")
        settings = smtp_mailer.load_smtp_settings(path, environ={
            "SMTP_USER": "stale@example.com", "SMTP_PASS": "stale-secret",
        })
        self.assertEqual(settings["SMTP_USER"], "")
        self.assertEqual(settings["SMTP_PASS"], "")

    def test_non_empty_environment_override_requires_explicit_opt_in(self):
        path = self.env_file("SMTP_HOST=smtp.example.com\n")
        settings = smtp_mailer.load_smtp_settings(
            path, environ={"SMTP_HOST": "relay.example.net"}, allow_environment_override=True,
        )
        self.assertEqual(settings["SMTP_HOST"], "relay.example.net")

    def test_unpaired_credentials_fail_without_revealing_secret(self):
        for text in ("SMTP_USER=bot@example.com\n", f"SMTP_PASS={self.FAKE_SECRET}\n"):
            with self.subTest(text=text.split("=")[0]):
                with self.assertRaisesRegex(ValueError, "SMTP_USER and SMTP_PASS must be set together") as caught:
                    smtp_mailer.load_smtp_settings(self.env_file(text), environ={})
                self.assertNotIn(self.FAKE_SECRET, str(caught.exception))

    def test_unpaired_credentials_stop_main_before_any_connection(self):
        path = self.env_file(f"SMTP_HOST=smtp.example.com\nSMTP_FROM=bot@example.com\nSMTP_PASS={self.FAKE_SECRET}\n")
        with mock.patch.object(reminder.load_smtp_settings, "__defaults__", (path, None)), \
                mock.patch.object(reminder.dashboard, "_fetch_category_issue_rows") as fetch, \
                mock.patch("sys.argv", ["category_review_reminder.py"]), \
                mock.patch.dict("os.environ", {}, clear=True), \
                self.assertLogs(reminder.LOG, "ERROR") as logs:
            self.assertEqual(reminder.main(), 1)
        fetch.assert_not_called()
        self.assertNotIn(self.FAKE_SECRET, "\n".join(logs.output))

    def test_credentials_over_unencrypted_connection_are_rejected(self):
        path = self.env_file(f"SMTP_USER=bot@example.com\nSMTP_PASS={self.FAKE_SECRET}\nSMTP_SECURITY=none\n")
        with self.assertRaisesRegex(ValueError, "unencrypted"):
            smtp_mailer.load_smtp_settings(path, environ={})

    def test_starttls_uses_certificate_verification_and_login(self):
        settings = {
            "SMTP_HOST": "smtp.example.com", "SMTP_PORT": 587, "SMTP_SECURITY": "starttls",
            "SMTP_USER": "bot@example.com", "SMTP_PASS": self.FAKE_SECRET,
        }
        message = EmailMessage()
        message["To"] = "someone@example.com"
        with mock.patch.object(smtp_mailer.smtplib, "SMTP") as smtp_class:
            smtp = smtp_class.return_value.__enter__.return_value
            self.assertEqual(smtp_mailer.send_messages([message], settings), 0)
        smtp_class.assert_called_once_with("smtp.example.com", 587, timeout=30)
        context = smtp.starttls.call_args.kwargs["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        smtp.login.assert_called_once_with("bot@example.com", self.FAKE_SECRET)
        smtp.send_message.assert_called_once_with(message)

    def test_check_connection_never_sends_mail(self):
        settings = {
            "SMTP_HOST": "smtp.example.com", "SMTP_PORT": 587, "SMTP_SECURITY": "starttls",
            "SMTP_USER": "", "SMTP_PASS": "", "SMTP_FROM": "bot@example.com",
        }
        with mock.patch.object(smtp_mailer.smtplib, "SMTP") as smtp_class:
            smtp = smtp_class.return_value.__enter__.return_value
            smtp_mailer.check_connection(settings)
        smtp.mail.assert_called_once_with("bot@example.com")
        smtp.rset.assert_called_once_with()
        smtp.rcpt.assert_not_called()
        smtp.send_message.assert_not_called()
        smtp.login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
