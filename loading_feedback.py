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


def _clean_id(value):
    text = str(value or "").strip()
    return "" if text.casefold() in {"", "na", "n/a", "none", "null"} else text


def _canonical_issue_key(item):
    jira_id = _clean_id(item.get("jira_id")).upper()
    if jira_id:
        return f"jira:{jira_id}"
    ips_case = _clean_id(item.get("ips_case_number"))
    if ips_case:
        return f"ips:{ips_case}"
    hsd_id = _clean_id(item.get("hsd_id"))
    if hsd_id:
        return f"hsd:{hsd_id}"
    owner = str(item.get("owner") or "").strip().casefold()
    title = str(item.get("title") or item.get("ips_title") or "").strip().casefold()
    return f"title:{owner}|{title}" if (owner or title) else ""


def _issue_display_key(item):
    jira_id = _clean_id(item.get("jira_id"))
    if jira_id:
        return jira_id
    ips_case = _clean_id(item.get("ips_case_number"))
    if ips_case:
        return f"IPS {ips_case}"
    hsd_id = _clean_id(item.get("hsd_id"))
    if hsd_id:
        return f"HSD {hsd_id}"
    return str(item.get("title") or item.get("ips_title") or "Unknown issue").strip()[:48]


def _choice_lookup():
    lookup = {}
    for review_code, choices in CHOICES.items():
        lookup[review_code] = {
            value: {"label": label, "management_action": action}
            for value, label, action in choices
        }
    return lookup


def _read_json_records(directory):
    if not directory.is_dir():
        return []
    records = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _aggregate_reason_buckets(review_code, entries, choice_map):
    total = len(entries)
    buckets = {}
    ordered_codes = [value for value, _, _ in CHOICES.get(review_code, [])]
    for value, label, action in CHOICES.get(review_code, []):
        buckets[value] = {
            "reason": value,
            "label": label,
            "management_action": action,
            "count": 0,
            "share_pct": 0.0,
            "engineers": set(),
            "recent_comments": [],
        }
    for entry in entries:
        reason = str(entry.get("reason") or "").strip() or "other"
        if reason not in buckets:
            info = choice_map.get(review_code, {}).get(reason, {})
            buckets[reason] = {
                "reason": reason,
                "label": info.get("label", reason),
                "management_action": info.get("management_action", entry.get("suggested_management_action", "")),
                "count": 0,
                "share_pct": 0.0,
                "engineers": set(),
                "recent_comments": [],
            }
            ordered_codes.append(reason)
        bucket = buckets[reason]
        bucket["count"] += 1
        owner = str(entry.get("owner") or "").strip()
        if owner:
            bucket["engineers"].add(owner)
        comment = str(entry.get("comment") or "").strip()
        if comment:
            bucket["recent_comments"].append({
                "issue_key": _issue_display_key(entry),
                "owner": owner,
                "comment": comment,
                "responded_at": entry.get("responded_at", ""),
            })

    result = []
    order_index = {code: idx for idx, code in enumerate(ordered_codes)}
    for code, bucket in buckets.items():
        engineers = sorted(bucket["engineers"])
        comments = sorted(
            bucket["recent_comments"],
            key=lambda item: str(item.get("responded_at") or ""),
            reverse=True,
        )[:3]
        result.append({
            "reason": code,
            "label": bucket["label"],
            "management_action": bucket["management_action"],
            "count": bucket["count"],
            "share_pct": round((bucket["count"] / total) * 100.0, 1) if total else 0.0,
            "engineers": engineers,
            "engineer_count": len(engineers),
            "recent_comments": comments,
        })
    result.sort(key=lambda item: (-item["count"], order_index.get(item["reason"], 999)))
    return result


def load_feedback_summary(store_path=STORE_PATH):
    """Aggregate loading quality review invitations and engineer responses."""
    store = Path(store_path)
    choice_map = _choice_lookup()
    invitations = _read_json_records(store / "invitations")
    raw_responses = _read_json_records(store / "responses")

    invited_all = set()
    invited_old_active = set()
    for invitation in invitations:
        review_code = str(invitation.get("review_code") or "").strip()
        for finding in invitation.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            key = _canonical_issue_key(finding)
            if not key:
                continue
            invited_all.add((key, review_code))
            if review_code == "old_active_issue":
                invited_old_active.add(key)

    sorted_responses = sorted(
        raw_responses,
        key=lambda item: str(item.get("responded_at") or ""),
    )

    latest_by_issue_and_code = {}
    latest_by_jira = {}
    latest_by_ips = {}
    latest_by_hsd = {}

    for record in sorted_responses:
        review_code = str(record.get("review_code") or "").strip()
        reason = str(record.get("reason") or "").strip()
        choice_info = choice_map.get(review_code, {}).get(reason, {})
        reason_label = choice_info.get("label", reason)
        responded_at = str(record.get("responded_at") or "").strip()
        comment = str(record.get("comment") or "").strip()
        management_action = str(record.get("suggested_management_action") or choice_info.get("management_action") or "").strip()
        follow_up_status = str(record.get("follow_up_status") or "pending_review").strip()
        response_id = str(record.get("response_id") or "").strip()

        for finding in record.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            canonical_key = _canonical_issue_key(finding)
            if not canonical_key:
                continue
            jira_id = _clean_id(finding.get("jira_id"))
            ips_case = _clean_id(finding.get("ips_case_number"))
            hsd_id = _clean_id(finding.get("hsd_id"))
            entry = {
                "response_id": response_id,
                "responded_at": responded_at,
                "review_code": review_code,
                "reason": reason,
                "reason_label": reason_label,
                "comment": comment,
                "suggested_management_action": management_action,
                "follow_up_status": follow_up_status,
                "owner": str(finding.get("owner") or "").strip(),
                "source_type": str(finding.get("source_type") or "").strip(),
                "ips_case_number": ips_case,
                "jira_id": jira_id,
                "hsd_id": hsd_id,
                "title": str(finding.get("title") or "").strip(),
                "source_url": _clean_id(finding.get("source_url")),
                "category": str(finding.get("category") or "").strip(),
                "created": str(finding.get("created") or "").strip(),
                "issue_weight": finding.get("issue_weight"),
                "age_days": finding.get("age_days"),
            }
            latest_by_issue_and_code[(canonical_key, review_code)] = entry
            if jira_id:
                latest_by_jira[jira_id.upper()] = entry
            if ips_case:
                latest_by_ips[ips_case] = entry
            if hsd_id:
                latest_by_hsd[hsd_id] = entry

    deduped_entries = sorted(
        latest_by_issue_and_code.values(),
        key=lambda item: str(item.get("responded_at") or ""),
        reverse=True,
    )
    old_active_entries = [item for item in deduped_entries if item.get("review_code") == "old_active_issue"]
    duplicate_entries = [item for item in deduped_entries if item.get("review_code") == "duplicate_issue_title"]

    old_active_reasons = _aggregate_reason_buckets("old_active_issue", old_active_entries, choice_map)
    duplicate_reasons = _aggregate_reason_buckets("duplicate_issue_title", duplicate_entries, choice_map)
    top_reason = None
    if old_active_reasons and old_active_reasons[0]["count"] > 0:
        first = old_active_reasons[0]
        top_reason = {
            "reason": first["reason"],
            "label": first["label"],
            "count": first["count"],
            "share_pct": first["share_pct"],
        }

    unique_issue_keys = {key for key, _ in latest_by_issue_and_code}
    latest_responded_at = deduped_entries[0]["responded_at"] if deduped_entries else ""

    return {
        "summary": {
            "total_responses": len(raw_responses),
            "unique_issues_responded": len(unique_issue_keys),
            "old_active_responded": len(old_active_entries),
            "duplicate_responded": len(duplicate_entries),
            "invitations_total": len(invited_all),
            "old_active_invited": len(invited_old_active),
            "top_reason": top_reason,
            "latest_responded_at": latest_responded_at,
        },
        "old_active_reasons": old_active_reasons,
        "duplicate_reasons": duplicate_reasons,
        "responses": deduped_entries,
        "issue_feedback": {
            "jira": latest_by_jira,
            "ips": latest_by_ips,
            "hsd": latest_by_hsd,
        },
    }


def _match_issue_feedback(issue, issue_feedback):
    jira_map = issue_feedback.get("jira") or {}
    ips_map = issue_feedback.get("ips") or {}
    hsd_map = issue_feedback.get("hsd") or {}

    jira_id = _clean_id(issue.get("jira_id")).upper()
    if jira_id and jira_id in jira_map:
        return jira_map[jira_id]
    ips_case = _clean_id(issue.get("ips_case_number"))
    if ips_case and ips_case in ips_map:
        return ips_map[ips_case]
    hsd_candidates = []
    primary_hsd = _clean_id(issue.get("hsd_id"))
    if primary_hsd:
        hsd_candidates.append(primary_hsd)
    for raw_hsd in issue.get("hsd_ids") or []:
        cleaned = _clean_id(raw_hsd)
        if cleaned and cleaned not in hsd_candidates:
            hsd_candidates.append(cleaned)
    for hsd_id in hsd_candidates:
        if hsd_id in hsd_map:
            return hsd_map[hsd_id]
    return None


def attach_loading_feedback(rows, feedback_summary=None, store_path=STORE_PATH):
    """Return rows with matching loading quality feedback attached to each bug."""
    summary = feedback_summary if feedback_summary is not None else load_feedback_summary(store_path)
    issue_feedback = summary.get("issue_feedback") or {}
    attached_rows = []
    for row in rows or []:
        if not isinstance(row, dict):
            attached_rows.append(row)
            continue
        details = row.get("issue_details")
        if not isinstance(details, list):
            attached_rows.append(dict(row))
            continue
        new_details = []
        for issue in details:
            if not isinstance(issue, dict):
                new_details.append(issue)
                continue
            matched = _match_issue_feedback(issue, issue_feedback)
            new_issue = dict(issue)
            if matched is not None:
                new_issue["loading_feedback"] = {
                    "review_code": matched["review_code"],
                    "reason": matched["reason"],
                    "reason_label": matched["reason_label"],
                    "comment": matched["comment"],
                    "responded_at": matched["responded_at"],
                    "suggested_management_action": matched["suggested_management_action"],
                    "follow_up_status": matched["follow_up_status"],
                    "age_days": matched.get("age_days"),
                }
            else:
                new_issue.pop("loading_feedback", None)
            new_details.append(new_issue)
        new_row = dict(row)
        new_row["issue_details"] = new_details
        attached_rows.append(new_row)
    return attached_rows