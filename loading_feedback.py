"""Private invitation and response records for loading-quality reviews."""

import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

STORE_PATH = Path(__file__).resolve().parent / ".loading_feedback"
NO_REPLY_EXCLUSION_DAYS = 5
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


def create_invitation(
    findings,
    snapshot_time,
    store_path=STORE_PATH,
    *,
    no_reply_exclusion_days=NO_REPLY_EXCLUSION_DAYS,
):
    eligible = [finding for finding in findings if finding.get("code") in CHOICES]
    if not eligible:
        return ""
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    record = {
        "created_at": now.isoformat(), "expires_at": (now + timedelta(days=90)).isoformat(),
        "snapshot_time": snapshot_time, "findings": findings,
        "review_code": eligible[0]["code"],
    }
    if no_reply_exclusion_days and int(no_reply_exclusion_days) > 0:
        days = int(no_reply_exclusion_days)
        record["no_reply_exclusion_days"] = days
        record["no_reply_exclude_after"] = (now + timedelta(days=days)).isoformat()
    _write_record(store_path / "invitations" / f"{digest}.json", record)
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


def _engineer_key(value):
    key = " ".join(str(value).strip().lower().split())
    return {
        "jack lee": "jackx lee", "steven chen": "steven1 chen", "steven": "steven1 chen",
        "bingyue": "bingyue sun", "zou juan": "juan zou", "timdaway": "timdaway lai",
        "kj": "kj fang", "brenton": "brenton wu", "wesley": "wesley kuo",
        "yu-wei": "yu-wei chen", "henry su": "henryx su", "sam": "sam hsu",
    }.get(key, key)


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


def _parse_iso_utc(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compute_no_reply_exclusions(invitations, raw_responses, *, now=None):
    current_time = now if now is not None else datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)

    responded_canonical = set()
    responded_jira = set()
    responded_ips = set()
    responded_hsd = set()
    for record in raw_responses:
        for finding in record.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            key = _canonical_issue_key(finding)
            if key:
                responded_canonical.add(key)
            jira_id = _clean_id(finding.get("jira_id")).upper()
            if jira_id:
                responded_jira.add(jira_id)
            ips_case = _clean_id(finding.get("ips_case_number"))
            if ips_case:
                responded_ips.add(ips_case)
            hsd_id = _clean_id(finding.get("hsd_id"))
            if hsd_id:
                responded_hsd.add(hsd_id)

    earliest_by_key = {}
    for invitation in invitations:
        exclude_after = _parse_iso_utc(invitation.get("no_reply_exclude_after"))
        if exclude_after is None:
            continue
        invited_at = str(invitation.get("created_at") or "").strip()
        review_code = str(invitation.get("review_code") or "").strip()
        exclusion_days = int(invitation.get("no_reply_exclusion_days") or NO_REPLY_EXCLUSION_DAYS)
        for finding in invitation.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            canonical_key = _canonical_issue_key(finding)
            if not canonical_key:
                continue
            jira_id = _clean_id(finding.get("jira_id")).upper()
            ips_case = _clean_id(finding.get("ips_case_number"))
            hsd_id = _clean_id(finding.get("hsd_id"))
            existing = earliest_by_key.get(canonical_key)
            if existing is None or exclude_after < existing["exclude_after_dt"]:
                earliest_by_key[canonical_key] = {
                    "canonical_key": canonical_key,
                    "exclude_after_dt": exclude_after,
                    "excluded_after": exclude_after.isoformat(),
                    "invited_at": invited_at,
                    "exclusion_days": exclusion_days,
                    "review_code": review_code,
                    "jira_id": jira_id,
                    "ips_case_number": ips_case,
                    "hsd_id": hsd_id,
                    "owner": str(finding.get("owner") or "").strip(),
                    "title": str(finding.get("title") or "").strip(),
                }
            else:
                if jira_id and not existing["jira_id"]:
                    existing["jira_id"] = jira_id
                if ips_case and not existing["ips_case_number"]:
                    existing["ips_case_number"] = ips_case
                if hsd_id and not existing["hsd_id"]:
                    existing["hsd_id"] = hsd_id

    by_jira = {}
    by_ips = {}
    by_hsd = {}
    items = []
    for entry in earliest_by_key.values():
        if current_time < entry["exclude_after_dt"]:
            continue
        if (
            entry["canonical_key"] in responded_canonical
            or (entry["jira_id"] and entry["jira_id"] in responded_jira)
            or (entry["ips_case_number"] and entry["ips_case_number"] in responded_ips)
            or (entry["hsd_id"] and entry["hsd_id"] in responded_hsd)
        ):
            continue
        public_entry = {
            "reason": "no_reply_5d",
            "exclusion_days": entry["exclusion_days"],
            "invited_at": entry["invited_at"],
            "excluded_after": entry["excluded_after"],
            "review_code": entry["review_code"],
            "jira_id": entry["jira_id"],
            "ips_case_number": entry["ips_case_number"],
            "hsd_id": entry["hsd_id"],
            "owner": entry["owner"],
            "title": entry["title"],
        }
        items.append(public_entry)
        if entry["jira_id"]:
            by_jira[entry["jira_id"]] = public_entry
        if entry["ips_case_number"]:
            by_ips[entry["ips_case_number"]] = public_entry
        if entry["hsd_id"]:
            by_hsd[entry["hsd_id"]] = public_entry

    items.sort(key=lambda item: item["excluded_after"])
    return {
        "count": len(items),
        "items": items,
        "jira": by_jira,
        "ips": by_ips,
        "hsd": by_hsd,
    }


def load_no_reply_exclusions(store_path=STORE_PATH, *, now=None):
    """Return issues whose 5-day no-reply warning deadline has elapsed without a response."""
    store = Path(store_path)
    invitations = _read_json_records(store / "invitations")
    raw_responses = _read_json_records(store / "responses")
    return _compute_no_reply_exclusions(invitations, raw_responses, now=now)


def load_feedback_summary(store_path=STORE_PATH, *, now=None):
    """Aggregate loading quality review invitations and engineer responses."""
    store = Path(store_path)
    choice_map = _choice_lookup()
    invitations = _read_json_records(store / "invitations")
    raw_responses = _read_json_records(store / "responses")
    no_reply_exclusions = _compute_no_reply_exclusions(invitations, raw_responses, now=now)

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

    responded_canonical = set()
    responded_jira = set()
    responded_ips = set()
    responded_hsd = set()
    for entry in deduped_entries:
        canonical_key = _canonical_issue_key(entry)
        if canonical_key:
            responded_canonical.add(canonical_key)
        if entry.get("jira_id"):
            responded_jira.add(str(entry["jira_id"]).upper())
        if entry.get("ips_case_number"):
            responded_ips.add(str(entry["ips_case_number"]))
        if entry.get("hsd_id"):
            responded_hsd.add(str(entry["hsd_id"]))

    notification_counts = {}
    for invitation in invitations:
        review_code = str(invitation.get("review_code") or "").strip()
        if review_code not in CHOICES:
            continue
        owners = set()
        unresolved_keys = set()
        for finding in invitation.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            owner = str(finding.get("owner") or "").strip()
            if owner:
                owners.add(owner)
            canonical_key = _canonical_issue_key(finding)
            if not canonical_key:
                continue
            jira_id = _clean_id(finding.get("jira_id")).upper()
            ips_case = _clean_id(finding.get("ips_case_number"))
            hsd_id = _clean_id(finding.get("hsd_id"))
            if (
                canonical_key not in responded_canonical
                and (not jira_id or jira_id not in responded_jira)
                and (not ips_case or ips_case not in responded_ips)
                and (not hsd_id or hsd_id not in responded_hsd)
            ):
                unresolved_keys.add(canonical_key)
        for owner in owners:
            if unresolved_keys:
                key = _engineer_key(owner)
                notification_counts[key] = notification_counts.get(key, 0) + len(unresolved_keys)

    notification_by_engineer = {
        key: {"engineer": key, "sent_without_response": count}
        for key, count in sorted(notification_counts.items())
    }

    return {
        "summary": {
            "total_responses": len(raw_responses),
            "unique_issues_responded": len(unique_issue_keys),
            "old_active_responded": len(old_active_entries),
            "duplicate_responded": len(duplicate_entries),
            "invitations_total": len(invited_all),
            "old_active_invited": len(invited_old_active),
            "no_reply_excluded_count": no_reply_exclusions["count"],
            "notification_by_engineer": notification_by_engineer,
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
        "no_reply_exclusions": no_reply_exclusions,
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


def _recompute_row_excluding_no_reply(row, excluded_issues):
    if not excluded_issues:
        return dict(row)
    updated = dict(row)
    weight_delta = 0.0
    ips_delta = 0
    jira_delta = 0
    hsd_delta = 0
    cat_counts = dict(row.get("category_counts") or {}) if isinstance(row.get("category_counts"), dict) else None
    tech_counts = dict(row.get("technology_counts") or {}) if isinstance(row.get("technology_counts"), dict) else None

    for issue in excluded_issues:
        try:
            weight_delta += float(issue.get("issue_weight") or 0.0)
        except (TypeError, ValueError):
            pass
        source_type = str(issue.get("source_type") or "").strip().casefold()
        if source_type == "jira" or (not source_type and _clean_id(issue.get("jira_id"))):
            jira_delta += 1
        elif source_type == "hsd" or (not source_type and _clean_id(issue.get("hsd_id")) and not _clean_id(issue.get("ips_case_number"))):
            hsd_delta += 1
        else:
            ips_delta += 1
        if cat_counts is not None:
            category = str(issue.get("category") or "").strip()
            if category in cat_counts:
                cat_counts[category] = max(0, int(cat_counts[category] or 0) - 1)
        if tech_counts is not None:
            tech = str(issue.get("technology") or "").strip()
            if tech in tech_counts:
                tech_counts[tech] = max(0, int(tech_counts[tech] or 0) - 1)

    excluded_count = len(excluded_issues)
    if "active_uips" in updated and ips_delta:
        updated["active_uips"] = max(0, int(updated.get("active_uips") or 0) - ips_delta)
    if "jira" in updated and jira_delta:
        updated["jira"] = max(0, int(updated.get("jira") or 0) - jira_delta)
    if "active_hsd" in updated and hsd_delta:
        updated["active_hsd"] = max(0, int(updated.get("active_hsd") or 0) - hsd_delta)
    if "total" in updated:
        updated["total"] = max(0, int(updated.get("total") or 0) - excluded_count)
    if "weighted_loading_value" in updated and updated.get("weighted_loading_value") is not None:
        try:
            new_weight = max(0.0, round(float(updated["weighted_loading_value"]) - weight_delta, 2))
            updated["weighted_loading_value"] = new_weight
            if updated.get("weighted_loading") not in (None, ""):
                updated["weighted_loading"] = f"{new_weight:.2f}"
        except (TypeError, ValueError):
            pass
    if cat_counts is not None:
        updated["category_counts"] = cat_counts
    if tech_counts is not None:
        updated["technology_counts"] = tech_counts
    updated["excluded_no_reply_count"] = excluded_count
    return updated


def attach_loading_feedback(rows, feedback_summary=None, store_path=STORE_PATH, *, now=None):
    """Return rows with matching loading quality feedback attached and 5-day no-reply issues excluded."""
    summary = feedback_summary if feedback_summary is not None else load_feedback_summary(store_path, now=now)
    issue_feedback = summary.get("issue_feedback") or {}
    no_reply_exclusions = summary.get("no_reply_exclusions") or {}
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
        newly_excluded = []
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
                new_issue.pop("excluded_no_reply", None)
                new_issue.pop("no_reply_exclusion", None)
            else:
                new_issue.pop("loading_feedback", None)
                matched_exclusion = _match_issue_feedback(issue, no_reply_exclusions)
                if matched_exclusion is not None and not new_issue.get("is_stale"):
                    already_excluded = bool(new_issue.get("excluded_no_reply"))
                    new_issue["excluded_no_reply"] = True
                    new_issue["no_reply_exclusion"] = matched_exclusion
                    if not already_excluded:
                        newly_excluded.append(new_issue)
                else:
                    new_issue.pop("excluded_no_reply", None)
                    new_issue.pop("no_reply_exclusion", None)
            new_details.append(new_issue)
        new_row = _recompute_row_excluding_no_reply(row, newly_excluded)
        new_row["issue_details"] = new_details
        attached_rows.append(new_row)
    return attached_rows