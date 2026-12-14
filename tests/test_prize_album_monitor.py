import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import loading_dashboard
import prize_album_monitor as monitor


class PrizeLikeTests(unittest.TestCase):
    def test_voter_can_like_move_and_unlike(self):
        with tempfile.TemporaryDirectory() as directory:
            album_path = Path(directory) / "album.json"
            likes_path = Path(directory) / "likes.json"
            album_path.write_text(json.dumps({
                "photo_ids": ["photo-one", "photo-two"],
                "photo_urls": ["https://img/one", "https://img/two"],
            }), encoding="utf-8")
            voter = "browser-voter-1234"
            with (
                patch.object(loading_dashboard, "PRIZE_ALBUM_STATE_PATH", album_path),
                patch.object(loading_dashboard, "PRIZE_LIKES_PATH", likes_path),
            ):
                first = loading_dashboard._save_prize_like("photo-one", voter)
                self.assertEqual(first["like_counts"]["photo-one"], 1)
                moved = loading_dashboard._save_prize_like("photo-two", voter)
                self.assertEqual(moved["like_counts"]["photo-one"], 0)
                self.assertEqual(moved["like_counts"]["photo-two"], 1)
                removed = loading_dashboard._save_prize_like("photo-two", voter)
                self.assertEqual(removed["liked_photo_id"], "")
                self.assertEqual(removed["like_counts"]["photo-two"], 0)


class PrizeAlbumMonitorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state_path = self.root / "state.json"
        self.recipients_path = self.root / "recipients.json"
        self.recipients_path.write_text(json.dumps({
            "to": ["team@example.com", "team@example.com"],
            "cc": ["lead@example.com"],
        }), encoding="utf-8")

    def test_extracts_exact_photo_urls_once(self):
        source = """
            https://lh3.googleusercontent.com/pw/PHOTO_b=w100-h100
            https://lh3.googleusercontent.com/pw/PHOTO_a
            https://lh3.googleusercontent.com/pw/PHOTO_b=w400-h400
        """
        self.assertEqual(monitor._photos_from_html(source), [
            {"id": "PHOTO_a", "url": "https://lh3.googleusercontent.com/pw/PHOTO_a"},
            {"id": "PHOTO_b", "url": "https://lh3.googleusercontent.com/pw/PHOTO_b"},
        ])

    @patch.object(monitor, "fetch_album_photos", return_value=[
        {"id": "one", "url": "https://lh3.googleusercontent.com/pw/one"},
        {"id": "two", "url": "https://lh3.googleusercontent.com/pw/two"},
    ])
    @patch.object(monitor, "send_messages")
    def test_first_run_records_baseline_without_email(self, send_messages, fetch_ids):
        result = monitor.check_for_updates(state_path=self.state_path, recipients_path=self.recipients_path)
        self.assertTrue(result["baseline"])
        self.assertEqual(result["photo_count"], 2)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["photo_ids"], ["one", "two"])
        self.assertEqual(len(state["photo_urls"]), 2)
        send_messages.assert_not_called()

    @patch.object(monitor, "fetch_album_photos", return_value=[])
    @patch.object(monitor, "send_messages")
    def test_empty_album_is_a_valid_baseline(self, send_messages, fetch_ids):
        result = monitor.check_for_updates(state_path=self.state_path, recipients_path=self.recipients_path)

        self.assertTrue(result["baseline"])
        self.assertEqual(result["photo_count"], 0)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["photo_ids"], [])
        self.assertEqual(state["photo_urls"], [])
        send_messages.assert_not_called()

    @patch.object(monitor, "fetch_album_photos", return_value=[
        {"id": "old", "url": "https://lh3.googleusercontent.com/pw/old"},
        {"id": "new", "url": "https://lh3.googleusercontent.com/pw/new"},
    ])
    @patch.object(monitor, "send_messages", return_value=0)
    @patch.object(monitor, "load_smtp_settings", return_value={"SMTP_FROM": "bot@example.com"})
    @patch.object(monitor, "require_sending_settings")
    def test_new_photo_sends_one_team_email_and_advances_state(
        self, require_settings, load_settings, send_messages, fetch_ids,
    ):
        self.state_path.write_text(json.dumps({"photo_ids": ["old"]}), encoding="utf-8")
        state_at_send = []

        def capture_state_at_send(*_args, **_kwargs):
            state_at_send.append(json.loads(self.state_path.read_text(encoding="utf-8")))
            return 0

        send_messages.side_effect = capture_state_at_send
        result = monitor.check_for_updates(
            state_path=self.state_path,
            recipients_path=self.recipients_path,
            page_url="https://dashboard.example.com/prize_2027.html",
            album_url="https://photos.example.com/album",
        )

        self.assertFalse(result["baseline"])
        self.assertEqual(result["new_photo_count"], 1)
        require_settings.assert_called_once()
        self.assertIn("https://lh3.googleusercontent.com/pw/new", state_at_send[0]["photo_urls"])
        self.assertNotIn("new", state_at_send[0]["seen_photo_ids"])
        message = send_messages.call_args.args[0][0]
        self.assertIsInstance(message, EmailMessage)
        self.assertEqual(message["To"], "team@example.com")
        self.assertEqual(message["Cc"], "lead@example.com")
        self.assertIn("1 new prize photo", message["Subject"])
        self.assertIn("https://dashboard.example.com/prize_2027.html", message.get_body(("plain",)).get_content())
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8"))["photo_ids"], ["new", "old"])

    @patch.object(monitor, "fetch_album_photos", return_value=[
        {"id": "first-photo", "url": "https://lh3.googleusercontent.com/pw/first-photo"},
    ])
    @patch.object(monitor, "send_messages", return_value=0)
    @patch.object(monitor, "load_smtp_settings", return_value={"SMTP_FROM": "bot@example.com"})
    @patch.object(monitor, "require_sending_settings")
    def test_first_photo_after_empty_album_advances_manifest(
        self, require_settings, load_settings, send_messages, fetch_ids,
    ):
        self.state_path.write_text(json.dumps({
            "photo_ids": [],
            "photo_urls": [],
            "baseline_count": 0,
        }), encoding="utf-8")

        result = monitor.check_for_updates(state_path=self.state_path, recipients_path=self.recipients_path)

        self.assertEqual(result["new_photo_count"], 1)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["photo_ids"], ["first-photo"])
        self.assertEqual(len(state["photo_urls"]), 1)
        send_messages.assert_called_once()

    @patch.object(monitor, "fetch_album_photos", return_value=[
        {"id": "old", "url": "https://lh3.googleusercontent.com/pw/old"},
        {"id": "retry", "url": "https://lh3.googleusercontent.com/pw/retry"},
    ])
    @patch.object(monitor, "send_messages", side_effect=RuntimeError("SMTP unavailable"))
    @patch.object(monitor, "load_smtp_settings", return_value={"SMTP_FROM": "bot@example.com"})
    @patch.object(monitor, "require_sending_settings")
    def test_email_failure_keeps_new_photo_pending_for_retry(
        self, require_settings, load_settings, send_messages, fetch_photos,
    ):
        self.state_path.write_text(json.dumps({"photo_ids": ["old"], "seen_photo_ids": ["old"]}), encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "SMTP unavailable"):
            monitor.check_for_updates(state_path=self.state_path, recipients_path=self.recipients_path)

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIn("retry", state["photo_ids"])
        self.assertNotIn("retry", state["seen_photo_ids"])

    @patch.object(monitor, "fetch_album_photos", return_value=[
        {"id": "same", "url": "https://lh3.googleusercontent.com/pw/same"},
    ])
    @patch.object(monitor, "send_messages")
    def test_unchanged_album_does_not_email(self, send_messages, fetch_ids):
        self.state_path.write_text(json.dumps({"photo_ids": ["same"]}), encoding="utf-8")
        result = monitor.check_for_updates(state_path=self.state_path, recipients_path=self.recipients_path)
        self.assertEqual(result["new_photo_count"], 0)
        send_messages.assert_not_called()


if __name__ == "__main__":
    unittest.main()
