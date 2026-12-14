"""Private invitation and response records for loading-quality reviews."""

import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

STORE_PATH = Path(__file__).resolve().parent / ".loading_feedback"
CHOICES = {
    "old_active_issue": [
        ("active", "Actively progressing / 正在積極處理中", "Review progress at the next normal checkpoint."),
        ("waiting", "Waiting on another party / 等待其他人員或團隊回覆", "Track the dependency and follow up with the other party."),
        ("blocked", "Blocked; help needed / 遇到阻礙，需要協助", "Assign an escalation owner and review the blocker."),
        ("no_active_work", "No longer needs my active work / 不再需要我持續處理", "Verify status and ownership; correct loading if appropriate."),
        ("ownership", "Wrong owner or unsure / 負責人有誤或不確定", "Clarify who owns the issue."),
    ],
    "duplicate_issue_title": [
        ("same_work", "Same work / 相同工作", "Verify counting policy; correct duplicate loading and update the appropriate source records or request correction."),
        ("separate_work", "Separate work / 不同工作", "Confirm separate scope and update source records to distinguish the work."),
        ("unsure", "Unsure / 不確定", "Compare source records with the owner and clarify the relationship."),
    ],
}


def _write_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def create_invitation(findings, snapshot_time, store_path=STORE_PATH):
    eligible = [finding for finding in findings if finding.get("code") in CHOICES]
    if not eligible:
        return ""
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    _write_record(store_path / "invitations" / f"{digest}.json", {
        "created_at": now.isoformat(), "expires_at": (now + timedelta(days=90)).isoformat(),
        "snapshot_time": snapshot_time, "findings": findings,
        "review_code": eligible[0]["code"],
    })
    return token


def invitation_context(token, store_path=STORE_PATH):
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        raise ValueError("Invalid response link.")
    digest = hashlib.sha256(token.encode()).hexdigest()
    path = store_path / "invitations" / f"{digest}.json"
    if not path.is_file():
        raise ValueError("Response link not found. Please request a new notification.")
    record = json.loads(path.read_text(encoding="utf-8"))
    if datetime.fromisoformat(record["expires_at"]) < datetime.now(timezone.utc):
        raise ValueError("Response link expired. Please request a new notification.")
    return {**record, "choices": [
        {"value": value, "label": label, "management_action": action}
        for value, label, action in CHOICES[record["review_code"]]
    ]}


def save_response(token, reason, comment, store_path=STORE_PATH):
    context = invitation_context(token, store_path)
    choice = next((choice for choice in context["choices"] if choice["value"] == reason), None)
    if choice is None:
        raise ValueError("Choose a valid response.")
    if not isinstance(comment, str) or len(comment) > 1000:
        raise ValueError("Comments must be no longer than 1000 characters.")
    response_id = uuid4().hex
    _write_record(store_path / "responses" / f"{response_id}.json", {
        "response_id": response_id,
        "invitation_id": hashlib.sha256(token.encode()).hexdigest(),
        "responded_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_time": context["snapshot_time"], "findings": context["findings"],
        "review_code": context["review_code"], "reason": reason, "comment": comment.strip(),
        "suggested_management_action": choice["management_action"],
        "follow_up_status": "pending_review", "identity_method": "email_link_possession",
    })
    return {"response_id": response_id, "management_action": choice["management_action"]}