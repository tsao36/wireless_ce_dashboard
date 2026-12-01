"""Monitor the shared 2027 prize album and email the team about new photos."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)
LOG = logging.getLogger("prize_album_monitor")
DEFAULT_ALBUM_URL = "https://photos.app.goo.gl/nGhPx6gMRjqmHste7"
DEFAULT_PAGE_URL = "https://wireless-ce-dashboard.intel.com/prize_2027.html"
DEFAULT_STATE_PATH = ROOT / "cache" / "prize_album_state.json"
DEFAULT_RECIPIENTS_PATH = ROOT / "recipients.json"
PHOTO_URL_PATTERN = re.compile(r"https://lh3\.googleusercontent\.com/pw/([A-Za-z0-9_-]+)(?:=[^\"'\\\s<>)]*)?")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _photos_from_html(source: str) -> list[dict[str, str]]:
    photos = {
        match.group(1): f"https://lh3.googleusercontent.com/pw/{match.group(1)}"
        for match in PHOTO_URL_PATTERN.finditer(source)
    }
    return [{"id": photo_id, "url": photos[photo_id]} for photo_id in sorted(photos)]


def _photo_ids_from_html(source: str) -> list[str]:
    return [photo["id"] for photo in _photos_from_html(source)]


def fetch_album_photos(album_url: str, *, timeout: int = 60) -> list[dict[str, str]]:
    """Fetch stable photo IDs from the shared album, using Windows' working HTTP stack when available."""
    if os.name == "nt":
        script = r"""
$ErrorActionPreference = 'Stop'
$request = [Net.HttpWebRequest]::Create($env:PRIZE_ALBUM_URL)
$request.Method = 'GET'
$request.UserAgent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
$request.Timeout = 60000
$request.ReadWriteTimeout = 60000
$response = $request.GetResponse()
try {
    $reader = New-Object IO.StreamReader($response.GetResponseStream())
    try { [Console]::Out.Write($reader.ReadToEnd()) } finally { $reader.Dispose() }
} finally { $response.Dispose() }
"""
        environment = os.environ.copy()
        environment["PRIZE_ALBUM_URL"] = album_url
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout + 15,
            check=False,
            env=environment,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Album request failed: {result.stderr.strip()[:300]}")
        source = result.stdout
    else:
        request = urllib.request.Request(album_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            source = response.read().decode("utf-8", errors="replace")
    return _photos_from_html(source)


def fetch_album_photo_ids(album_url: str, *, timeout: int = 60) -> list[str]:
    return [photo["id"] for photo in fetch_album_photos(album_url, timeout=timeout)]


def load_recipients(path: Path = DEFAULT_RECIPIENTS_PATH) -> tuple[list[str], list[str]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    to_addresses = list(dict.fromkeys(_text(value) for value in payload.get("to", []) if "@" in _text(value)))
    cc_addresses = list(dict.fromkeys(_text(value) for value in payload.get("cc", []) if "@" in _text(value)))
    if not to_addresses:
        raise ValueError(f"No To recipients are configured in {path}.")
    return to_addresses, cc_addresses


def build_message(
    new_photo_count: int,
    *,
    album_url: str,
    page_url: str,
    sender: str,
    recipients: list[str],
    cc: list[str],
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = f"2027 PRIZE updated: {new_photo_count} new prize photo{'s' if new_photo_count != 1 else ''}"
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    if cc:
        message["Cc"] = ", ".join(cc)
    text = (
        f"New prize photos were added to the 2027 一番賞 collection.\n\n"
        f"View the team prize page:\n{page_url}\n\n"
        f"Open the full Google Photos album:\n{album_url}\n"
    )
    escaped_page = html.escape(page_url, quote=True)
    escaped_album = html.escape(album_url, quote=True)
    markup = f"""
    <html><body style="font-family:Segoe UI,Arial,sans-serif;color:#151c27">
      <h2 style="color:#8a6412;margin-bottom:8px">2027 PRIZE has been updated</h2>
      <p>{new_photo_count} new prize photo{'s' if new_photo_count != 1 else ''} {'were' if new_photo_count != 1 else 'was'} added to the year-end party collection.</p>
      <p><a href="{escaped_page}" style="color:#07518a;font-weight:700">View the 2027 PRIZE page</a></p>
      <p><a href="{escaped_album}" style="color:#07518a">Open the full Google Photos album</a></p>
      <p style="color:#59636b">More prizes will be added. Check the page for future updates.</p>
    </body></html>
    """
    message.set_content(text)
    message.add_alternative(markup, subtype="html")
    return message


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def _write_state(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")
    temporary.replace(path)


def check_for_updates(
    *,
    album_url: str = DEFAULT_ALBUM_URL,
    page_url: str = DEFAULT_PAGE_URL,
    state_path: Path = DEFAULT_STATE_PATH,
    recipients_path: Path = DEFAULT_RECIPIENTS_PATH,
    send_email: bool = True,
) -> dict[str, Any]:
    current_photos = fetch_album_photos(album_url)
    current_by_id = {_text(photo.get("id")): _text(photo.get("url")) for photo in current_photos if _text(photo.get("id"))}
    current_ids = sorted(current_by_id)
    state = _load_state(state_path)
    seen_ids = set(_text(value) for value in state.get("seen_photo_ids", state.get("photo_ids", [])) if _text(value))
    checked_at = datetime.now(timezone.utc).isoformat()
    new_ids = sorted(set(current_ids) - seen_ids)
    current_urls = [current_by_id[photo_id] for photo_id in current_ids]
    if not seen_ids and not state:
        _write_state(state_path, {
            "photo_ids": current_ids,
            "photo_urls": current_urls,
            "seen_photo_ids": current_ids,
            "baseline_count": len(current_ids),
            "last_checked_at": checked_at,
        })
        return {"baseline": True, "new_photo_count": 0, "photo_count": len(current_ids)}

    result = {"baseline": False, "new_photo_count": len(new_ids), "photo_count": len(current_ids)}
    all_seen_ids = sorted(seen_ids | set(current_ids))
    state.update(
        photo_ids=current_ids,
        photo_urls=current_urls,
        last_checked_at=checked_at,
    )
    if not new_ids:
        state["seen_photo_ids"] = all_seen_ids
        _write_state(state_path, state)
        return result

    # Publish the latest manifest before email delivery so recipients see the photos immediately.
    if "seen_photo_ids" not in state:
        state["seen_photo_ids"] = sorted(seen_ids)
    _write_state(state_path, state)
    if send_email:
        settings = load_smtp_settings()
        require_sending_settings(settings)
        recipients, cc = load_recipients(recipients_path)
        message = build_message(
            len(new_ids),
            album_url=album_url,
            page_url=page_url,
            sender=settings["SMTP_FROM"],
            recipients=recipients,
            cc=cc,
        )
        if send_messages([message], settings):
            raise RuntimeError("SMTP rejected the prize update notification.")
        state["last_notified_at"] = checked_at
    state["seen_photo_ids"] = all_seen_ids
    _write_state(state_path, state)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the Google Photos prize album for new photos and notify the team.")
    parser.add_argument("--album-url", default=os.environ.get("PRIZE_ALBUM_URL", DEFAULT_ALBUM_URL))
    parser.add_argument("--page-url", default=os.environ.get("PRIZE_PAGE_URL", DEFAULT_PAGE_URL))
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--recipients", type=Path, default=DEFAULT_RECIPIENTS_PATH)
    parser.add_argument("--dry-run", action="store_true", help="Detect new photos without sending or updating state.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    try:
        if args.dry_run:
            current_photos = fetch_album_photos(args.album_url)
            current_ids = {_text(photo.get("id")) for photo in current_photos if _text(photo.get("id"))}
            state = _load_state(args.state)
            previous_ids = set(state.get("seen_photo_ids", state.get("photo_ids", [])))
            result = {"baseline": not previous_ids, "new_photo_count": len(current_ids - previous_ids), "photo_count": len(current_ids)}
        else:
            result = check_for_updates(
                album_url=args.album_url,
                page_url=args.page_url,
                state_path=args.state,
                recipients_path=args.recipients,
            )
        LOG.info("Prize album check: %s", json.dumps(result, sort_keys=True))
        return 0
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        LOG.error("Prize album monitor failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
