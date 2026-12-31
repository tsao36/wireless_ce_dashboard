"""Serve the latest weighted team loading snapshot."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import smtplib
import subprocess
import sys
import threading
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from xml.etree import ElementTree as ET

import psycopg2
from dotenv import load_dotenv
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from psycopg2 import sql
from psycopg2.pool import ThreadedConnectionPool

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)

from APIs import Sherlock
import issue_category_model as category_model
from engineer_reviews import ConflictError, ReviewWorkspace, name_key
from loading_feedback import attach_loading_feedback, invitation_context, load_feedback_summary, save_response
from handsfree_case_reader_handoff.case_domain_reader import (
    CaseDomainReader,
    customer_is_pending,
    normalize_comments,
)
from yearly_issue_dashboard import (
    aggregate_yearly_records,
    closed_unpromoted_ips_records,
    filter_oem_view_records,
    turnaround_issue_records,
    yearly_weight_rows,
    TURNAROUND_DURATION_FIELDS,
)

try:
    import snowflake.connector as snowflake_connector
except Exception:
    snowflake_connector = None

SNAPSHOT_PATH = Path(os.environ.get("OFFLOAD_LOADING_SNAPSHOT_FILE", "team_loading_latest.json"))
if not SNAPSHOT_PATH.is_absolute():
    SNAPSHOT_PATH = ROOT / SNAPSHOT_PATH
ACTIVITY_WORKBOOK_PATH = Path(os.environ.get("CFE_ACTIVITY_WORKBOOK_FILE", str(ROOT / "CFE work overview.xlsx")))
if not ACTIVITY_WORKBOOK_PATH.is_absolute():
    ACTIVITY_WORKBOOK_PATH = ROOT / ACTIVITY_WORKBOOK_PATH
ACTIVITY_WORKBOOK_USER = os.environ.get("CFE_ACTIVITY_WORKBOOK_USER", "").strip()
ACTIVITY_WORKBOOK_PASSWORD = os.environ.get("CFE_ACTIVITY_WORKBOOK_PASSWORD", "")
ACTIVITY_WORKBOOK_URL = os.environ.get("CFE_ACTIVITY_WORKBOOK_URL", "").strip()
REVIEW_DATA_PATH = ROOT / ".engineer_reviews"
REVIEW_WORKSPACE = None
REVIEW_INIT_LOCK = threading.Lock()
ACTIVITY_CACHE: dict = {"key": None, "payload": None, "checked_at": 0.0, "refreshing": False}
ACTIVITY_LOCK = threading.Lock()
# Checking the workbook on the network share costs ~1s, so only look for changes this often.
ACTIVITY_CHECK_SECONDS = 60
ACTIVITY_WORKBOOK_CACHE_PATH = ROOT / "cache" / "CFE work overview.xlsx"
ACTIVITY_WORKBOOK_REFRESH_HOURS = float(os.environ.get("CFE_ACTIVITY_WORKBOOK_REFRESH_HOURS", "6"))
PRIZE_ALBUM_STATE_PATH = ROOT / "cache" / "prize_album_state.json"
PRIZE_LIKES_PATH = ROOT / "cache" / "prize_likes.json"
PRIZE_LIKES_LOCK = threading.Lock()
AVATAR_NON_USE_DIR = Path(
    os.environ.get("AVATAR_NON_USE_REASONS_DIR", str(ROOT / "cache" / "avatar_non_use_reasons"))
)
if not AVATAR_NON_USE_DIR.is_absolute():
    AVATAR_NON_USE_DIR = ROOT / AVATAR_NON_USE_DIR
AVATAR_NON_USE_LOCK = threading.Lock()
AVATAR_NON_USE_REASONS = (
    ("missing_skill", "No matching skill.md for this domain/issue"),
    ("skill_inaccurate", "Existing skill.md gave unhelpful or inaccurate analysis"),
    ("auto_apply_failed", "AVATAR did not auto-trigger or failed to run"),
    ("insufficient_debug_data", "Insufficient debug data / waiting on customer logs"),
    ("unsupported_log_format", "Unsupported log or attachment format"),
    ("simple_or_known_issue", "Known/trivial issue — faster to handle manually"),
    ("non_technical_or_admin", "Non-technical, process, or customer-info-only case"),
    ("forgot_or_habit", "Forgot to run AVATAR / manual workflow habit"),
    ("tool_access_or_slow", "AVATAR unavailable, too slow, or access issue"),
    ("other", "Other (see note)"),
)
AVATAR_NON_USE_REASON_MAP = dict(AVATAR_NON_USE_REASONS)
AVATAR_INELIGIBLE_REASON_CODES = frozenset({"insufficient_debug_data", "non_technical_or_admin"})
AVATAR_WAITING_LOGS_REASON_CODE = "insufficient_debug_data"
AVATAR_LEGACY_REASON_ALIASES = {"no_logs_or_unsupported": "insufficient_debug_data"}
AVATAR_RESULT_FEEDBACK_DIR = Path(
    os.environ.get("AVATAR_RESULT_FEEDBACK_DIR", str(ROOT / "cache" / "avatar_result_feedback"))
)
if not AVATAR_RESULT_FEEDBACK_DIR.is_absolute():
    AVATAR_RESULT_FEEDBACK_DIR = ROOT / AVATAR_RESULT_FEEDBACK_DIR
AVATAR_RESULT_FEEDBACK_LOCK = threading.Lock()
AVATAR_RESULT_USEFUL_CODE = "useful"
AVATAR_RESULT_PARTIAL_CODE = "partial"
AVATAR_RESULT_NOT_USEFUL_CODE = "not_useful"
AVATAR_RESULT_FEEDBACK_OPTIONS = (
    (AVATAR_RESULT_USEFUL_CODE, "Useful — identified root cause or saved significant triage time"),
    (AVATAR_RESULT_PARTIAL_CODE, "Partially useful — right direction, but needed manual deep-dive"),
    (AVATAR_RESULT_NOT_USEFUL_CODE, "Not useful — wrong conclusion, missed key evidence, or unhelpful"),
)
AVATAR_RESULT_FEEDBACK_MAP = dict(AVATAR_RESULT_FEEDBACK_OPTIONS)
AVATAR_RESULT_FEEDBACK_LEGACY_ALIASES = {
    "result_useful": AVATAR_RESULT_USEFUL_CODE,
    "result_not_ideal": AVATAR_RESULT_NOT_USEFUL_CODE,
}
AVATAR_RESULT_NEEDS_IMPROVEMENT_CODES = frozenset({
    AVATAR_RESULT_PARTIAL_CODE,
    AVATAR_RESULT_NOT_USEFUL_CODE,
})
AVATAR_RESULT_FAILURE_REASONS = (
    ("missing_skill", "Missing skill.md coverage (need a new skill)"),
    ("inaccurate_skill", "Inaccurate or incomplete skill.md logic"),
    ("missed_log_evidence", "Missed key evidence in logs"),
    ("log_parse_failure", "Log or attachment parse failure"),
    ("wrong_root_cause", "Wrong root cause / hallucination"),
    ("too_generic", "Too generic (no actionable next step)"),
    ("other", "Other (see note)"),
)
AVATAR_RESULT_FAILURE_REASON_MAP = dict(AVATAR_RESULT_FAILURE_REASONS)
AVATAR_SKILL_OPTIONS = (
    "Connection Flow",
    "Regulatory Country Code Determination",
    "BIOS DSM Configuration",
    "Disconnection",
    "Resume_connection_setup_time_analysis",
    "Assert Code Analysis",
    "WFD P2P Flow",
    "SoftAP Supported Channels",
    "TAS Settings Check",
    "SoftAP_flow",
    "Roaming Analysis",
    "P2P PIE Supported-Channel Query",
    "PPAG Settings Check",
    "OEM Tool DRTU Check",
    "OEM Tool CITU Check",
    "WiFi Sensing Proximity Proxy Init and Status",
    "GLAI",
    "No matching skill (new skill needed)",
    "Other",
)
AVATAR_WEEKLY_BRIEFING_PATH = Path(
    os.environ.get("AVATAR_WEEKLY_BRIEFING_PATH", str(ROOT / "cache" / "avatar_weekly_briefing_latest.json"))
)
if not AVATAR_WEEKLY_BRIEFING_PATH.is_absolute():
    AVATAR_WEEKLY_BRIEFING_PATH = ROOT / AVATAR_WEEKLY_BRIEFING_PATH
# Only local copies can be served by the static handler; resolving a UNC path is a slow network call.
BLOCKED_STATIC_PATHS = {
    path.resolve()
    for path in (ACTIVITY_WORKBOOK_PATH, ACTIVITY_WORKBOOK_CACHE_PATH)
    if not str(path).startswith("\\\\")
}
CURRENT_YEAR = datetime.now().year
YEARLY_DB_POOL: ThreadedConnectionPool | None = None
YEARLY_DB_POOL_LOCK = threading.Lock()
HISTORY_PATH = Path(os.environ.get("OFFLOAD_LOADING_HISTORY_DIR", str(ROOT / "loading_history")))
if not HISTORY_PATH.is_absolute():
    HISTORY_PATH = ROOT / HISTORY_PATH
WEIGHT_MAP_PATH = ROOT / "issue_category_weights.json"
BATCH_PATH = ROOT / "run_offload_loading_summary_daily.bat"
RESTART_SCRIPT_PATH = ROOT / "restart_dashboard.ps1"
RESTART_COOLDOWN = timedelta(minutes=2)
RESTART_REQUESTED_AT: datetime | None = None
RUN_LOCK = threading.Lock()
RUN_PROCESS: subprocess.Popen[bytes] | None = None
RUN_STARTED_AT: str | None = None
RUN_FINISHED_AT: str | None = None
RUN_RETURN_CODE: int | None = None
LOADING_REFRESH_SECONDS = 600
FIELD_ISSUE_TABLE = "ips_jira_bugs_v2"
FIELD_ISSUE_KEYWORD = "field issue"
FIELD_OFFLOAD_BUCKET = ROOT / "cache" / "field_issue_offload.sqlite3"
FIELD_OFFLOAD_HISTORY = ROOT / "field_issue_offload_history.json"
FIELD_OFFLOAD_HISTORY_LOCK = threading.Lock()
SYSTEM_OFFLOAD_HISTORY = Path(os.environ.get("OFFLOAD_HISTORY_FILE", str(ROOT / "offload_reassignment_history.json")))
if not SYSTEM_OFFLOAD_HISTORY.is_absolute():
    SYSTEM_OFFLOAD_HISTORY = ROOT / SYSTEM_OFFLOAD_HISTORY
TEAM_LOADING_TEST_TABLE = "ips_jira_bugs_v2"
# Issues created before this year were never migrated to ips_jira_bugs_v2.
LEGACY_ISSUE_TABLE = "ips_jira_bugs"
LEGACY_ISSUE_CUTOFF_YEAR = 2026
YEARLY_ISSUE_MIN_YEAR = 2023
FIELD_ISSUE_DETAIL_COLUMNS = (
    "ips_case_number",
    "ips_title",
    "ips_status",
    "ips_url",
    "jira_id",
    "jira_summary",
    "jira_status",
    "jira_url",
    "customer",
)
YEARLY_ISSUE_COLUMNS = (
    "ips_created_date",
    "ips_closed_date",
    "jira_created_date",
    "engineer",
    "customer",
    "reporter",
    "jira_assignee",
    "ips_case_number",
    "ips_jira_promo_status",
    "is_ips_promoted_to_jira",
    "ips_jira_id",
    "ips_sub_status",
    "ips_status",
    "ips_title",
    "ips_last_modified_days",
    "ips_last_modified_date",
    "ips_open_days",
    "jira_id",
    "jira_summary",
    "jira_status",
    "jira_is_sw_change",
    "jira_state_reason",
    "jira_team",
    "jira_found_by",
    "bug_status_custom",
    *TURNAROUND_DURATION_FIELDS,
    "hsd_id",
    "hsd_promoted_id",
    "hsd_status_reason",
    "hsd_owner",
    "hsd_submitted_date",
    "hsd_title",
    "bug_project",
    "technology",
)
CATEGORY_TUNING_DIR = Path(
    os.environ.get(
        "CATEGORY_TUNING_DIR",
        str(ROOT.parents[1] / "jira_ips_tat_HP" / "jira_tat" / "jira_customer_tat" / "jobs" / "01_issue_category_tuning"),
    )
)
_TUNING_MODEL_PATH = CATEGORY_TUNING_DIR / "models" / "issue_category_model.joblib"
CATEGORY_MODEL_PATH = _TUNING_MODEL_PATH if _TUNING_MODEL_PATH.is_file() else ROOT / "models" / "issue_category_model.joblib"
CATEGORY_METRICS_PATH = CATEGORY_TUNING_DIR / "models" / "issue_category_model_metrics.json"
CATEGORY_CONFIG_PATH = CATEGORY_TUNING_DIR / "bug_category_config.json"
# Saved into CFE_input so the weekly tuning/retrain jobs pick team reviews up as training rows.
CATEGORY_REVIEW_PATH = Path(
    os.environ.get(
        "CATEGORY_REVIEW_FILE",
        str(
            CATEGORY_TUNING_DIR / "CFE_input" / "dashboard_cfe_reviews.csv"
            if (CATEGORY_TUNING_DIR / "CFE_input").is_dir()
            else ROOT / "category_reviews" / "dashboard_cfe_reviews.csv"
        ),
    )
)
CATEGORY_REVIEW_COLUMNS = (
    "issue_key",
    "jira_id",
    "hsd_id",
    "is_valid_wireless_issue",
    "ips_title",
    "ips_description",
    "predicted_category",
    "technology",
    "human_category",
    "ips_case_number",
    "verdict",
    "llm_category",
    "llm2_category",
    "case_reader_category",
    "reviewer",
    "reviewed_at",
)
CATEGORY_LOCK = threading.Lock()
CATEGORY_CACHE: dict = {
    "model_mtime": None,
    "bundle": None,
    "predictions": {},
    "queue": {},
    "reviewers": set(),
    # case number -> IPS description + environment details text; kept out of the queue so the page payload stays small.
    "details": {},
}
IPS_DETAIL_MAX_CHARS = 3000
# The structured model passed the matched detail-slice gate; legacy bundles still ignore these details.
CATEGORY_ML_USE_DETAILS = os.environ.get("CATEGORY_ML_USE_DETAILS", "1").strip().lower() in ("1", "true", "yes")
IPS_PROXY_LOCK = threading.Lock()
CATEGORY_QUEUE_STATE: dict = {"loaded_at": 0.0, "refreshing": False}
CATEGORY_QUEUE_LOCK = threading.Lock()
# The issue query takes ~3s; serve the last result and refresh it in the background after this many seconds.
CATEGORY_QUEUE_MAX_AGE = 300
LLM_CACHE_PATH = ROOT / "cache" / "category_llm_predictions.json"
GOLDEN_BENCHMARK_PATH = ROOT / "cache" / "category_golden_benchmark.json"
LLM_COMPARE_MODEL = os.environ.get("GNAI_COMPARE_MODEL", "gpt-5.6-luna").strip()
LLM_LOCK = threading.Lock()
# "llm" uses GNAI_MODEL; "llm2" uses GNAI_COMPARE_MODEL so the page can compare two LLMs.
LLM_SLOTS: dict[str, dict] = {
    slot: {"running": False, "done": 0, "total": 0, "failed": 0, "predictions": None, "error": "", "failed_at": None, "cache_path": path}
    for slot, path in (("llm", LLM_CACHE_PATH), ("llm2", ROOT / "cache" / "category_llm2_predictions.json"))
}
REVIEW_SUMMARY_KEYS = (
    "human_category", "verdict", "llm_category", "llm2_category", "case_reader_category",
    "is_valid_wireless_issue", "reviewer", "reviewed_at"
)
LLM_RETRY_AFTER = timedelta(minutes=30)
CASE_READER_CACHE_PATH = ROOT / "cache" / "case_domain_reader_predictions.json"
CASE_READER_RUN_STATE_PATH = ROOT / "cache" / "case_domain_reader_run_state.json"
JIRA_OWNERSHIP_CACHE_PATH = ROOT / "cache" / "jira_ownership_predictions.json"
JIRA_OWNERSHIP_REFRESH_SECONDS = 600
JIRA_OWNERSHIP_LOCK = threading.Lock()
JIRA_OWNERSHIP_STATE: dict[str, object] = {"running": False, "keys": "", "last_started": 0.0}
CASE_READER_PROMPT_VERSION = "checklist_rev1_0_v9_customer_commitment"
CASE_READER_RETRY_AFTER = timedelta(minutes=30)
CASE_READER_TIMEOUT_SECONDS = max(90.0, category_model._LLM_TIMEOUT_SECONDS)
CASE_READER_LOCK = threading.Lock()
CASE_READER_STATE: dict = {
    "running": False,
    "done": 0,
    "total": 0,
    "failed": 0,
    "error": "",
    "failed_at": None,
    "predictions": {},
    "queue_signature": "",
    "pending_queue": {},
}
_CASE_READER: CaseDomainReader | None = None
_CASE_READER_INSTANCE_LOCK = threading.Lock()
LLM_MAX_CONSECUTIVE_FAILURES = 8


def _workbook_value(value: object) -> object:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    return value


def _is_current_year(value: object) -> bool:
    return bool(re.search(rf"(?<!\d){CURRENT_YEAR}(?!\d)", str(value or "")))


def _activity_category(sheet_name: str, headers: tuple[object, ...]) -> str:
    name = sheet_name.casefold()
    if any(term in name for term in ("budget", "shopping", "expense")):
        return "Budget & purchasing"
    if any(term in name for term in ("training", "skill", "evaluation")):
        return "Learning & skills"
    if (
        any(term in name for term in ("meeting", "rotation", "schedule", "presentation"))
        or (headers and str(headers[0]).casefold() == "ww/time")
    ):
        return "Schedules & events"
    if any(term in name for term in ("task", "project", "feature", "rnr")):
        return "Projects & tasks"
    return "Team reference"


def _ensure_activity_workbook() -> Path:
    is_network_path = str(ACTIVITY_WORKBOOK_PATH).startswith("\\\\")
    try:
        if ACTIVITY_WORKBOOK_PATH.is_file():
            return ACTIVITY_WORKBOOK_PATH
    except OSError:
        if not is_network_path:
            raise
    if is_network_path:
        _connect_network_workbook()
    if ACTIVITY_WORKBOOK_PATH.is_file():
        return ACTIVITY_WORKBOOK_PATH
    if not ACTIVITY_WORKBOOK_URL:
        raise FileNotFoundError(ACTIVITY_WORKBOOK_PATH.name)

    cache_path = ACTIVITY_WORKBOOK_CACHE_PATH
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_is_fresh = cache_path.is_file() and (
        datetime.now().timestamp() - cache_path.stat().st_mtime < ACTIVITY_WORKBOOK_REFRESH_HOURS * 3600
    )
    if cache_is_fresh:
        return cache_path

    request = urllib.request.Request(
        ACTIVITY_WORKBOOK_URL,
        headers={"User-Agent": "Wireless-CFE-Dashboard/1.0"},
    )
    temp_path = cache_path.with_suffix(".tmp")
    try:
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                content = response.read(50 * 1024 * 1024 + 1)
        except urllib.error.HTTPError:
            content = b""
        if not content.startswith(b"PK"):
            content = _download_sharepoint_via_graph(ACTIVITY_WORKBOOK_URL)
        if len(content) > 50 * 1024 * 1024:
            raise ValueError("Workbook exceeds the 50 MB download limit.")
        temp_path.write_bytes(content)
        os.replace(temp_path, cache_path)
        return cache_path
    except (OSError, urllib.error.URLError, ValueError) as exc:
        temp_path.unlink(missing_ok=True)
        if cache_path.is_file():
            return cache_path
        raise FileNotFoundError(f"Unable to download workbook from SharePoint: {exc}") from exc


def _connect_network_workbook() -> None:
    if not ACTIVITY_WORKBOOK_USER or not ACTIVITY_WORKBOOK_PASSWORD:
        return
    match = re.match(r"^(\\\\[^\\]+\\[^\\]+)", str(ACTIVITY_WORKBOOK_PATH))
    if not match:
        raise ValueError("CFE_ACTIVITY_WORKBOOK_FILE is not a valid UNC path.")
    result = subprocess.run(
        [
            "net",
            "use",
            match.group(1),
            f"/user:{ACTIVITY_WORKBOOK_USER}",
            ACTIVITY_WORKBOOK_PASSWORD,
            "/persistent:no",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 and not ACTIVITY_WORKBOOK_PATH.is_file():
        raise ValueError(f"Unable to connect to workbook share ({result.returncode}).")


def _download_sharepoint_via_graph(share_url: str) -> bytes:
    tenant = os.environ.get("AZURE_TENANT_ID", "").strip()
    client_id = os.environ.get("AZURE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GRAPH_CLIENT_SECRET", "").strip()
    if not all((tenant, client_id, client_secret)):
        raise ValueError("SharePoint requires AZURE_TENANT_ID, AZURE_CLIENT_ID, and GRAPH_CLIENT_SECRET.")

    token_request = urllib.request.Request(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data=(
            f"client_id={quote(client_id)}&"
            f"client_secret={quote(client_secret)}&"
            "scope=https%3A%2F%2Fgraph.microsoft.com%2F.default&"
            "grant_type=client_credentials"
        ).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(token_request, timeout=30) as response:
        token_payload = json.loads(response.read().decode("utf-8"))
    access_token = token_payload.get("access_token")
    if not access_token:
        raise ValueError("Microsoft Graph did not return an access token.")

    share_id = "u!" + base64.urlsafe_b64encode(share_url.encode("utf-8")).decode("ascii").rstrip("=")
    content_request = urllib.request.Request(
        f"https://graph.microsoft.com/v1.0/shares/{share_id}/driveItem/content",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urllib.request.urlopen(content_request, timeout=60) as response:
        content = response.read(50 * 1024 * 1024 + 1)
    if not content.startswith(b"PK"):
        raise ValueError("Microsoft Graph returned a non-Excel response.")
    return content


def _refresh_activity_workbook() -> None:
    try:
        _load_activity_workbook(background=True)
    except Exception as exc:
        print(f"[dashboard] Activity workbook refresh failed ({type(exc).__name__}); keeping previous data.")
    finally:
        with ACTIVITY_LOCK:
            ACTIVITY_CACHE["checked_at"] = datetime.now().timestamp()
            ACTIVITY_CACHE["refreshing"] = False


def _load_activity_workbook(force: bool = False, background: bool = False) -> dict:
    now = datetime.now().timestamp()
    with ACTIVITY_LOCK:
        if not force and not background and ACTIVITY_CACHE["payload"]:
            if now - ACTIVITY_CACHE["checked_at"] >= ACTIVITY_CHECK_SECONDS and not ACTIVITY_CACHE["refreshing"]:
                ACTIVITY_CACHE["refreshing"] = True
                threading.Thread(target=_refresh_activity_workbook, daemon=True).start()
            return ACTIVITY_CACHE["payload"]
    workbook_path = _ensure_activity_workbook()
    stat = workbook_path.stat()
    # Re-parse only when the workbook file actually changes; parsing takes seconds.
    cache_key = (str(workbook_path), stat.st_mtime, stat.st_size)
    with ACTIVITY_LOCK:
        if not force and ACTIVITY_CACHE["key"] == cache_key:
            ACTIVITY_CACHE["checked_at"] = now
            return ACTIVITY_CACHE["payload"]

    workbook = load_workbook(workbook_path, data_only=True, read_only=True)
    sheets = []
    try:
        for worksheet in workbook.worksheets:
            sheet_years = re.findall(r"(?<!\d)(20\d{2})(?!\d)", worksheet.title)
            if sheet_years and CURRENT_YEAR not in {int(year) for year in sheet_years}:
                continue

            source_rows = list(worksheet.iter_rows(values_only=True))
            if not source_rows:
                continue
            header_row = tuple(source_rows[0])
            year_column = next(
                (index for index, value in enumerate(header_row) if str(value or "").strip().casefold() == "year"),
                None,
            )
            selected_columns = list(range(len(header_row)))
            if worksheet.title.casefold() == "cirm host rotation":
                selected_columns = [
                    index for index, value in enumerate(header_row)
                    if index == 0 or _is_current_year(value)
                ]

            rows = []
            for row_number, source_row in enumerate(source_rows, start=1):
                if row_number > 1 and year_column is not None:
                    if year_column >= len(source_row) or not _is_current_year(source_row[year_column]):
                        continue
                values = [
                    _workbook_value(source_row[index]) if index < len(source_row) else None
                    for index in selected_columns
                ]
                if any(value is not None for value in values):
                    rows.append({"row": row_number, "values": values})

            active_columns = [
                position for position in range(len(selected_columns))
                if any(row["values"][position] is not None for row in rows)
            ]
            selected_columns = [selected_columns[position] for position in active_columns]
            rows = [
                {"row": row["row"], "values": [row["values"][position] for position in active_columns]}
                for row in rows
            ]
            headers = tuple(header_row[index] if index < len(header_row) else None for index in selected_columns)
            sheets.append(
                {
                    "name": worksheet.title,
                    "category": _activity_category(worksheet.title, headers),
                    "columns": [
                        {
                            "letter": get_column_letter(index + 1),
                            "label": str(value).strip() if value is not None else get_column_letter(index + 1),
                        }
                        for index, value in zip(selected_columns, headers)
                    ],
                    "rows": rows,
                    "row_count": max(0, len(rows) - 1),
                }
            )
    finally:
        workbook.close()

    payload = {
        "available": True,
        "year": CURRENT_YEAR,
        "source": workbook_path.name,
        "source_updated_at": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        "loaded_at": datetime.now().isoformat(timespec="seconds"),
        "sheets": sheets,
    }
    with ACTIVITY_LOCK:
        ACTIVITY_CACHE.update(key=cache_key, payload=payload, checked_at=now)
    return payload


def _field_issue_text(value: object) -> str:
    text = "" if value is None else str(value).strip()
    return "" if text.upper() == "NA" else text


def _select_field_issue_offload_receiver(rows: list[dict], source_engineer: str) -> dict:
    from offload_reporter_issues import _groups_for_reporter, _is_always_excluded_reporter, _normalize_reporter

    source = _normalize_reporter(source_engineer)
    candidates = [
        row for row in rows
        if "wifi" in _groups_for_reporter(str(row.get("name") or ""))
        and not _is_always_excluded_reporter(str(row.get("name") or ""))
        and _normalize_reporter(str(row.get("name") or "")) != source
        and row.get("weighted_loading_value") is not None
        and math.isfinite(float(row["weighted_loading_value"]))
    ]
    if not candidates:
        raise ValueError("No eligible Wi-Fi engineer with weighted loading is available.")
    return min(candidates, key=lambda row: (float(row["weighted_loading_value"]), str(row["name"]).casefold()))


def _submit_field_issue_offload(case_number: str, *, test_issue: dict | None = None) -> dict:
    from offload_reporter_issues import _load_reporter_email_map, _normalize_reporter
    from smtp_mailer import load_smtp_settings, require_sending_settings, send_messages

    case_number = str(case_number or "").strip()
    if test_issue is None:
        if not re.fullmatch(r"[0-9]{1,20}", case_number):
            raise ValueError("Enter a valid IPS number.")
        case_number = str(int(case_number))
        if case_number == "0":
            raise ValueError("Enter a valid IPS number.")
        issues = _load_field_issues(case_number=case_number)["issues"]
        issue = next((item for item in issues if item.get("ips_case_number") == case_number and item.get("active")), None)
        if not issue:
            raise ValueError("This IPS was not found or is not active.")
        test_only = False
    else:
        if not re.fullmatch(r"TEST-[0-9]{14}", case_number) or not test_issue.get("active"):
            raise ValueError("Invalid mock IPS test request.")
        issue = test_issue
        test_only = True
    url = str(issue.get("ips_url") or "").strip()
    if urlparse(url).scheme.lower() != "https" or not urlparse(url).netloc:
        raise ValueError("This IPS does not have a valid HTTPS link.")
    title = str(issue.get("ips_title") or "").strip()
    if not title:
        raise ValueError("This IPS does not have a title.")

    FIELD_OFFLOAD_BUCKET.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(FIELD_OFFLOAD_BUCKET, timeout=30)) as bucket, bucket:
        bucket.execute("CREATE TABLE IF NOT EXISTS requests (case_number TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, source_engineer TEXT NOT NULL, receiving_engineer TEXT NOT NULL, weighted_loading REAL NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL)")
        bucket.execute("BEGIN IMMEDIATE")
        if "sent_at" not in {row[1] for row in bucket.execute("PRAGMA table_info(requests)")}:
            bucket.execute("ALTER TABLE requests ADD COLUMN sent_at TEXT")
        if bucket.execute("SELECT 1 FROM requests WHERE case_number = ? AND status IN ('sending', 'sent')", (case_number,)).fetchone():
            raise ValueError("An offload request for this IPS has already been submitted.")
        rows = _load_test_team_loading(include_wifi_roster=True)["rows"]
        receiver = _select_field_issue_offload_receiver(rows, str(issue.get("engineer") or ""))
        name = str(receiver["name"])
        email = _load_reporter_email_map(str(ROOT / "recipients.json")).get(_normalize_reporter(name))
        if not email:
            raise ValueError(f"No email address is configured for {name}.")
        settings = load_smtp_settings()
        require_sending_settings(settings)
        message = EmailMessage()
        prefix = "TEST ONLY - " if test_only else ""
        message["Subject"] = f"{prefix}Field issue offload request: IPS {case_number}"
        message["From"] = settings["SMTP_FROM"]
        message["To"] = email
        message["Cc"] = "jonathan.tsao@intel.com"
        test_notice = "TEST ONLY: This is a mock IPS notification. Do not attempt to assign this test ticket.\n\n" if test_only else ""
        message.set_content(
            f"{test_notice}Hi {name},\n\nPlease assign IPS {case_number} to yourself.\n\n"
            f"IPS title: {title}\nIPS link: {url}\n\n"
            "Please use the Handsfree service for triage.\n"
        )
        bucket.execute(
            "INSERT OR REPLACE INTO requests (case_number, title, url, source_engineer, receiving_engineer, weighted_loading, created_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (case_number, title, url, str(issue.get("engineer") or ""), name,
             float(receiver["weighted_loading_value"]), datetime.now().isoformat(timespec="seconds"), "sending"),
        )
        bucket.commit()
        try:
            failures = send_messages([message], settings)
        except smtplib.SMTPAuthenticationError as exc:
            bucket.execute("UPDATE requests SET status = 'failed' WHERE case_number = ?", (case_number,))
            bucket.commit()
            raise RuntimeError("SMTP authentication failed; no email was sent. Update server SMTP credentials before retrying.") from exc
        except Exception as exc:
            raise RuntimeError("Email delivery is uncertain. Contact Jonathan before submitting this IPS again.") from exc
        if failures:
            bucket.execute("UPDATE requests SET status = 'failed' WHERE case_number = ?", (case_number,))
            bucket.commit()
            raise RuntimeError("The email was rejected. Please try again.")
        bucket.execute("UPDATE requests SET status = 'sent', sent_at = ? WHERE case_number = ?", (datetime.now().astimezone().isoformat(timespec="seconds"), case_number))
        bucket.commit()
        try:
            _field_offload_history(refresh_assignments=False)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"[dashboard] Unable to update field offload history ({type(exc).__name__})")
        return {"case_number": case_number, "engineer": name, "weighted_loading": receiver["weighted_loading_value"]}


def _field_offload_history(*, refresh_assignments: bool = True) -> dict:
    from offload_reporter_issues import _normalize_reporter, _owner_value_expr

    with FIELD_OFFLOAD_HISTORY_LOCK:
        if FIELD_OFFLOAD_HISTORY.exists():
            saved = json.loads(FIELD_OFFLOAD_HISTORY.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("entries"), list):
                raise ValueError("Invalid field offload history")
            entries = saved["entries"]
        else:
            entries = []
        by_key = {(entry.get("origin", "field"), entry["case_number"], entry["requested_at"], entry["receiving_engineer"]): entry for entry in entries}
        if FIELD_OFFLOAD_BUCKET.exists():
            with closing(sqlite3.connect(FIELD_OFFLOAD_BUCKET, timeout=30)) as bucket:
                columns = {row[1] for row in bucket.execute("PRAGMA table_info(requests)")}
                if columns:
                    sent_column = "sent_at" if "sent_at" in columns else "NULL"
                    rows = bucket.execute(
                        f"SELECT case_number, title, url, source_engineer, receiving_engineer, weighted_loading, created_at, {sent_column} FROM requests WHERE status = 'sent'"
                    ).fetchall()
                    for case, title, url, source, receiver, loading, requested, sent in rows:
                        if not str(case).isdigit():
                            continue
                        key = ("field", str(case), requested, receiver)
                        if key not in by_key:
                            entry = {"case_number": str(case), "title": title, "url": url, "source_engineer": source,
                                     "receiving_engineer": receiver, "weighted_loading": loading,
                                     "requested_at": requested, "sent_at": sent or "", "assigned_at": ""}
                            entries.append(entry)
                            by_key[key] = entry
                        elif sent:
                            by_key[key]["sent_at"] = sent

        if SYSTEM_OFFLOAD_HISTORY.exists():
            automatic = json.loads(SYSTEM_OFFLOAD_HISTORY.read_text(encoding="utf-8"))
            for item in automatic.get("entries", []):
                if not isinstance(item, dict):
                    continue
                case = str(item.get("ips_case_number") or "").strip()
                receiver = str(item.get("receiving_reporter") or "").strip()
                requested = str(item.get("created_at") or "").strip()
                table = str(item.get("table") or "")
                if not case.isdigit() or int(case) == 0 or not receiver or not requested or table not in {FIELD_ISSUE_TABLE, LEGACY_ISSUE_TABLE}:
                    continue
                key = ("system", case, requested, receiver)
                if key not in by_key:
                    entry = {"origin": "system", "case_number": case, "title": str(item.get("issue_title") or ""),
                             "url": "", "source_engineer": str(item.get("overloaded_reporter") or ""),
                             "receiving_engineer": receiver, "requested_at": requested, "sent_at": requested,
                             "assigned_at": str(item.get("realized_at") or ""), "source_table": table}
                    entries.append(entry)
                    by_key[key] = entry
                elif item.get("realized_at") and not by_key[key].get("assigned_at"):
                    by_key[key]["assigned_at"] = item["realized_at"]

        if refresh_assignments and entries:
            db = Sherlock.PostgresCustomerEngineeringDb
            connection = psycopg2.connect(dbname=db.database, user=db.user, password=db.password,
                                          host=db.host, port=db.port, connect_timeout=10)
            try:
                with connection.cursor() as cursor:
                    owners: dict[tuple[str, str], set[str]] = {}
                    for table in (FIELD_ISSUE_TABLE, LEGACY_ISSUE_TABLE):
                        cases = list({entry["case_number"] for entry in entries if entry.get("source_table", FIELD_ISSUE_TABLE) == table})
                        if not cases:
                            continue
                        cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s AND table_schema = ANY(current_schemas(false))", (table,))
                        columns = {row[0] for row in cursor.fetchall()}
                        cursor.execute(sql.SQL("SELECT ips_case_number::text, {} FROM {} WHERE ips_case_number::text = ANY(%s)").format(sql.SQL(_owner_value_expr(columns)), sql.Identifier(table)), (cases,))
                        for case, engineer in cursor.fetchall():
                            owner = _field_issue_text(engineer)
                            if owner:
                                owners.setdefault((table, str(case)), set()).add(owner)
            finally:
                connection.close()
            checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
            for entry in entries:
                current = owners.get((entry.get("source_table", FIELD_ISSUE_TABLE), entry["case_number"]), set())
                entry["current_engineer"] = next(iter(current)) if len(current) == 1 else ""
                entry["checked_at"] = checked_at
                if len(current) == 1 and any(_normalize_reporter(name) == _normalize_reporter(entry["receiving_engineer"]) for name in current):
                    entry["assigned_at"] = entry.get("assigned_at") or checked_at

        entries.sort(key=lambda entry: entry.get("sent_at") or entry["requested_at"], reverse=True)
        if entries:
            FIELD_OFFLOAD_HISTORY.parent.mkdir(parents=True, exist_ok=True)
            temp_path = FIELD_OFFLOAD_HISTORY.with_suffix(".json.tmp")
            temp_path.write_text(json.dumps({"entries": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp_path, FIELD_OFFLOAD_HISTORY)
        return {"entries": entries}


def _send_mock_field_issue_offload_test() -> dict:
    case_number = f"TEST-{datetime.now():%Y%m%d%H%M%S}"
    return _submit_field_issue_offload(
        case_number,
        test_issue={
            "ips_case_number": case_number,
            "active": True,
            "engineer": "TEST ONLY",
            "ips_title": "TEST ONLY - Mock field issue offload notification",
            "ips_url": f"https://ips.example.invalid/{case_number}",
        },
    )


def _field_issue_active_expr(available: set[str]) -> str:
    def status(column: str) -> str:
        if column not in available:
            return "NULL"
        return f"NULLIF(NULLIF(UPPER(TRIM({column}::text)), ''), 'NA')"

    bug, ips, ips_sub, jira = (
        status("bug_status"),
        status("ips_status"),
        status("ips_sub_status"),
        status("jira_status"),
    )
    close_pending = (
        "('CLOSED', 'CLOSE-PENDING', 'CLOSE PENDING', 'CLOSE_PENDING', "
        "'PENDING-CLOSED', 'PENDING CLOSED', 'PENDING_CLOSED')"
    )
    # Substatus close-pending and main closed statuses are inactive; otherwise Jira/IPS open states remain active.
    return (
        f"(CASE WHEN {ips_sub} IS NOT NULL AND {ips_sub} IN {close_pending} THEN FALSE "
        f"WHEN {bug} IS NOT NULL THEN {bug} <> 'CLOSED' "
        f"WHEN {ips} IS NULL AND {jira} IS NULL THEN FALSE "
        f"ELSE COALESCE({ips}, '') <> 'CLOSED' AND COALESCE({jira}, '') NOT IN ('CLOSED', 'VERIFY', 'IMPLEMENTED') END)"
    )


def _load_field_issues(*, case_number: str | None = None) -> dict:
    db = Sherlock.PostgresCustomerEngineeringDb
    connection = psycopg2.connect(
        dbname=db.database, user=db.user, password=db.password, host=db.host, port=db.port, connect_timeout=10
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = %s AND table_schema = ANY(current_schemas(false))",
                (FIELD_ISSUE_TABLE,),
            )
            available = {row[0] for row in cursor.fetchall()}
            columns = ["engineer", *(name for name in FIELD_ISSUE_DETAIL_COLUMNS if name in available)]
            pattern = f"%{FIELD_ISSUE_KEYWORD}%"
            condition = sql.SQL("ips_case_number::text = %s") if case_number else sql.SQL("ips_title::text ILIKE %s OR jira_summary::text ILIKE %s")
            parameters = (case_number,) if case_number else (pattern, pattern)
            # bug_created_date mirrors vw_issues, which maps it to ips_created_date.
            cursor.execute(
                sql.SQL(
                    "SELECT {columns}, {active} AS is_active, ips_created_date AS bug_created_date FROM {table} "
                    "WHERE {condition}"
                ).format(
                    columns=sql.SQL(", ").join(map(sql.Identifier, columns)),
                    active=sql.SQL(_field_issue_active_expr(available)),
                    table=sql.Identifier(FIELD_ISSUE_TABLE),
                    condition=condition,
                ),
                parameters,
            )
            rows = cursor.fetchall()
    finally:
        connection.close()

    issues = []
    for *values, is_active, created in rows:
        issue = {name: _field_issue_text(value) for name, value in zip(columns, values)}
        issue["engineer"] = issue["engineer"] or "Unassigned"
        issue["active"] = bool(is_active)
        issue["bug_created_date"] = created.date().isoformat() if created else ""
        issue["in_year"] = bool(created) and created.year == CURRENT_YEAR
        issues.append(issue)
    return {
        "keyword": FIELD_ISSUE_KEYWORD,
        "year": CURRENT_YEAR,
        "loaded_at": datetime.now().isoformat(timespec="seconds"),
        "issues": issues,
    }


def _yearly_weighted_loading(
    records: list[dict],
    group_field: str,
    year: int | None = None,
    shared_resources: dict[str, Any] | None = None,
) -> tuple[dict[str, float], str]:
    annual_rows = yearly_weight_rows(records, group_field, year=year)
    if not annual_rows:
        return {}, ""

    try:
        if shared_resources is None:
            shared_resources = {}
        if "error" in shared_resources:
            raise shared_resources["error"]
        if "config" not in shared_resources:
            try:
                shared_resources["config"] = (
                    category_model.load_category_model(str(CATEGORY_MODEL_PATH)),
                    category_model.load_weight_map(str(WEIGHT_MAP_PATH)),
                )
            except Exception as exc:
                shared_resources["error"] = exc
                raise
        model_bundle, (category_weights, technology_weights, default_weight) = shared_resources["config"]
        classified = category_model.classify_and_weight_rows(
            annual_rows,
            model_bundle=model_bundle,
            category_weights=category_weights,
            category_technology_weights=technology_weights,
            default_weight=default_weight,
            category_overrides=_reviewed_category_overrides(),
            use_llm=False,
        )
        if group_field == "engineer":
            shared_resources["reader_comparisons"] = [{
                "engineer": row["group_name"],
                "source_type": row["source_type"],
                "ips_case_number": row.get("ips_case_number", ""),
                "jira_id": row.get("jira_id", ""),
                "hsd_id": row.get("hsd_id", ""),
                "ips_title": row.get("title", ""),
                "category": row.get("predicted_human_category", ""),
                "category_method": row.get("category_method", ""),
                "category_reason": row.get("category_reason", ""),
                "category_confidence": row.get("category_confidence"),
            } for row in classified]
        weighted_by_group: dict[str, float] = {}
        for row in classified:
            key = row["group_name"].casefold()
            weighted_by_group[key] = weighted_by_group.get(key, 0.0) + float(row.get("issue_weight") or 0.0)
        return {key: round(value, 2) for key, value in weighted_by_group.items()}, ""
    except Exception as exc:
        counts: dict[str, float] = {}
        for row in annual_rows:
            key = row["group_name"].casefold()
            counts[key] = counts.get(key, 0.0) + 1.0
        return {key: round(value, 2) for key, value in counts.items()}, (
            f"Category weighting unavailable; showing annual issue counts ({type(exc).__name__})."
        )


def _yearly_bug_created_date_sql(available: set[str]):
    ips_number = (
        sql.SQL("TRIM(COALESCE({}::text, ''))").format(sql.Identifier("ips_case_number"))
        if "ips_case_number" in available
        else sql.SQL("''")
    )
    has_ips = sql.SQL("{} ~ '^[0-9]*[1-9][0-9]*$'").format(ips_number)
    ips_date = sql.Identifier("ips_created_date") if "ips_created_date" in available else sql.SQL("NULL")
    hsd_date = sql.Identifier("hsd_submitted_date") if "hsd_submitted_date" in available else sql.SQL("NULL")
    jira_date = sql.Identifier("jira_created_date") if "jira_created_date" in available else sql.SQL("NULL")
    return sql.SQL(
        "CASE WHEN {has_ips} THEN COALESCE({ips_date}, {jira_date}) "
        "WHEN {hsd_date} IS NOT NULL THEN {hsd_date} ELSE {jira_date} END"
    ).format(has_ips=has_ips, ips_date=ips_date, hsd_date=hsd_date, jira_date=jira_date)


def _normalize_avatar_case_number(value: object) -> str:
    raw = str(value or "").strip()
    match = re.fullmatch(r"(?:IPS\s*)?([0-9]+)", raw, flags=re.IGNORECASE)
    if not match:
        return ""
    normalized = str(int(match.group(1)))
    return normalized if normalized != "0" else ""


def _avatar_period_ranges(as_of: date) -> dict[str, tuple[date, date]]:
    week_start = as_of - timedelta(days=as_of.weekday())
    month_start = as_of.replace(day=1)
    year_start = as_of.replace(month=1, day=1)
    next_month = month_start.replace(day=28) + timedelta(days=4)
    return {
        "week": (week_start, week_start + timedelta(days=7)),
        "month": (month_start, next_month.replace(day=1)),
        "year": (year_start, year_start.replace(year=year_start.year + 1)),
    }


def _avatar_non_use_month(issue_created: object, fallback: date | None = None) -> str:
    text = str(issue_created or "").strip()
    match = re.match(r"^(\d{4}-\d{2})(?:-\d{2})?$", text)
    if match:
        year, month = map(int, match.group(1).split("-"))
        if 2000 <= year <= 2200 and 1 <= month <= 12:
            return match.group(1)
    return (fallback or date.today()).strftime("%Y-%m")


def _read_avatar_non_use_reasons(store_dir: Path | None = None) -> dict[str, dict]:
    target_dir = store_dir or AVATAR_NON_USE_DIR
    if not target_dir.is_dir():
        return {}
    records: dict[str, dict] = {}
    with AVATAR_NON_USE_LOCK:
        for path in sorted(target_dir.glob("????-??.json")):
            data = _read_json(path)
            if not isinstance(data, dict):
                continue
            reasons = data.get("reasons")
            if not isinstance(reasons, dict):
                continue
            for raw_case, entry in reasons.items():
                if not isinstance(entry, dict):
                    continue
                case_number = _normalize_avatar_case_number(entry.get("ips_case_number") or raw_case)
                raw_code = str(entry.get("reason_code") or "").strip()
                code = AVATAR_LEGACY_REASON_ALIASES.get(raw_code, raw_code)
                if not case_number or code not in AVATAR_NON_USE_REASON_MAP:
                    continue
                records[case_number] = {
                    "ips_case_number": case_number,
                    "engineer": str(entry.get("engineer") or "").strip(),
                    "issue_created": str(entry.get("issue_created") or "").strip(),
                    "issue_title": str(entry.get("issue_title") or "").strip(),
                    "reason_code": code,
                    "reason_label": AVATAR_NON_USE_REASON_MAP[code],
                    "note": str(entry.get("note") or "").strip(),
                    "month": str(entry.get("month") or path.stem),
                    "updated_at": str(entry.get("updated_at") or "").strip(),
                }
    return records


def _remove_avatar_case_from_other_months(
    target_dir: Path,
    keep_month_path: Path,
    case_number: str,
    collection_key: str,
    timestamp: str,
) -> None:
    if not target_dir.is_dir():
        return
    for other_path in sorted(target_dir.glob("????-??.json")):
        if other_path == keep_month_path:
            continue
        data = _read_json(other_path)
        if not isinstance(data, dict):
            continue
        items = data.get(collection_key)
        if not isinstance(items, dict) or case_number not in items:
            continue
        items.pop(case_number, None)
        data["updated_at"] = timestamp
        data[collection_key] = items
        temp_path = other_path.with_suffix(".json.tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, other_path)


def _save_avatar_non_use_reason(payload: dict, store_dir: Path | None = None) -> dict:
    case_number = _normalize_avatar_case_number(payload.get("ips_case_number"))
    if not case_number:
        raise ValueError("A valid IPS case number is required.")
    reason_code = str(payload.get("reason_code") or "").strip()
    if reason_code and reason_code not in AVATAR_NON_USE_REASON_MAP:
        raise ValueError("Select a valid reason.")
    note = str(payload.get("note") or "").strip()[:300]
    engineer = str(payload.get("engineer") or "").strip()[:120]
    issue_created = str(payload.get("issue_created") or "").strip()[:32]
    issue_title = str(payload.get("issue_title") or "").strip()[:300]
    month = _avatar_non_use_month(issue_created)
    target_dir = store_dir or AVATAR_NON_USE_DIR
    month_path = target_dir / f"{month}.json"
    timestamp = datetime.now().isoformat(timespec="seconds")

    with AVATAR_NON_USE_LOCK:
        target_dir.mkdir(parents=True, exist_ok=True)
        existing = _read_json(month_path)
        if not isinstance(existing, dict):
            existing = {}
        reasons = existing.get("reasons")
        if not isinstance(reasons, dict):
            reasons = {}
        if reason_code:
            entry = {
                "ips_case_number": case_number,
                "engineer": engineer,
                "issue_created": issue_created,
                "issue_title": issue_title,
                "reason_code": reason_code,
                "reason_label": AVATAR_NON_USE_REASON_MAP[reason_code],
                "note": note,
                "month": month,
                "updated_at": timestamp,
            }
            reasons[case_number] = entry
        else:
            reasons.pop(case_number, None)
            entry = None
        document = {
            "month": month,
            "updated_at": timestamp,
            "reasons": reasons,
        }
        temp_path = month_path.with_suffix(".json.tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, month_path)
        _remove_avatar_case_from_other_months(target_dir, month_path, case_number, "reasons", timestamp)

    return {"month": month, "file": month_path.name, "entry": entry}


def _read_avatar_result_feedback(store_dir: Path | None = None) -> dict[str, dict]:
    target_dir = store_dir or AVATAR_RESULT_FEEDBACK_DIR
    if not target_dir.is_dir():
        return {}
    records: dict[str, dict] = {}
    with AVATAR_RESULT_FEEDBACK_LOCK:
        for path in sorted(target_dir.glob("????-??.json")):
            data = _read_json(path)
            if not isinstance(data, dict):
                continue
            items = data.get("feedback")
            if not isinstance(items, dict):
                continue
            for raw_case, entry in items.items():
                if not isinstance(entry, dict):
                    continue
                case_number = _normalize_avatar_case_number(entry.get("ips_case_number") or raw_case)
                raw_code = str(entry.get("feedback_code") or "").strip()
                code = AVATAR_RESULT_FEEDBACK_LEGACY_ALIASES.get(raw_code, raw_code)
                if not case_number or code not in AVATAR_RESULT_FEEDBACK_MAP:
                    continue
                raw_reason = str(entry.get("failure_reason_code") or "").strip()
                failure_reason_code = (
                    raw_reason
                    if code in AVATAR_RESULT_NEEDS_IMPROVEMENT_CODES and raw_reason in AVATAR_RESULT_FAILURE_REASON_MAP
                    else ""
                )
                records[case_number] = {
                    "ips_case_number": case_number,
                    "engineer": str(entry.get("engineer") or "").strip(),
                    "issue_created": str(entry.get("issue_created") or "").strip(),
                    "issue_title": str(entry.get("issue_title") or "").strip(),
                    "issue_url": str(entry.get("issue_url") or "").strip(),
                    "feedback_code": code,
                    "feedback_label": AVATAR_RESULT_FEEDBACK_MAP[code],
                    "failure_reason_code": failure_reason_code,
                    "failure_reason_label": AVATAR_RESULT_FAILURE_REASON_MAP.get(failure_reason_code, ""),
                    "skill_area": str(entry.get("skill_area") or "").strip(),
                    "technology": str(entry.get("technology") or "").strip(),
                    "use_kind": str(entry.get("use_kind") or "").strip(),
                    "note": str(entry.get("note") or "").strip(),
                    "month": str(entry.get("month") or path.stem),
                    "updated_at": str(entry.get("updated_at") or "").strip(),
                }
    return records


def _save_avatar_result_feedback(
    payload: dict,
    store_dir: Path | None = None,
    *,
    require_failure_reason: bool = True,
) -> dict:
    case_number = _normalize_avatar_case_number(payload.get("ips_case_number"))
    if not case_number:
        raise ValueError("A valid IPS case number is required.")
    raw_code = str(payload.get("feedback_code") or "").strip()
    feedback_code = AVATAR_RESULT_FEEDBACK_LEGACY_ALIASES.get(raw_code, raw_code)
    if feedback_code and feedback_code not in AVATAR_RESULT_FEEDBACK_MAP:
        raise ValueError("Select a valid feedback option.")
    failure_reason_code = str(payload.get("failure_reason_code") or "").strip()
    if feedback_code in AVATAR_RESULT_NEEDS_IMPROVEMENT_CODES:
        if failure_reason_code and failure_reason_code not in AVATAR_RESULT_FAILURE_REASON_MAP:
            raise ValueError("Select a valid failure reason.")
        if require_failure_reason and not failure_reason_code:
            raise ValueError("Select what went wrong so we can improve AVATAR.")
    else:
        failure_reason_code = ""
    skill_area = str(payload.get("skill_area") or "").strip()[:120]
    technology = str(payload.get("technology") or "").strip()[:120]
    use_kind = str(payload.get("use_kind") or "").strip()[:120]
    note = str(payload.get("note") or "").strip()[:500]
    engineer = str(payload.get("engineer") or "").strip()[:120]
    issue_created = str(payload.get("issue_created") or "").strip()[:32]
    issue_title = str(payload.get("issue_title") or "").strip()[:300]
    issue_url = str(payload.get("issue_url") or "").strip()[:500]
    month = _avatar_non_use_month(issue_created)
    target_dir = store_dir or AVATAR_RESULT_FEEDBACK_DIR
    month_path = target_dir / f"{month}.json"
    timestamp = datetime.now().isoformat(timespec="seconds")

    with AVATAR_RESULT_FEEDBACK_LOCK:
        target_dir.mkdir(parents=True, exist_ok=True)
        existing = _read_json(month_path)
        if not isinstance(existing, dict):
            existing = {}
        items = existing.get("feedback")
        if not isinstance(items, dict):
            items = {}
        if feedback_code:
            entry = {
                "ips_case_number": case_number,
                "engineer": engineer,
                "issue_created": issue_created,
                "issue_title": issue_title,
                "issue_url": issue_url,
                "feedback_code": feedback_code,
                "feedback_label": AVATAR_RESULT_FEEDBACK_MAP[feedback_code],
                "failure_reason_code": failure_reason_code,
                "failure_reason_label": AVATAR_RESULT_FAILURE_REASON_MAP.get(failure_reason_code, ""),
                "skill_area": skill_area,
                "technology": technology,
                "use_kind": use_kind,
                "note": note,
                "month": month,
                "updated_at": timestamp,
            }
            items[case_number] = entry
        else:
            items.pop(case_number, None)
            entry = None
        document = {
            "month": month,
            "updated_at": timestamp,
            "feedback": items,
        }
        temp_path = month_path.with_suffix(".json.tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, month_path)
        _remove_avatar_case_from_other_months(target_dir, month_path, case_number, "feedback", timestamp)

    return {"month": month, "file": month_path.name, "entry": entry}


def _render_avatar_reason_submit_html(
    params: dict[str, str],
    *,
    saved_result: dict | None = None,
    error_message: str = "",
    store_dir: Path | None = None,
) -> str:
    case_number = _normalize_avatar_case_number(params.get("ips_case_number"))
    existing = _read_avatar_non_use_reasons(store_dir).get(case_number) if case_number else None
    engineer = str(params.get("engineer") or (existing or {}).get("engineer") or "").strip()
    issue_created = str(params.get("issue_created") or (existing or {}).get("issue_created") or "").strip()
    issue_title = str(params.get("issue_title") or (existing or {}).get("issue_title") or "").strip()
    selected_code = str(
        params.get("reason_code")
        or ((saved_result.get("entry") or {}).get("reason_code", "") if saved_result else (existing or {}).get("reason_code", ""))
    ).strip()
    note = str(
        params.get("note")
        if "note" in params
        else ((saved_result.get("entry") or {}).get("note", "") if saved_result else (existing or {}).get("note", ""))
    ).strip()

    options_html = ['<option value="">Select why AVATAR was not used...</option>']
    for code, label in AVATAR_NON_USE_REASONS:
        selected_attr = " selected" if code == selected_code else ""
        options_html.append(f'<option value="{html.escape(code)}"{selected_attr}>{html.escape(label)}</option>')

    banner_html = ""
    if error_message:
        banner_html = f'<div class="banner error">{html.escape(error_message)}</div>'
    elif saved_result and saved_result.get("entry"):
        entry = saved_result["entry"]
        note_text = f" — {html.escape(entry['note'])}" if entry.get("note") else ""
        banner_html = (
            f'<div class="banner ok"><strong>Saved!</strong> IPS {html.escape(entry["ips_case_number"])} '
            f'marked as <em>{html.escape(entry["reason_label"])}</em>{note_text} '
            f'(stored in {html.escape(saved_result["file"])}).</div>'
        )

    meta_parts = [f"IPS {case_number}" if case_number else "IPS case"]
    if engineer:
        meta_parts.append(engineer)
    if issue_created:
        meta_parts.append(f"Created {issue_created}")
    meta_line = " · ".join(meta_parts)

    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>AVATAR Non-Use Reason</title>"
        "<style>"
        "body{margin:0;padding:24px 16px;background:#1d2b3a;color:#151c27;font:14px/1.5 'Segoe UI',Tahoma,sans-serif}"
        ".card{max-width:620px;margin:0 auto;background:#faf9f3;border-radius:8px;overflow:hidden;box-shadow:0 16px 40px rgba(0,0,0,.3)}"
        ".head{padding:18px 22px;background:#152536;color:#faf9f3}.head h1{margin:0;font-size:20px}.head p{margin:4px 0 0;color:#cfd9e8;font-size:13px}"
        ".body{padding:20px 22px}"
        ".issue{padding:12px 14px;margin-bottom:16px;background:#f0f3f5;border-left:3px solid #bc704a;border-radius:4px}"
        ".issue strong{display:block;font-size:14px}.issue span{display:block;margin-top:4px;color:#4f5d70;font-size:13px}"
        ".banner{padding:12px 14px;margin-bottom:16px;border-radius:5px;font-size:13px}"
        ".banner.ok{background:#d6eee8;color:#145245;border:1px solid #96d1c3}"
        ".banner.error{background:#f3ddd7;color:#8a3f31;border:1px solid #e0b3a8}"
        "form{display:grid;gap:14px}label{display:grid;gap:6px;font-size:12px;font-weight:700;color:#4f5d70}"
        "select,textarea{width:100%;box-sizing:border-box;padding:9px 10px;border:1px solid #7686a3;border-radius:5px;font:14px 'Segoe UI',Tahoma,sans-serif;color:#151c27;background:#fff}"
        "textarea{min-height:80px;resize:vertical}"
        ".actions{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-top:4px}"
        "button{padding:9px 18px;border:0;border-radius:5px;background:#152536;color:#fff;font:700 14px 'Segoe UI',Tahoma,sans-serif;cursor:pointer}"
        "button:hover{background:#bc704a}a{color:#0873b9;font-weight:700;text-decoration:none}a:hover{text-decoration:underline}"
        "</style></head><body><main class=\"card\">"
        "<div class=\"head\"><h1>AVATAR Non-Use Reason</h1><p>Your response updates the AVATAR Usage dashboard directly.</p></div>"
        f"<div class=\"body\">{banner_html}"
        f"<div class=\"issue\"><strong>{html.escape(meta_line)}</strong><span>{html.escape(issue_title or 'No issue title recorded')}</span></div>"
        "<form method=\"POST\" action=\"/api/avatar-non-use-reason-submit\">"
        f"<input type=\"hidden\" name=\"ips_case_number\" value=\"{html.escape(case_number)}\">"
        f"<input type=\"hidden\" name=\"engineer\" value=\"{html.escape(engineer)}\">"
        f"<input type=\"hidden\" name=\"issue_created\" value=\"{html.escape(issue_created)}\">"
        f"<input type=\"hidden\" name=\"issue_title\" value=\"{html.escape(issue_title)}\">"
        f"<label>Why was AVATAR not used?<select name=\"reason_code\" required>{''.join(options_html)}</select></label>"
        f"<label>Optional note (e.g., missing skill.md domain or failure detail)<textarea name=\"note\" maxlength=\"300\" placeholder=\"Add context to help improve AVATAR or skill.md...\">{html.escape(note)}</textarea></label>"
        "<div class=\"actions\"><a href=\"/index.html\">Open AVATAR Usage Dashboard</a><button type=\"submit\">Save reason</button></div>"
        "</form></div></main></body></html>"
    )


def _render_avatar_result_feedback_submit_html(
    params: dict[str, str],
    *,
    saved_result: dict | None = None,
    error_message: str = "",
    store_dir: Path | None = None,
) -> str:
    case_number = _normalize_avatar_case_number(params.get("ips_case_number"))
    existing = _read_avatar_result_feedback(store_dir).get(case_number) if case_number else None
    engineer = str(params.get("engineer") or (existing or {}).get("engineer") or "").strip()
    issue_created = str(params.get("issue_created") or (existing or {}).get("issue_created") or "").strip()
    issue_title = str(params.get("issue_title") or (existing or {}).get("issue_title") or "").strip()
    issue_url = str(params.get("issue_url") or (existing or {}).get("issue_url") or "").strip()
    technology = str(params.get("technology") or (existing or {}).get("technology") or "").strip()
    use_kind = str(params.get("use_kind") or (existing or {}).get("use_kind") or "").strip()
    raw_selected = str(
        params.get("feedback_code")
        or ((saved_result.get("entry") or {}).get("feedback_code", "") if saved_result else (existing or {}).get("feedback_code", ""))
    ).strip()
    selected_code = AVATAR_RESULT_FEEDBACK_LEGACY_ALIASES.get(raw_selected, raw_selected)
    selected_reason = str(
        params.get("failure_reason_code")
        if "failure_reason_code" in params
        else ((saved_result.get("entry") or {}).get("failure_reason_code", "") if saved_result else (existing or {}).get("failure_reason_code", ""))
    ).strip()
    selected_skill = str(
        params.get("skill_area")
        if "skill_area" in params
        else ((saved_result.get("entry") or {}).get("skill_area", "") if saved_result else (existing or {}).get("skill_area", ""))
    ).strip()
    note = str(
        params.get("note")
        if "note" in params
        else ((saved_result.get("entry") or {}).get("note", "") if saved_result else (existing or {}).get("note", ""))
    ).strip()

    outcome_options = ['<option value="">Select how useful AVATAR was...</option>']
    for code, label in AVATAR_RESULT_FEEDBACK_OPTIONS:
        selected_attr = " selected" if code == selected_code else ""
        outcome_options.append(f'<option value="{html.escape(code)}"{selected_attr}>{html.escape(label)}</option>')

    reason_options = ['<option value="">Select what went wrong...</option>']
    for code, label in AVATAR_RESULT_FAILURE_REASONS:
        selected_attr = " selected" if code == selected_reason else ""
        reason_options.append(f'<option value="{html.escape(code)}"{selected_attr}>{html.escape(label)}</option>')

    skill_choices = list(AVATAR_SKILL_OPTIONS)
    if selected_skill and selected_skill not in skill_choices:
        skill_choices.insert(0, selected_skill)
    skill_options = ['<option value="">Select related skill (optional)...</option>']
    for skill in skill_choices:
        selected_attr = " selected" if skill == selected_skill else ""
        skill_options.append(f'<option value="{html.escape(skill)}"{selected_attr}>{html.escape(skill)}</option>')

    banner_html = ""
    if error_message:
        banner_html = f'<div class="banner error">{html.escape(error_message)}</div>'
    elif saved_result and saved_result.get("entry"):
        entry = saved_result["entry"]
        parts = [f"<em>{html.escape(entry['feedback_label'])}</em>"]
        if entry.get("failure_reason_label"):
            parts.append(html.escape(entry["failure_reason_label"]))
        if entry.get("skill_area"):
            parts.append(f"Skill: {html.escape(entry['skill_area'])}")
        if entry.get("note"):
            parts.append(html.escape(entry["note"]))
        banner_html = (
            f'<div class="banner ok"><strong>Saved!</strong> IPS {html.escape(entry["ips_case_number"])} '
            f'rated as {" · ".join(parts)} (stored in {html.escape(saved_result["file"])}).</div>'
        )

    meta_parts = [f"IPS {case_number}" if case_number else "IPS case"]
    if engineer:
        meta_parts.append(engineer)
    if issue_created:
        meta_parts.append(f"Created {issue_created}")
    if technology or use_kind:
        meta_parts.append(" / ".join(part for part in (technology, use_kind) if part))
    meta_line = " · ".join(meta_parts)
    needs_improvement = selected_code in AVATAR_RESULT_NEEDS_IMPROVEMENT_CODES
    reason_hidden = "" if needs_improvement else " hidden"
    reason_required = " required" if needs_improvement else ""

    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>AVATAR Analysis Usefulness</title>"
        "<style>"
        "body{margin:0;padding:24px 16px;background:#1d2b3a;color:#151c27;font:14px/1.5 'Segoe UI',Tahoma,sans-serif}"
        ".card{max-width:620px;margin:0 auto;background:#faf9f3;border-radius:8px;overflow:hidden;box-shadow:0 16px 40px rgba(0,0,0,.3)}"
        ".head{padding:18px 22px;background:#152536;color:#faf9f3}.head h1{margin:0;font-size:20px}.head p{margin:4px 0 0;color:#cfd9e8;font-size:13px}"
        ".body{padding:20px 22px}"
        ".issue{padding:12px 14px;margin-bottom:16px;background:#f0f3f5;border-left:3px solid #138a72;border-radius:4px}"
        ".issue strong{display:block;font-size:14px}.issue span{display:block;margin-top:4px;color:#4f5d70;font-size:13px}"
        ".banner{padding:12px 14px;margin-bottom:16px;border-radius:5px;font-size:13px}"
        ".banner.ok{background:#d6eee8;color:#145245;border:1px solid #96d1c3}"
        ".banner.error{background:#f3ddd7;color:#8a3f31;border:1px solid #e0b3a8}"
        "form{display:grid;gap:14px}label{display:grid;gap:6px;font-size:12px;font-weight:700;color:#4f5d70}"
        "label[hidden]{display:none}"
        "select,textarea{width:100%;box-sizing:border-box;padding:9px 10px;border:1px solid #7686a3;border-radius:5px;font:14px 'Segoe UI',Tahoma,sans-serif;color:#151c27;background:#fff}"
        "textarea{min-height:80px;resize:vertical}"
        ".actions{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-top:4px}"
        "button{padding:9px 18px;border:0;border-radius:5px;background:#152536;color:#fff;font:700 14px 'Segoe UI',Tahoma,sans-serif;cursor:pointer}"
        "button:hover{background:#bc704a}a{color:#0873b9;font-weight:700;text-decoration:none}a:hover{text-decoration:underline}"
        "</style></head><body><main class=\"card\">"
        "<div class=\"head\"><h1>AVATAR Analysis Usefulness</h1><p>Your feedback updates the AVATAR Usage dashboard and helps improve AVATAR skills.</p></div>"
        f"<div class=\"body\">{banner_html}"
        f"<div class=\"issue\"><strong>{html.escape(meta_line)}</strong><span>{html.escape(issue_title or 'No issue title recorded')}</span></div>"
        "<form method=\"POST\" action=\"/api/avatar-result-feedback-submit\">"
        f"<input type=\"hidden\" name=\"ips_case_number\" value=\"{html.escape(case_number)}\">"
        f"<input type=\"hidden\" name=\"engineer\" value=\"{html.escape(engineer)}\">"
        f"<input type=\"hidden\" name=\"issue_created\" value=\"{html.escape(issue_created)}\">"
        f"<input type=\"hidden\" name=\"issue_title\" value=\"{html.escape(issue_title)}\">"
        f"<input type=\"hidden\" name=\"issue_url\" value=\"{html.escape(issue_url)}\">"
        f"<input type=\"hidden\" name=\"technology\" value=\"{html.escape(technology)}\">"
        f"<input type=\"hidden\" name=\"use_kind\" value=\"{html.escape(use_kind)}\">"
        f"<label>How useful was AVATAR's analysis?<select id=\"feedback_code\" name=\"feedback_code\" required>{''.join(outcome_options)}</select></label>"
        f"<label id=\"reason_wrap\"{reason_hidden}>What went wrong?<select id=\"failure_reason_code\" name=\"failure_reason_code\"{reason_required}>{''.join(reason_options)}</select></label>"
        f"<label>Related AVATAR skill (optional)<select name=\"skill_area\">{''.join(skill_options)}</select></label>"
        f"<label>What was the actual root cause or what did AVATAR miss? (optional)<textarea name=\"note\" maxlength=\"500\" placeholder=\"Add context to help improve AVATAR or skill.md...\">{html.escape(note)}</textarea></label>"
        "<div class=\"actions\"><a href=\"/index.html\">Open AVATAR Usage Dashboard</a><button type=\"submit\">Save rating</button></div>"
        "</form></div></main>"
        "<script>"
        "(function(){var f=document.getElementById('feedback_code'),w=document.getElementById('reason_wrap'),r=document.getElementById('failure_reason_code');"
        "function sync(){var n=f.value==='partial'||f.value==='not_useful';w.hidden=!n;r.required=n;if(!n)r.value='';}"
        "f.addEventListener('change',sync);sync();})();"
        "</script></body></html>"
    )


def _build_avatar_usage_payload(
    issue_rows: list[dict],
    use_rows: list[dict],
    feedback_rows: list[dict],
    as_of: date | None = None,
    non_use_reasons: dict[str, dict] | None = None,
    result_feedback: dict[str, dict] | None = None,
) -> dict:
    as_of = as_of or date.today()
    non_use_reasons = non_use_reasons or {}
    result_feedback = result_feedback or {}
    ranges = _avatar_period_ranges(as_of)
    issues_by_case: dict[str, dict] = {}
    for row in issue_rows:
        case_number = _normalize_avatar_case_number(row.get("case_number"))
        engineer = str(row.get("engineer") or "").strip()
        issue_day = row.get("issue_day")
        if isinstance(issue_day, datetime):
            issue_day = issue_day.date()
        if not case_number or not engineer or not isinstance(issue_day, date):
            continue
        lowered = engineer.casefold()
        if "unassigned" in lowered or lowered.startswith("sys_") or lowered.startswith("google2jira"):
            continue
        title = str(row.get("title") or "").strip()
        url = str(row.get("url") or "").strip()
        existing_issue = issues_by_case.get(case_number)
        if row.get("is_active") is False:
            continue
        source_priority = int(row.get("source_priority") or 0)
        if existing_issue is None:
            issues_by_case[case_number] = {
                "engineer": engineer,
                "case_number": case_number,
                "issue_day": issue_day,
                "title": title,
                "url": url,
                "source_priority": source_priority,
            }
        else:
            existing_priority = int(existing_issue.get("source_priority") or 0)
            if source_priority < existing_priority:
                existing_issue.update({
                    "engineer": engineer,
                    "issue_day": issue_day,
                    "source_priority": source_priority,
                })
            if not existing_issue["title"] and title:
                existing_issue["title"] = title
            if not existing_issue["url"] and url:
                existing_issue["url"] = url
    issues = list(issues_by_case.values())

    uses: list[dict] = []
    for row in use_rows:
        use_day = row.get("day")
        if isinstance(use_day, datetime):
            use_day = use_day.date()
        if not isinstance(use_day, date):
            continue
        uses.append({
            "day": use_day,
            "case_number": _normalize_avatar_case_number(row.get("case_nbr")),
            "user_name": str(row.get("user_name") or "").strip(),
            "use_kind": str(row.get("use_kind") or "Other").strip() or "Other",
            "technology": str(row.get("technology") or "Unspecified").strip() or "Unspecified",
            "uses": max(0, int(row.get("uses") or 0)),
            "analyses": max(0, int(row.get("analyses") or 0)),
            "chats": max(0, int(row.get("chats") or 0)),
        })

    feedback: list[dict] = []
    for row in feedback_rows:
        feedback_day = row.get("day")
        if isinstance(feedback_day, datetime):
            feedback_day = feedback_day.date()
        if not isinstance(feedback_day, date):
            continue
        feedback.append({
            "day": feedback_day,
            "positive": max(0, int(row.get("thumbs_up") or 0)),
            "negative": max(0, int(row.get("thumbs_down") or 0)),
            "source": str(row.get("source") or "General").strip() or "General",
        })

    payload_periods: dict[str, dict] = {}
    for period, (start_day, end_day) in ranges.items():
        period_issues = [row for row in issues if start_day <= row["issue_day"] < end_day]
        cases_by_engineer: dict[str, set[str]] = {}
        for row in period_issues:
            cases_by_engineer.setdefault(row["engineer"], set()).add(row["case_number"])
        period_uses = [row for row in uses if start_day <= row["day"] < end_day]
        used_cases: set[str] = set()
        case_techs: dict[str, set[str]] = {}
        case_modes: dict[str, set[str]] = {}
        for row in uses:
            if row["day"] >= end_day:
                continue
            case_number = row["case_number"]
            if not case_number or (row["uses"] == 0 and row["analyses"] == 0 and row["chats"] == 0):
                continue
            used_cases.add(case_number)
            if row["technology"] and row["technology"] != "Unspecified":
                case_techs.setdefault(case_number, set()).add(row["technology"])
            if row["use_kind"]:
                case_modes.setdefault(case_number, set()).add(row["use_kind"])
        engineers = []
        for engineer, engineer_cases in cases_by_engineer.items():
            avatar_issues = len(engineer_cases & used_cases)
            total_issues = len(engineer_cases)
            issue_details: dict[str, dict] = {}
            for row in period_issues:
                if row["engineer"] != engineer or row["case_number"] not in engineer_cases:
                    continue
                case_number = row["case_number"]
                current = issue_details.get(case_number, {})
                saved_reason = non_use_reasons.get(case_number)
                saved_feedback = result_feedback.get(case_number)
                used = case_number in used_cases
                issue_details[case_number] = {
                    "ips_case_number": case_number,
                    "created": row["issue_day"].isoformat(),
                    "title": row["title"] or current.get("title", ""),
                    "url": row["url"] or current.get("url", ""),
                    "used_avatar": used,
                    "avatar_technology": ", ".join(sorted(case_techs.get(case_number, set()))) if used else "",
                    "avatar_use_kind": ", ".join(sorted(case_modes.get(case_number, set()))) if used else "",
                    "non_use_reason": saved_reason if saved_reason and not used else None,
                    "result_feedback": saved_feedback if saved_feedback and used else None,
                }
            ineligible_cases = {
                case_number
                for case_number in engineer_cases - used_cases
                if (non_use_reasons.get(case_number) or {}).get("reason_code") in AVATAR_INELIGIBLE_REASON_CODES
            }
            waiting_logs_cases = {
                case_number
                for case_number in engineer_cases - used_cases
                if (non_use_reasons.get(case_number) or {}).get("reason_code") == AVATAR_WAITING_LOGS_REASON_CODE
            }
            useful_cases = {
                case_number
                for case_number in engineer_cases & used_cases
                if (result_feedback.get(case_number) or {}).get("feedback_code") == AVATAR_RESULT_USEFUL_CODE
            }
            partial_cases = {
                case_number
                for case_number in engineer_cases & used_cases
                if (result_feedback.get(case_number) or {}).get("feedback_code") == AVATAR_RESULT_PARTIAL_CODE
            }
            not_useful_cases = {
                case_number
                for case_number in engineer_cases & used_cases
                if (result_feedback.get(case_number) or {}).get("feedback_code") == AVATAR_RESULT_NOT_USEFUL_CODE
            }
            needs_improvement_count = len(partial_cases) + len(not_useful_cases)
            rated_result_issues = len(useful_cases) + needs_improvement_count
            unrated_result_issues = max(0, avatar_issues - rated_result_issues)
            eligible_issues = total_issues - len(ineligible_cases)
            engineers.append({
                "engineer": engineer,
                "total_issues": total_issues,
                "avatar_issues": avatar_issues,
                "manual_issues": total_issues - avatar_issues,
                "ineligible_issues": len(ineligible_cases),
                "waiting_on_logs_issues": len(waiting_logs_cases),
                "result_feedback_count": needs_improvement_count,
                "useful_result_issues": len(useful_cases),
                "partial_result_issues": len(partial_cases),
                "not_useful_result_issues": len(not_useful_cases),
                "not_ideal_result_issues": needs_improvement_count,
                "rated_result_issues": rated_result_issues,
                "unrated_result_issues": unrated_result_issues,
                "useful_result_rate": round(len(useful_cases) * 100 / rated_result_issues, 1) if rated_result_issues else 0.0,
                "eligible_issues": eligible_issues,
                "adoption_rate": round(avatar_issues * 100 / total_issues, 1) if total_issues else 0.0,
                "eligible_adoption_rate": round(avatar_issues * 100 / eligible_issues, 1) if eligible_issues else 0.0,
                "issues": sorted(issue_details.values(), key=lambda row: (-int(row["used_avatar"]), row["ips_case_number"])),
            })
        engineers.sort(key=lambda row: (-row["adoption_rate"], -row["avatar_issues"], row["engineer"].casefold()))

        technology_totals: dict[str, int] = {}
        mode_totals: dict[str, int] = {}
        for row in period_uses:
            technology_totals[row["technology"]] = technology_totals.get(row["technology"], 0) + row["uses"]
            mode_totals[row["use_kind"]] = mode_totals.get(row["use_kind"], 0) + row["uses"]
        period_feedback = [row for row in feedback if start_day <= row["day"] < end_day]
        all_issue_cases = set().union(*cases_by_engineer.values()) if cases_by_engineer else set()
        avatar_issues = len(all_issue_cases & used_cases)
        non_use_counts: dict[str, int] = {}
        period_ineligible_cases: set[str] = set()
        period_waiting_logs_cases: set[str] = set()
        for case_number in all_issue_cases - used_cases:
            entry = non_use_reasons.get(case_number)
            if entry and entry.get("reason_code") in AVATAR_NON_USE_REASON_MAP:
                code = entry["reason_code"]
                non_use_counts[code] = non_use_counts.get(code, 0) + 1
                if code in AVATAR_INELIGIBLE_REASON_CODES:
                    period_ineligible_cases.add(case_number)
                if code == AVATAR_WAITING_LOGS_REASON_CODE:
                    period_waiting_logs_cases.add(case_number)
        period_useful_cases = {
            case_number
            for case_number in all_issue_cases & used_cases
            if (result_feedback.get(case_number) or {}).get("feedback_code") == AVATAR_RESULT_USEFUL_CODE
        }
        period_partial_cases = {
            case_number
            for case_number in all_issue_cases & used_cases
            if (result_feedback.get(case_number) or {}).get("feedback_code") == AVATAR_RESULT_PARTIAL_CODE
        }
        period_not_useful_cases = {
            case_number
            for case_number in all_issue_cases & used_cases
            if (result_feedback.get(case_number) or {}).get("feedback_code") == AVATAR_RESULT_NOT_USEFUL_CODE
        }
        period_needs_improvement_count = len(period_partial_cases) + len(period_not_useful_cases)
        period_rated_result_issues = len(period_useful_cases) + period_needs_improvement_count
        period_unrated_result_issues = max(0, avatar_issues - period_rated_result_issues)
        period_eligible_issues = len(all_issue_cases) - len(period_ineligible_cases)
        payload_periods[period] = {
            "start": start_day.isoformat(),
            "end_exclusive": end_day.isoformat(),
            "total_issues": len(all_issue_cases),
            "avatar_issues": avatar_issues,
            "manual_issues": len(all_issue_cases) - avatar_issues,
            "ineligible_issues": len(period_ineligible_cases),
            "waiting_on_logs_issues": len(period_waiting_logs_cases),
            "result_feedback_count": period_needs_improvement_count,
            "useful_result_issues": len(period_useful_cases),
            "partial_result_issues": len(period_partial_cases),
            "not_useful_result_issues": len(period_not_useful_cases),
            "not_ideal_result_issues": period_needs_improvement_count,
            "rated_result_issues": period_rated_result_issues,
            "unrated_result_issues": period_unrated_result_issues,
            "useful_result_rate": round(len(period_useful_cases) * 100 / period_rated_result_issues, 1) if period_rated_result_issues else 0.0,
            "eligible_issues": period_eligible_issues,
            "adoption_rate": round(avatar_issues * 100 / len(all_issue_cases), 1) if all_issue_cases else 0.0,
            "eligible_adoption_rate": round(avatar_issues * 100 / period_eligible_issues, 1) if period_eligible_issues else 0.0,
            "uses": sum(row["uses"] for row in period_uses),
            "analyses": sum(row["analyses"] for row in period_uses),
            "chats": sum(row["chats"] for row in period_uses),
            "active_users": len({row["user_name"] for row in period_uses if row["user_name"]}),
            "engineers": engineers,
            "technologies": [
                {"name": name, "uses": total}
                for name, total in sorted(technology_totals.items(), key=lambda item: (-item[1], item[0].casefold()))
            ],
            "use_modes": [
                {"name": name, "uses": total}
                for name, total in sorted(mode_totals.items(), key=lambda item: (-item[1], item[0].casefold()))
            ],
            "non_use_reasons": [
                {"code": code, "name": AVATAR_NON_USE_REASON_MAP[code], "uses": total}
                for code, total in sorted(non_use_counts.items(), key=lambda item: (-item[1], item[0]))
            ],
            "feedback": {
                "positive": sum(row["positive"] for row in period_feedback),
                "negative": sum(row["negative"] for row in period_feedback),
                "signals": sum(row["positive"] + row["negative"] for row in period_feedback),
            },
        }

    current_week = ranges["week"][0]
    trend: list[dict] = []
    for offset in range(11, -1, -1):
        start_day = current_week - timedelta(weeks=offset)
        end_day = start_day + timedelta(days=7)
        week_uses = [row for row in uses if start_day <= row["day"] < end_day]
        trend.append({
            "week": start_day.isoformat(),
            "uses": sum(row["uses"] for row in week_uses),
            "avatar_cases": len({
                row["case_number"]
                for row in week_uses
                if row["case_number"] and (row["uses"] > 0 or row["analyses"] > 0 or row["chats"] > 0)
            }),
            "active_users": len({
                row["user_name"]
                for row in week_uses
                if row["user_name"] and (row["uses"] > 0 or row["analyses"] > 0 or row["chats"] > 0)
            }),
        })

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of.isoformat(),
        "definition": "Raw adoption = AVATAR cases / all IPS cases. Eligible adoption excludes cases tagged as insufficient debug data or non-technical/admin.",
        "non_use_reason_options": [
            {
                "code": code,
                "label": label,
                "ineligible": code in AVATAR_INELIGIBLE_REASON_CODES,
                "waiting_on_logs": code == AVATAR_WAITING_LOGS_REASON_CODE,
            }
            for code, label in AVATAR_NON_USE_REASONS
        ],
        "result_feedback_options": [
            {"code": code, "label": label}
            for code, label in AVATAR_RESULT_FEEDBACK_OPTIONS
        ],
        "result_failure_reason_options": [
            {"code": code, "label": label}
            for code, label in AVATAR_RESULT_FAILURE_REASONS
        ],
        "avatar_skill_options": list(AVATAR_SKILL_OPTIONS),
        "periods": payload_periods,
        "trend": trend,
    }


def _read_avatar_weekly_briefing(path: Path | None = None) -> dict | None:
    target = path or AVATAR_WEEKLY_BRIEFING_PATH
    if not target.is_file():
        return None
    data = _read_json(target)
    if not isinstance(data, dict):
        return None
    if not (data.get("headline") or data.get("executive_summary") or data.get("action_items")):
        return None
    return data


def _load_avatar_usage() -> dict:
    today = date.today()
    year_start = today.replace(month=1, day=1)
    trend_start = today - timedelta(days=today.weekday()) - timedelta(weeks=11)
    query_start = min(year_start, trend_start)
    connection, pooled_connection = _yearly_db_connection()
    try:
        with connection.cursor() as cursor:
            issue_rows = []
            seen_cases = set()
            active_where = (
                "COALESCE(UPPER(TRIM(ips_status::text)), '') <> 'CLOSED' "
                "AND COALESCE(UPPER(TRIM(ips_sub_status::text)), '') NOT IN "
                "('CLOSED', 'CLOSE-PENDING', 'CLOSE PENDING', 'CLOSE_PENDING', "
                "'PENDING-CLOSED', 'PENDING CLOSED', 'PENDING_CLOSED')"
            )
            for source_priority, table in enumerate(("ips_jira_bugs_v2", "ips_jira_bugs")):
                cursor.execute(
                    "SELECT engineer, ips_case_number::text AS case_number, "
                    "COALESCE(ips_created_date, jira_created_date)::date AS issue_day, "
                    "ips_title AS title, ips_url AS url "
                    f"FROM {table} "
                    "WHERE ips_case_number IS NOT NULL "
                    "AND COALESCE(ips_created_date, jira_created_date)::date >= %s "
                    f"AND {active_where}",
                    (query_start,),
                )
                for engineer, case_number, issue_day, title, url in cursor.fetchall():
                    normalized_case = _normalize_avatar_case_number(case_number)
                    if not normalized_case or normalized_case in seen_cases:
                        continue
                    seen_cases.add(normalized_case)
                    issue_rows.append({
                        "engineer": engineer,
                        "case_number": normalized_case,
                        "issue_day": issue_day,
                        "title": title,
                        "url": url,
                        "is_active": True,
                        "source_priority": source_priority,
                    })
            cursor.execute(
                "SELECT day, user_name, case_nbr, use_kind, technology, uses, analyses, chats "
                "FROM avatar_gold_use WHERE day >= %s",
                (query_start,),
            )
            use_rows = [
                dict(zip(("day", "user_name", "case_nbr", "use_kind", "technology", "uses", "analyses", "chats"), row))
                for row in cursor.fetchall()
            ]
            cursor.execute(
                "SELECT day, 'General'::text AS source, thumbs_up, thumbs_down "
                "FROM avatar_gold_feedback WHERE day >= %s "
                "UNION ALL "
                "SELECT day, 'Skill'::text AS source, thumbs_up, thumbs_down "
                "FROM avatar_gold_skill_feedback WHERE day >= %s",
                (query_start, query_start),
            )
            feedback_rows = [
                {"day": day, "source": source, "thumbs_up": thumbs_up, "thumbs_down": thumbs_down}
                for day, source, thumbs_up, thumbs_down in cursor.fetchall()
            ]
    finally:
        if pooled_connection:
            YEARLY_DB_POOL.putconn(connection, close=bool(connection.closed))
        else:
            connection.close()
    payload = _build_avatar_usage_payload(
        issue_rows,
        use_rows,
        feedback_rows,
        today,
        non_use_reasons=_read_avatar_non_use_reasons(),
        result_feedback=_read_avatar_result_feedback(),
    )
    payload["latest_weekly_briefing"] = _read_avatar_weekly_briefing()
    return payload


def _initialize_yearly_db_pool() -> None:
    global YEARLY_DB_POOL
    with YEARLY_DB_POOL_LOCK:
        if YEARLY_DB_POOL is not None:
            return
        db = Sherlock.PostgresCustomerEngineeringDb
        YEARLY_DB_POOL = ThreadedConnectionPool(
            1,
            4,
            dbname=db.database,
            user=db.user,
            password=db.password,
            host=db.host,
            port=db.port,
            connect_timeout=10,
        )


def _close_yearly_db_pool() -> None:
    global YEARLY_DB_POOL
    with YEARLY_DB_POOL_LOCK:
        if YEARLY_DB_POOL is not None:
            YEARLY_DB_POOL.closeall()
            YEARLY_DB_POOL = None


def _yearly_db_connection() -> tuple[Any, bool]:
    with YEARLY_DB_POOL_LOCK:
        pool = YEARLY_DB_POOL
    if pool is not None:
        connection = pool.getconn()
        connection.autocommit = True
        return connection, True

    db = Sherlock.PostgresCustomerEngineeringDb
    return psycopg2.connect(
        dbname=db.database,
        user=db.user,
        password=db.password,
        host=db.host,
        port=db.port,
        connect_timeout=10,
    ), False


def _fallback_jira_is_sw_change(row: dict[str, Any]) -> bool:
    status = str(row.get("jira_status") or "").strip().casefold()
    if status == "implemented":
        return True
    if status in {"closed", "verify"}:
        reason = str(row.get("jira_state_reason") or "").strip().casefold()
        return "fixed" in reason
    return False


def _overlay_legacy_jira_sw_change(
    cursor: Any,
    records: list[dict[str, Any]],
    available_by_table: dict[str, set[str]],
    data_table: str,
) -> None:
    if data_table == LEGACY_ISSUE_TABLE or not records:
        return
    if any(row.get("jira_is_sw_change") is True for row in records):
        return

    jira_ids: list[str] = []
    seen: set[str] = set()
    for row in records:
        raw_id = row.get("jira_id") or row.get("ips_jira_id")
        jira_id = "" if raw_id is None else str(raw_id).strip()
        if not jira_id or jira_id.upper() == "NA":
            continue
        key = jira_id.casefold()
        if key not in seen:
            seen.add(key)
            jira_ids.append(jira_id)

    if not jira_ids:
        return

    legacy_sw_change: dict[str, bool] = {}
    legacy_cols = available_by_table.get(LEGACY_ISSUE_TABLE, set())
    if {"jira_id", "jira_is_sw_change"}.issubset(legacy_cols):
        cursor.execute(
            sql.SQL(
                "SELECT jira_id, BOOL_OR(COALESCE(jira_is_sw_change, FALSE)) "
                "FROM {table} WHERE jira_id = ANY(%s) GROUP BY jira_id"
            ).format(table=sql.Identifier(LEGACY_ISSUE_TABLE)),
            (jira_ids,),
        )
        for jira_id, is_sw_change in cursor.fetchall():
            if jira_id is not None:
                legacy_sw_change[str(jira_id).strip().casefold()] = bool(is_sw_change)

    for row in records:
        raw_id = row.get("jira_id") or row.get("ips_jira_id")
        jira_id = "" if raw_id is None else str(raw_id).strip()
        if not jira_id or jira_id.upper() == "NA":
            continue
        key = jira_id.casefold()
        if key in legacy_sw_change:
            row["jira_is_sw_change"] = legacy_sw_change[key]
        else:
            row["jira_is_sw_change"] = _fallback_jira_is_sw_change(row)


def _load_yearly_issues(
    selected_year: int | None = None, source_table: str = FIELD_ISSUE_TABLE
) -> dict:
    if source_table not in {FIELD_ISSUE_TABLE, TEAM_LOADING_TEST_TABLE}:
        raise ValueError("Unsupported issue source table")
    if selected_year is not None and selected_year < YEARLY_ISSUE_MIN_YEAR:
        selected_year = None
    connection, pooled_connection = _yearly_db_connection()
    try:
        with connection.cursor() as cursor:
            source_tables = [source_table]
            if source_table == TEAM_LOADING_TEST_TABLE:
                source_tables.insert(0, FIELD_ISSUE_TABLE)
                source_tables.append(LEGACY_ISSUE_TABLE)
            use_legacy = LEGACY_ISSUE_TABLE in source_tables

            available_by_table: dict[str, set[str]] = {}
            years_by_table: dict[str, list[int]] = {}
            source_tables = list(dict.fromkeys(source_tables))
            cursor.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_name = ANY(%s) AND table_schema = ANY(current_schemas(false))",
                (source_tables,),
            )
            for table_name, column_name in cursor.fetchall():
                available_by_table.setdefault(table_name, set()).add(column_name)

            year_queries = []
            year_query_tables = []
            for table_name in source_tables:
                available = available_by_table.setdefault(table_name, set())
                years_by_table[table_name] = []
                if "ips_created_date" not in available:
                    if table_name == source_table:
                        raise RuntimeError(f"ips_created_date is not available in {table_name}")
                    continue

                bug_created_date = _yearly_bug_created_date_sql(available)
                year_queries.append(
                    sql.SQL(
                        "SELECT DISTINCT %s::text AS table_name, "
                        "EXTRACT(YEAR FROM ({bug_created_date}))::int AS issue_year "
                        "FROM {table} WHERE ({bug_created_date}) IS NOT NULL"
                    ).format(table=sql.Identifier(table_name), bug_created_date=bug_created_date)
                )
                year_query_tables.append(table_name)

            if year_queries:
                cursor.execute(
                    sql.SQL("SELECT * FROM ({}) AS available_years ORDER BY table_name, issue_year DESC").format(
                        sql.SQL(" UNION ALL ").join(year_queries)
                    ),
                    tuple(year_query_tables),
                )
                for table_name, issue_year in cursor.fetchall():
                    if issue_year is None or int(issue_year) < YEARLY_ISSUE_MIN_YEAR:
                        continue
                    is_legacy_year = int(issue_year) < LEGACY_ISSUE_CUTOFF_YEAR
                    if use_legacy and is_legacy_year != (table_name == LEGACY_ISSUE_TABLE):
                        continue
                    years_by_table[table_name].append(int(issue_year))
            years = sorted({year for table_years in years_by_table.values() for year in table_years}, reverse=True)
            if selected_year is None:
                selected_year = CURRENT_YEAR if CURRENT_YEAR in years else (years[0] if years else CURRENT_YEAR)

            data_table = next(
                (table for table in source_tables if selected_year in years_by_table.get(table, [])),
                source_table,
            )
            available = available_by_table[data_table]
            records: list[dict] = []
            columns = [name for name in YEARLY_ISSUE_COLUMNS if name in available]
            if selected_year in years_by_table.get(data_table, []):
                cursor.execute(
                    sql.SQL(
                        "SELECT {columns} FROM {table} "
                        "WHERE ({bug_created_date}) >= make_date(%s, 1, 1) "
                        "AND ({bug_created_date}) < make_date(%s, 1, 1)"
                    ).format(
                        columns=sql.SQL(", ").join(map(sql.Identifier, columns)),
                        table=sql.Identifier(data_table),
                        bug_created_date=_yearly_bug_created_date_sql(available),
                    ),
                    (selected_year, selected_year + 1),
                )
                records = [dict(zip(columns, row)) for row in cursor.fetchall()]
                _overlay_legacy_jira_sw_change(cursor, records, available_by_table, data_table)
    finally:
        if pooled_connection:
            YEARLY_DB_POOL.putconn(connection, close=bool(connection.closed))
        else:
            connection.close()

    engineers = aggregate_yearly_records(records, "engineer", selected_year)
    oem_records = filter_oem_view_records(records)
    customers = aggregate_yearly_records(oem_records, "customer", selected_year)
    annual_issues = yearly_weight_rows(records, "engineer", year=selected_year)
    annual_queue = _case_reader_queue_for_weight_rows(annual_issues)
    _start_case_reader_backfill(annual_queue)
    weighting_resources: dict[str, Any] = {}
    engineer_loading, engineer_note = _yearly_weighted_loading(
        records, "engineer", selected_year, weighting_resources
    )
    customer_loading, customer_note = _yearly_weighted_loading(
        oem_records, "customer", selected_year, weighting_resources
    )
    reader_comparisons = weighting_resources.get("reader_comparisons", [])
    _attach_team_loading_ownership([{"issue_details": reader_comparisons}])
    for row in engineers["groups"]:
        row["weighted_loading"] = engineer_loading.get(row["name"].casefold(), 0.0)
    engineers["total"]["weighted_loading"] = round(sum(engineer_loading.values()), 2)
    for row in customers["groups"]:
        row["weighted_loading"] = customer_loading.get(row["name"].casefold(), 0.0)
    customers["total"]["weighted_loading"] = round(sum(customer_loading.values()), 2)

    return {
        "selected_year": selected_year,
        "years": years,
        "engineers": engineers,
        "customers": customers,
        "case_reader_comparisons": reader_comparisons,
        "turnaround_records": turnaround_issue_records(records)
        if set(TURNAROUND_DURATION_FIELDS).issubset(available)
        else [],
        "closed_unpromoted_ips_records": closed_unpromoted_ips_records(records)
        if "ips_closed_date" in available
        else [],
        "ips_closure_missing_columns": [] if "ips_closed_date" in available else ["ips_closed_date"],
        "turnaround_missing_columns": sorted(set(TURNAROUND_DURATION_FIELDS) - available),
        "source_table": data_table,
        "weighting_message": engineer_note or customer_note,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


TEAM_LOADING_MODEL_CACHE: tuple[tuple, tuple] | None = None
TEAM_LOADING_MODEL_LOCK = threading.Lock()


def _team_loading_model_config() -> tuple[dict, tuple[dict, dict, float]] | None:
    global TEAM_LOADING_MODEL_CACHE
    model_path = ROOT / "models" / "issue_category_model.joblib"
    weight_map_path = WEIGHT_MAP_PATH
    if not model_path.is_file() or not weight_map_path.is_file():
        return None

    model_stat = model_path.stat()
    weight_stat = weight_map_path.stat()
    signature = (
        str(model_path), model_stat.st_mtime_ns, model_stat.st_size,
        str(weight_map_path), weight_stat.st_mtime_ns, weight_stat.st_size,
    )
    with TEAM_LOADING_MODEL_LOCK:
        if TEAM_LOADING_MODEL_CACHE is not None and TEAM_LOADING_MODEL_CACHE[0] == signature:
            return TEAM_LOADING_MODEL_CACHE[1]
        config = (
            category_model.load_category_model(str(model_path)),
            category_model.load_weight_map(str(weight_map_path)),
        )
        TEAM_LOADING_MODEL_CACHE = (signature, config)
        return config


def _attach_team_loading_ownership(rows: list[dict]) -> list[dict]:
    reader_predictions = dict(_case_reader_payload()["predictions"])
    reader_comparisons = _case_reader_only_predictions()
    for key, prediction in reader_predictions.items():
        if not isinstance(prediction, dict) or prediction.get("refined") is True:
            continue
        raw_key = str(key or "").strip()
        normalized_key = raw_key.lstrip("0") if raw_key.isdigit() else raw_key.upper()
        if normalized_key:
            reader_comparisons[normalized_key] = prediction
    disk_predictions = _read_json(CASE_READER_CACHE_PATH)
    for key, prediction in disk_predictions.items():
        if key not in reader_predictions:
            reader_predictions[key] = prediction
    jira_predictions = _read_json(JIRA_OWNERSHIP_CACHE_PATH)
    for row in rows:
        for issue in row.get("issue_details") or []:
            ips_case_number = str(issue.get("ips_case_number") or "").strip()
            jira_id = str(issue.get("jira_id") or "").strip()
            hsd_id = str(issue.get("hsd_id") or "").strip()
            comparison = reader_comparisons.get(category_model.category_override_key(issue)) or {}
            if comparison.get("category") or comparison.get("domain"):
                issue["case_reader"] = {
                    "category": str(comparison.get("category") or "").strip(),
                    "domain": str(comparison.get("domain") or "").strip(),
                    "subcategory": str(comparison.get("subcategory") or "").strip(),
                    "reasoning": str(comparison.get("reasoning") or "").strip(),
                    "evidence": [str(item).strip() for item in (comparison.get("evidence") or []) if isinstance(item, str) and item.strip()],
                    "confidence": comparison.get("confidence"),
                }
            prediction = reader_predictions.get(ips_case_number) or reader_predictions.get(jira_id) or reader_predictions.get(hsd_id) or {}
            ownership_source = "case_reader" if prediction else ""
            if not ips_case_number and str(prediction.get("action_owner") or "").strip() in {"", "unknown"}:
                jira_prediction = jira_predictions.get(jira_id) or {}
                if jira_prediction:
                    prediction = jira_prediction
                    ownership_source = "jira_comments"
                else:
                    assignment_prediction = _jira_assignment_ownership(issue)
                    if assignment_prediction:
                        prediction = assignment_prediction
                        ownership_source = "jira_assignment"
            issue["action_owner"] = str(prediction.get("action_owner") or "").strip()
            issue["next_action"] = str(prediction.get("next_action") or "").strip()[:300]
            issue["ownership_source"] = ownership_source
    return rows


def _jira_assignment_ownership(issue: dict) -> dict[str, str]:
    external_assignee = str(issue.get("jira_external_assignee") or "").strip()
    assignee = str(issue.get("jira_assignee") or "").strip()
    if external_assignee and external_assignee.upper() != "NA":
        return {
            "action_owner": "customer",
            "next_action": f"{external_assignee} to take the next Jira action.",
        }
    if assignee and assignee.upper() != "NA":
        return {
            "action_owner": "intel",
            "next_action": f"{assignee} to take the next Jira action.",
        }
    return {}


def _jira_comment_ownership(comments: list[tuple[str, str, str]]) -> dict[str, str]:
    rows = [row for row in normalize_comments(comments) if row["author"].lower().startswith("jira ")]
    if not rows:
        return {}
    if customer_is_pending(rows):
        return {
            "action_owner": "customer",
            "next_action": "Customer to respond to the latest Jira request.",
        }
    latest_author = rows[-1]["author"].strip().casefold()
    if latest_author.startswith("jira customer") or latest_author.startswith("jira agent"):
        return {
            "action_owner": "intel",
            "next_action": "Intel to review the latest Jira update and take the next action.",
        }
    return {}


def _run_team_loading_jira_ownership(jira_by_key: dict[str, str]) -> None:
    try:
        comments_by_key = _fetch_case_reader_jira_comments(jira_by_key)
        existing = _read_json(JIRA_OWNERSHIP_CACHE_PATH)
        updated = dict(existing)
        for key, comments in comments_by_key.items():
            ownership = _jira_comment_ownership(comments)
            if ownership:
                updated[key] = {
                    **ownership,
                    "ownership_source": "jira_comments",
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
        JIRA_OWNERSHIP_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp_path = JIRA_OWNERSHIP_CACHE_PATH.with_suffix(".tmp")
        temp_path.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, JIRA_OWNERSHIP_CACHE_PATH)
    finally:
        with JIRA_OWNERSHIP_LOCK:
            JIRA_OWNERSHIP_STATE["running"] = False


def _start_team_loading_jira_ownership(rows: list[dict]) -> None:
    jira_by_key = {
        str(issue.get("jira_id") or "").strip(): str(issue.get("jira_id") or "").strip()
        for row in rows
        for issue in row.get("issue_details") or []
        if not str(issue.get("ips_case_number") or "").strip()
        and str(issue.get("jira_id") or "").strip()
    }
    if not jira_by_key or not Sherlock.Jira.server or not Sherlock.Jira.username or not Sherlock.Jira.password:
        return
    keys = json.dumps(sorted(jira_by_key), separators=(",", ":"))
    now = datetime.now().timestamp()
    with JIRA_OWNERSHIP_LOCK:
        if JIRA_OWNERSHIP_STATE["running"]:
            return
        if (
            JIRA_OWNERSHIP_STATE["keys"] == keys
            and now - float(JIRA_OWNERSHIP_STATE["last_started"]) < JIRA_OWNERSHIP_REFRESH_SECONDS
        ):
            return
        JIRA_OWNERSHIP_STATE.update(running=True, keys=keys, last_started=now)
    threading.Thread(
        target=_run_team_loading_jira_ownership,
        args=(jira_by_key,),
        daemon=True,
    ).start()


def _team_loading_case_reader_queue(base_queue: dict[str, dict], rows: list[dict]) -> dict[str, dict]:
    queue = dict(base_queue)
    for row in rows:
        engineer = str(row.get("name") or "").strip() or "Unassigned"
        for issue in row.get("issue_details") or []:
            case_number = str(issue.get("ips_case_number") or "").strip()
            jira_id = str(issue.get("jira_id") or "").strip()
            hsd_id = str(issue.get("hsd_id") or "").strip()
            issue_key = case_number or jira_id or hsd_id
            if not issue_key or issue_key in queue or issue.get("is_stale"):
                continue
            queue[issue_key] = {
                "ips_case_number": case_number,
                "ips_title": str(issue.get("ips_title") or "").strip(),
                "ips_url": "",
                "ips_status": str(issue.get("issue_status") or "").strip(),
                "jira_id": jira_id,
                "hsd_id": hsd_id,
                "engineer": engineer,
                "created": str(issue.get("created") or "").strip(),
                "technology": str(issue.get("technology") or "").strip(),
                "predicted_category": str(issue.get("category") or "").strip(),
                "confidence": 0.0,
                "ml_secondary_category": None,
            }
    return queue


def _case_reader_queue_for_weight_rows(rows: list[dict]) -> dict[str, dict]:
    issues = [{
        "source_type": row.get("source_type"),
        "ips_case_number": row.get("ips_case_number"),
        "jira_id": row.get("jira_id"),
        "hsd_id": row.get("hsd_id"),
        "ips_title": row.get("title"),
        "technology": row.get("technology"),
    } for row in rows]
    return _team_loading_case_reader_queue({}, [{"issue_details": issues}])


def _load_test_team_loading(*, include_wifi_roster: bool = False) -> dict:
    from offload_reporter_issues import (
        ALLOWED_REPORTERS,
        DbConnector,
        _build_combined_trial_table_data,
        _build_weighted_summary,
        _get_reporter_current_breakdown,
        _groups_for_reporter,
        _load_weight_category_display_order,
        _validate_table_name,
    )

    table_name = TEAM_LOADING_TEST_TABLE
    _validate_table_name(table_name)
    connection, pooled_connection = _yearly_db_connection()
    db = DbConnector(connection=connection)
    try:
        stale_days = int(os.environ.get("STALE_DAYS", "90"))
        breakdown = _get_reporter_current_breakdown(db, table_name, stale_days, filter_allowed=True)
        weighted_summary: dict = {}
        weighted_category_rows: list = []
        issue_details_by_reporter: dict = {}
        if breakdown:
            model_config = _team_loading_model_config()
            weighted_summary, weighted_category_rows, issue_details_by_reporter = _build_weighted_summary(
                db,
                table_name,
                breakdown,
                model_path=str(ROOT / "models" / "issue_category_model.joblib"),
                weight_map_path=str(WEIGHT_MAP_PATH),
                model_config=model_config,
                category_overrides=_reviewed_category_overrides(),
                use_llm=False,
                include_stale_linked=True,
            )
            if include_wifi_roster and not weighted_summary:
                raise ValueError("Weighted loading is unavailable. Please try again later.")
        category_order = _load_weight_category_display_order(str(WEIGHT_MAP_PATH))
        categories, rows = _build_combined_trial_table_data(
            breakdown,
            weighted_summary,
            weighted_category_rows,
            preferred_categories=category_order,
            issue_details_by_reporter=issue_details_by_reporter,
            required_reporters=["Sam Hsu"] + ([name for name in ALLOWED_REPORTERS if "wifi" in _groups_for_reporter(name)] if include_wifi_roster else []),
        )
    finally:
        db.close()
        if pooled_connection:
            pool = YEARLY_DB_POOL
            if pool is not None:
                pool.putconn(connection, close=bool(connection.closed))
        else:
            connection.close()

    case_reader_queue = _team_loading_case_reader_queue({}, rows)
    _start_case_reader_backfill(case_reader_queue)
    _start_team_loading_jira_ownership(rows)
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "categories": categories,
        "rows": _attach_team_loading_ownership(rows),
        "available": True,
        "case_reader_enabled": _case_reader_enabled(),
        "selected_date": "latest",
        "source_table": table_name,
        "jira_base_url": Sherlock.Jira.server.rstrip("/"),
    }


API_PAYLOAD_FRESH_SECONDS = 120
API_PAYLOAD_CACHE: dict[tuple, dict] = {}
API_PAYLOAD_LOCK = threading.Lock()


def _cached_api_payload(key: tuple, loader, force: bool = False) -> dict:
    """Serve the last payload instantly; refresh in the background once it is stale."""
    with API_PAYLOAD_LOCK:
        entry = API_PAYLOAD_CACHE.setdefault(
            key,
            {"payload": None, "at": 0.0, "refreshing": False, "generation": 0, "lock": threading.Lock()},
        )
        payload = entry["payload"]
        stale = datetime.now().timestamp() - entry["at"] >= API_PAYLOAD_FRESH_SECONDS
        start_background = payload is not None and stale and not force and not entry["refreshing"]
        if start_background:
            entry["refreshing"] = True

    def refresh() -> dict:
        with entry["lock"]:
            with API_PAYLOAD_LOCK:
                started = datetime.now().timestamp()
                generation = entry.get("generation", 0)
                if not force and entry["payload"] is not None and started - entry["at"] < API_PAYLOAD_FRESH_SECONDS:
                    return entry["payload"]
            try:
                result = loader()
                with API_PAYLOAD_LOCK:
                    if entry.get("generation", 0) == generation:
                        entry.update(payload=result, at=datetime.now().timestamp())
                return result
            finally:
                with API_PAYLOAD_LOCK:
                    entry["refreshing"] = False

    if start_background:
        threading.Thread(target=refresh, daemon=True).start()
        return payload
    if payload is not None and not stale and not force:
        return payload
    return refresh()


def _invalidate_api_payloads() -> None:
    with API_PAYLOAD_LOCK:
        for entry in API_PAYLOAD_CACHE.values():
            entry["payload"] = None
            entry["at"] = 0.0
            entry["generation"] = entry.get("generation", 0) + 1


def _cached_team_loading(force: bool = False) -> dict:
    return _cached_api_payload(("loading-v2",), _load_test_team_loading, force)


def _cached_yearly_issues(selected_year: int | None, source_table: str, force: bool = False) -> dict:
    return _cached_api_payload(
        ("yearly-issues", selected_year, source_table),
        lambda: _load_yearly_issues(selected_year, source_table),
        force,
    )


def _warm_test_team_loading_resources() -> None:
    from offload_reporter_issues import DbConnector, _get_table_columns

    try:
        _team_loading_model_config()
    except Exception as exc:
        print(f"[dashboard] Could not warm Team loading model ({type(exc).__name__}).")

    connection, pooled_connection = _yearly_db_connection()
    db = DbConnector(connection=connection)
    try:
        _get_table_columns(db, TEAM_LOADING_TEST_TABLE)
    finally:
        db.close()
        if pooled_connection:
            pool = YEARLY_DB_POOL
            if pool is not None:
                pool.putconn(connection, close=bool(connection.closed))
        else:
            connection.close()


def _read_json(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _prize_like_counts() -> dict[str, int]:
    state = _read_json(PRIZE_LIKES_PATH)
    counts = state.get("counts") or {}
    return {
        str(photo_id): max(0, int(value or 0))
        for photo_id, value in counts.items()
        if str(photo_id).strip()
    }


def _prize_photo_payload(voter_id: str = "") -> dict:
    state = _read_json(PRIZE_ALBUM_STATE_PATH)
    photo_ids = [str(value or "").strip() for value in state.get("photo_ids", []) if str(value or "").strip()]
    image_urls = [str(value or "").strip() for value in state.get("photo_urls", []) if str(value or "").strip()]
    likes = _read_json(PRIZE_LIKES_PATH)
    voters = likes.get("voters") or {}
    return {
        "photo_ids": photo_ids,
        "image_urls": image_urls,
        "photo_count": len(image_urls),
        "like_counts": _prize_like_counts(),
        "liked_photo_id": str((voters or {}).get(str(voter_id)) or "") if voter_id else "",
        "last_checked_at": str(state.get("last_checked_at") or "").strip(),
        "album_url": os.environ.get("PRIZE_ALBUM_URL", "https://photos.app.goo.gl/nGhPx6gMRjqmHste7"),
    }


def _save_prize_like(photo_id: str, voter_id: str) -> dict:
    photo_id = str(photo_id or "").strip()
    voter_id = str(voter_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", voter_id):
        raise ValueError("Invalid voter id.")
    album_state = _read_json(PRIZE_ALBUM_STATE_PATH)
    valid_photo_ids = {str(value or "").strip() for value in album_state.get("photo_ids", [])}
    if photo_id not in valid_photo_ids:
        raise ValueError("Prize photo is not in the current album.")
    with PRIZE_LIKES_LOCK:
        state = _read_json(PRIZE_LIKES_PATH)
        counts = dict(state.get("counts") or {})
        voters = dict(state.get("voters") or {})
        previous = str(voters.get(voter_id) or "")
        if previous and int(counts.get(previous) or 0) > 0:
            counts[previous] = int(counts.get(previous) or 0) - 1
        if previous == photo_id:
            voters.pop(voter_id, None)
        else:
            counts[photo_id] = int(counts.get(photo_id) or 0) + 1
            voters[voter_id] = photo_id
        PRIZE_LIKES_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp_path = PRIZE_LIKES_PATH.with_suffix(".tmp")
        temp_path.write_text(json.dumps({"counts": counts, "voters": voters}, ensure_ascii=False), encoding="utf-8")
        os.replace(temp_path, PRIZE_LIKES_PATH)
    return _prize_photo_payload(voter_id)


def _file_date(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).date().isoformat() if path.exists() else ""


def _category_labels() -> list[str]:
    labels = _read_json(CATEGORY_CONFIG_PATH).get("default_categories") or []
    if not labels and CATEGORY_CACHE["bundle"]:
        labels = CATEGORY_CACHE["bundle"].get("labels") or []
    labels = [*labels, "INF"]
    return sorted({str(label).strip() for label in labels if str(label).strip()}, key=str.casefold)


def _category_model_status() -> dict:
    metrics = _read_json(CATEGORY_METRICS_PATH)
    report = metrics.get("classification_report") or {}
    per_category = [
        {
            "category": name,
            "precision": values.get("precision"),
            "recall": values.get("recall"),
            "f1": values.get("f1-score"),
            "support": values.get("support"),
        }
        for name, values in report.items()
        if isinstance(values, dict) and name not in ("macro avg", "weighted avg")
    ]
    weekly_dirs = sorted((CATEGORY_TUNING_DIR / "tuning_outputs").glob("weekly_*"))
    decision = _read_json(weekly_dirs[-1] / "model_promotion_decision.json") if weekly_dirs else {}
    label_files = [
        path
        for folder in ("CFE_input", "CFE_reviewed_issue")
        for path in (CATEGORY_TUNING_DIR / folder).glob("*.csv")
        if path.resolve() != CATEGORY_REVIEW_PATH.resolve() and path.name.startswith(("weekly_human_labels", "reviewed"))
    ]
    latest_labels = max(label_files, key=lambda path: path.stat().st_mtime, default=None)
    return {
        "available": bool(metrics),
        "model_file": CATEGORY_MODEL_PATH.name,
        "trained_at": _file_date(CATEGORY_METRICS_PATH) or _file_date(CATEGORY_MODEL_PATH),
        "accuracy": metrics.get("accuracy"),
        "macro_f1": (report.get("macro avg") or {}).get("f1-score"),
        "rows_used": metrics.get("rows_used"),
        "test_rows": metrics.get("test_rows_human") or (report.get("macro avg") or {}).get("support"),
        "dropped_rare_labels": metrics.get("dropped_rare_labels") or [],
        "per_category": per_category,
        "latest_weekly_run": weekly_dirs[-1].name.removeprefix("weekly_") if weekly_dirs else "",
        "latest_human_responses": decision.get("human_responses_received"),
        "latest_promoted": decision.get("promoted"),
        "latest_human_labels_at": _file_date(latest_labels) if latest_labels else "",
    }


def _read_category_reviews() -> dict[str, dict]:
    if not CATEGORY_REVIEW_PATH.is_file():
        return {}
    with CATEGORY_REVIEW_PATH.open("r", encoding="utf-8-sig", newline="") as handle:
        reviews = {}
        for row in csv.DictReader(handle):
            issue_key = str(
                row.get("issue_key")
                or row.get("ips_case_number")
                or row.get("jira_id")
                or row.get("hsd_id")
                or ""
            ).strip()
            if issue_key:
                reviews[issue_key] = row
        return reviews


def _reviewed_category_overrides() -> dict[str, str]:
    overrides: dict[str, str] = {}
    for review in _read_category_reviews().values():
        key = category_model.category_override_key(review)
        if str(review.get("is_valid_wireless_issue", "1")).strip().lower() in {"0", "false", "no"}:
            overrides[key] = category_model.NON_WIRELESS_OVERRIDE
            continue
        category = str(review.get("human_category") or "").strip()
        if category:
            overrides[key] = category
    return overrides


def _case_reader_only_predictions() -> dict[str, dict]:
    predictions: dict[str, dict] = {}
    for issue_key, prediction in _read_json(CASE_READER_CACHE_PATH).items():
        if not isinstance(prediction, dict):
            continue
        if (prediction.get("model") != "microsoft-decision-1.1"
                or prediction.get("prompt_version") != CASE_READER_PROMPT_VERSION
            or prediction.get("refined") is not False):
            continue
        raw_key = str(issue_key or "").strip()
        normalized_key = raw_key.lstrip("0") if raw_key.isdigit() else raw_key.upper()
        if normalized_key:
            predictions[normalized_key] = prediction
    return predictions


def _team_loading_category_overrides() -> dict[str, str]:
    """Current-reader categories for active loading; human reviews always win."""
    overrides: dict[str, str] = {}
    if not _case_reader_enabled():
        return _reviewed_category_overrides()
    cache = _read_json(CASE_READER_CACHE_PATH)
    expected_model = _case_reader_model_name()
    expected_extraction_model = _case_reader_extraction_model_name()
    for issue_key, prediction in cache.items():
        if not isinstance(prediction, dict):
            continue
        if prediction.get("prompt_version") != CASE_READER_PROMPT_VERSION:
            continue
        if prediction.get("model") != expected_model:
            continue
        if prediction.get("extraction_model") != expected_extraction_model:
            continue
        category = str(prediction.get("category") or "").strip()
        if not category:
            continue
        if raw_key := str(issue_key or "").strip():
            review = _read_category_reviews().get(raw_key) or {}
            if str(review.get("is_valid_wireless_issue", "1")).strip().lower() in {"0", "false", "no"}:
                continue
        raw_key = str(issue_key or "").strip()
        normalized_key = raw_key.lstrip("0") if raw_key.isdigit() else raw_key.upper()
        if normalized_key:
            overrides[normalized_key] = category
    overrides.update(_reviewed_category_overrides())
    return overrides


def _write_category_reviews(reviews: dict[str, dict]) -> None:
    CATEGORY_REVIEW_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = CATEGORY_REVIEW_PATH.with_suffix(".tmp")
    with temp_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CATEGORY_REVIEW_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(reviews.values(), key=lambda row: row.get("reviewed_at", "")))
    os.replace(temp_path, CATEGORY_REVIEW_PATH)


def _category_technology_expr(available: set[str]) -> str:
    if "technology" in available:
        return "technology::text"
    if "bug_project" not in available:
        return "NULL"
    # Same bug_project -> technology mapping the offload weighting uses.
    return (
        "CASE LOWER(TRIM(COALESCE(bug_project::text, ''))) "
        "WHEN 'wifi' THEN 'WiFi' WHEN 'bt' THEN 'BT' WHEN 'cie' THEN 'Software' WHEN 'wot' THEN 'Tools' ELSE NULL END"
    )


def _strip_html(value: object) -> str:
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", str(value or ""), flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t\r\f\v\xa0]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def _env_details_text(raw: object) -> str:
    raw_text = str(raw or "").strip()
    if not raw_text:
        return ""
    try:
        table = ET.XML(raw_text.replace("<b>", "").replace("</b>", ""))
    except ET.ParseError:
        return _strip_html(raw_text)
    lines = []
    for row in table:
        cells = ["".join(cell.itertext()).strip() for cell in row]
        if len(cells) >= 2 and cells[0] and cells[1] and cells[1].upper() != "NA" and cells[0] != "Question":
            lines.append(f"{cells[0]}: {cells[1]}")
    return "\n".join(lines)


def _env_details_dict(raw: object) -> dict[str, str]:
    values = {}
    for line in _env_details_text(raw).splitlines():
        question, separator, answer = line.partition(": ")
        if separator and question.strip() and answer.strip():
            values[question.strip()] = answer.strip()
    return values


def clean_and_zone_ips_details(title: str, raw_description: object, raw_env: object) -> dict:
    """Normalize raw Snowflake fields into bounded IPS context zones for prediction."""
    return category_model.extract_structured_ips_context(
        title,
        _strip_html(raw_description),
        _env_details_text(raw_env),
    )


def _ips_detail_text(description: object, env_details: object, title: str = "") -> str:
    context = clean_and_zone_ips_details(title, description, env_details)
    return str(context.get("llm_context") or "")[:IPS_DETAIL_MAX_CHARS]


def _ips_case_query(where: str, values: list, chunk_size: int = 500) -> list[tuple]:
    """(CASE_NBR, SUBJECT_TXT, CASE_CREATED_DTM, description, env details) rows; `where` has one `{in}` slot bound per chunk."""
    account = os.getenv("SNOWFLAKE_IPS_ACCOUNT", "").strip()
    database = os.getenv("SNOWFLAKE_IPS_DATABASE", "").strip()
    if snowflake_connector is None or not account or not database:
        raise RuntimeError("Snowflake connector or SNOWFLAKE_IPS_* settings are missing.")
    proxies = {
        "HTTP_PROXY": os.getenv("IPS_HTTP_PROXY", "").strip(),
        "HTTPS_PROXY": os.getenv("IPS_HTTPS_PROXY", "").strip(),
        "NO_PROXY": os.getenv("IPS_NO_PROXY", "").strip() or f"{account}.snowflakecomputing.com",
    }
    table = f"{database}.sales_support_premier_analysis.fact_case"
    rows: list[tuple] = []
    # Snowflake needs the corporate proxy only for this query; restore the env so other requests are unaffected.
    with IPS_PROXY_LOCK:
        saved = {name: os.environ.get(name) for name in proxies}
        os.environ.update({name: value for name, value in proxies.items() if value})
        try:
            connection = snowflake_connector.connect(
                user=os.getenv("SNOWFLAKE_IPS_USER", "").strip(),
                password=os.getenv("SNOWFLAKE_IPS_PASSWORD", "").strip(),
                role=os.getenv("SNOWFLAKE_IPS_ROLE", "").strip(),
                account=account,
                warehouse=os.getenv("SNOWFLAKE_IPS_WAREHOUSE", "").strip(),
                database=database,
                login_timeout=30,
            )
            try:
                with connection.cursor() as cursor:
                    for start in range(0, len(values), chunk_size):
                        chunk = values[start : start + chunk_size]
                        cursor.execute(
                            "SELECT CASE_NBR, SUBJECT_TXT, CASE_CREATED_DTM, ISS_CASE_DESCRIPTION_DSC, ENV_DETAIL_DSC "
                            f"FROM {table} WHERE " + where.format(**{"in": ", ".join(["%s"] * len(chunk))}),
                            chunk,
                        )
                        rows.extend(cursor.fetchall())
            finally:
                connection.close()
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
    return rows


def _fetch_case_reader_comments(case_numbers: list[str]) -> dict[str, list[tuple[str, str, str]]]:
    """Fetch internal IPS thread comments for the private shadow classifier."""
    if not case_numbers:
        return {}
    account = os.getenv("SNOWFLAKE_IPS_ACCOUNT", "").strip()
    database = os.getenv("SNOWFLAKE_IPS_DATABASE", "").strip()
    if snowflake_connector is None or not account or not database:
        raise RuntimeError("Snowflake connector or SNOWFLAKE_IPS_* settings are missing.")
    proxies = {
        "HTTP_PROXY": os.getenv("IPS_HTTP_PROXY", "").strip(),
        "HTTPS_PROXY": os.getenv("IPS_HTTPS_PROXY", "").strip(),
        "NO_PROXY": os.getenv("IPS_NO_PROXY", "").strip() or f"{account}.snowflakecomputing.com",
    }
    fact_table = f"{database}.sales_support_premier_analysis.FACT_CASE"
    comment_table = f"{database}.sales_support_premier_analysis.DIM_CORE_IPS_CASE_COMMENTS"
    by_number = {int(number): str(number) for number in case_numbers}
    rows: list[tuple] = []
    with IPS_PROXY_LOCK:
        saved = {name: os.environ.get(name) for name in proxies}
        os.environ.update({name: value for name, value in proxies.items() if value})
        try:
            connection = snowflake_connector.connect(
                user=os.getenv("SNOWFLAKE_IPS_USER", "").strip(),
                password=os.getenv("SNOWFLAKE_IPS_PASSWORD", "").strip(),
                role=os.getenv("SNOWFLAKE_IPS_ROLE", "").strip(),
                account=account,
                warehouse=os.getenv("SNOWFLAKE_IPS_WAREHOUSE", "").strip(),
                database=database,
                login_timeout=30,
            )
            try:
                with connection.cursor() as cursor:
                    numbers = list(by_number)
                    for start in range(0, len(numbers), 500):
                        chunk = numbers[start : start + 500]
                        cursor.execute(
                            "SELECT f.CASE_NBR, c.CORE_IPS_CREATED_DTM, "
                            "c.CORE_IPS_COMMENT_AUTHOR_TYPE_TXT, c.CORE_IPS_CASE_COMMENT_TXT "
                            f"FROM {fact_table} f JOIN {comment_table} c ON f.CASE_ID = c.CORE_IPS_CASE_ID "
                            "WHERE f.CASE_NBR IN (" + ", ".join(["%s"] * len(chunk)) + ") "
                            "ORDER BY f.CASE_NBR, c.CORE_IPS_CREATED_DTM",
                            chunk,
                        )
                        rows.extend(cursor.fetchall())
            finally:
                connection.close()
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    comments: dict[str, list[tuple[str, str, str]]] = {}
    for case_number, created, author_type, body in rows:
        key = by_number.get(int(case_number))
        text = _strip_html(body)
        if not key or not text:
            continue
        timestamp = created.isoformat(sep=" ") if isinstance(created, datetime) else str(created or "")
        comments.setdefault(key, []).append((timestamp, str(author_type or ""), text))
    return comments


def _jira_comment_text(value: object) -> str:
    """Flatten a Jira comment body, including Atlassian document format payloads."""
    if isinstance(value, str):
        return _strip_html(value)
    if isinstance(value, list):
        return " ".join(filter(None, (_jira_comment_text(item) for item in value)))
    if not isinstance(value, dict):
        return str(value or "").strip()
    direct = str(value.get("text") or "").strip()
    children = _jira_comment_text(value.get("content")) if value.get("content") else ""
    return " ".join(filter(None, (direct, children)))


def _jira_comment_author(author: dict, reporter: dict) -> str:
    """Map Jira identities to the case reader's customer/Intel author types."""
    reporter_ids = {
        str(reporter.get(key) or "").strip().casefold()
        for key in ("accountId", "name", "key", "emailAddress", "displayName")
        if str(reporter.get(key) or "").strip()
    }
    author_ids = {
        str(author.get(key) or "").strip().casefold()
        for key in ("accountId", "name", "key", "emailAddress", "displayName")
        if str(author.get(key) or "").strip()
    }
    return "Jira Customer" if reporter_ids.intersection(author_ids) else "Jira Agent"


def _jira_api_json(path: str) -> dict:
    username = str(Sherlock.Jira.username or "").strip()
    password = str(Sherlock.Jira.password or "").strip()
    server = str(Sherlock.Jira.server or "").rstrip("/")
    if not server or not username or not password:
        raise RuntimeError("Jira credentials are missing.")
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    request = urllib.request.Request(
        f"{server}/{path.lstrip('/')}",
        headers={"Accept": "application/json", "Authorization": f"Basic {token}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _fetch_case_reader_jira_comments(jira_by_case: dict[str, str]) -> dict[str, list[tuple[str, str, str]]]:
    """Fetch recent Jira comments, tagged by whether the author is the reporter."""
    comments: dict[str, list[tuple[str, str, str]]] = {}

    def fetch(item: tuple[str, str]) -> tuple[str, list[tuple[str, str, str]], Exception | None]:
        case_number, jira_id = item
        try:
            issue_path = f"rest/api/3/issue/{quote(jira_id, safe='')}?fields=reporter"
            issue = _jira_api_json(issue_path)
            reporter = (issue.get("fields") or {}).get("reporter") or {}
            comment_path = (
                f"rest/api/3/issue/{quote(jira_id, safe='')}"
                "/comment?maxResults=30&orderBy=-created"
            )
            payload = _jira_api_json(comment_path)
            rows = []
            for comment in payload.get("comments") or []:
                body = _jira_comment_text(comment.get("body") or comment.get("renderedBody"))
                if not body:
                    continue
                author = comment.get("author") or comment.get("updateAuthor") or {}
                rows.append((
                    str(comment.get("created") or ""),
                    _jira_comment_author(author, reporter),
                    body,
                ))
            return case_number, rows, None
        except Exception as exc:
            return case_number, [], exc

    items = [(case, jira_id) for case, jira_id in jira_by_case.items() if jira_id]
    if not items:
        return comments
    with ThreadPoolExecutor(max_workers=4) as pool:
        for case_number, rows, error in pool.map(fetch, items):
            if rows:
                comments[case_number] = rows
            elif error:
                print(f"[dashboard] Jira comments unavailable for {jira_by_case[case_number]} ({type(error).__name__}).")
    return comments


def _fetch_ips_details(case_numbers: list[str]) -> dict[str, dict]:
    """Structured description + environment context per IPS case; empty when Snowflake is unavailable."""
    if not case_numbers:
        return {}
    by_number = {int(number): number for number in case_numbers}
    try:
        rows = _ips_case_query("CASE_NBR IN ({in})", list(by_number))
    except Exception as exc:
        print(f"[dashboard] IPS details fetch failed ({type(exc).__name__}); predicting from titles only.")
        return {}
    details: dict[str, dict] = {}
    for case_number, subject, _created, description, env_details in rows:
        # Snowflake CASE_NBR is zero-padded ("00984509"); key by the queue's form.
        key = by_number.get(int(case_number))
        if key:
            context = clean_and_zone_ips_details(str(subject or ""), description, env_details)
            context["reader_subject"] = str(subject or "")
            context["reader_description"] = _strip_html(description)
            context["reader_env_detail"] = _env_details_dict(env_details)
            details[key] = context
    return details


def _detail_hash(value: object) -> str:
    if isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    else:
        text = str(value or "")
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16] if text else ""


def _case_reader_category(domain: str, subcategory: str) -> str | None:
    """Map only checklist outputs with a defensible dashboard-category equivalent."""
    if domain == "Connectivity":
        return "Roaming" if subcategory == "Roaming" else "Connectivity"
    return {
        "WowLAN": "WowLAN",
        "BSOD": "BSOD",
        "System Hang": "System Hang",
        "UEFI": "UEFI",
        "P2P (Miracast)": "P2P",
        "Yellow Bang": "YB/Lost",
        "Performance": "Performance",
        "HLK": "HLK",
        "Power Consumption (MS)": "Power Consumption",
        "ICPS": "ICPS/Killer",
        "OEM Tools": "OEM Tools",
        "Audio": "Audio",
        "BIOS": "BIOS",
        "MSFT": "MSFT",
        "Need-Triage": "Need-Triage",
        "RF": "RF",
        "Sensing": "Sensing",
    }.get(domain)


def _case_reader_model_name() -> str:
    return "microsoft-decision-1.1"


def _case_reader_systemone_questions() -> dict[str, dict]:
    checklist_path = ROOT / "handsfree_case_reader_handoff" / "debug_checklist.json"
    domains = json.loads(checklist_path.read_text(encoding="utf-8"))["domains"]
    return {
        "issue_domain": {
            "type": "choice",
            "instructions": (
                "Choose exactly one debugging domain for the current issue. Prefer the latest comments. "
                "A missing function in WRT/WCPE or another OEM debug tool is OEM Tools, not BIOS."
            ),
            "criteria": {
                name: str(definition.get("description") or f"The {name} debugging domain.")[:500]
                for name, definition in domains.items()
            },
        },
        "action_owner": {
            "type": "choice",
            "instructions": (
                "Decide who acts next from the latest state of the thread. Customer applies only after Intel "
                "actually asked for information, logs, reproduction, or a test and no later customer reply answered it."
            ),
            "criteria": {
                "intel": "Intel must analyze supplied material, answer a question, or make the next request.",
                "customer": "Intel already asked the customer and is waiting for a response.",
                "unknown": "The thread does not establish who acts next.",
            },
        },
    }


def _case_reader_systemone_url() -> str:
    configured = os.environ.get("CASE_READER_SYSTEMONE_URL", "").strip()
    if configured:
        return configured
    api_root = category_model._DEFAULT_BASE_URL.split("/providers/", 1)[0]
    return api_root.rstrip("/") + "/providers/typesafe/v1/systemone"


def _case_reader_systemone_request(state: dict) -> dict:
    payload = {
        "model": _case_reader_model_name(),
        "state": state,
        "questions": _case_reader_systemone_questions(),
    }
    request = urllib.request.Request(
        _case_reader_systemone_url(),
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {category_model._DEFAULT_API_KEY}",
        },
        method="POST",
    )
    try:
        with category_model._HTTP_OPENER.open(request, timeout=CASE_READER_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Case reader SystemOne request failed (HTTP {exc.code}): {body[:200]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Case reader SystemOne request failed ({type(exc).__name__}).") from exc


def _case_reader_extraction_model_name() -> str:
    return ""


def _case_reader_extraction_enabled() -> bool:
    return os.environ.get("CASE_READER_EXTRACT_ENABLED", "1").strip().lower() in {"1", "true", "yes"} and bool(
        _case_reader_extraction_model_name()
    )


def _case_reader_refinement_threshold() -> float:
    try:
        return max(0.0, min(1.0, float(os.environ.get("CASE_READER_REFINE_BELOW", "0.80"))))
    except ValueError:
        return 0.80


def _case_reader_openai_llm(prompt: str, system: str, model: str) -> str:
    api_key = category_model._DEFAULT_API_KEY
    base_url = category_model._DEFAULT_BASE_URL.rstrip("/")
    if not model or not api_key:
        raise RuntimeError("Case reader extraction LLM is not configured.")
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
    }
    for attempt in range(2):
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        try:
            with category_model._HTTP_OPENER.open(request, timeout=CASE_READER_TIMEOUT_SECONDS) as response:
                result = json.loads(response.read().decode("utf-8", errors="replace"))
            choices = result.get("choices") or []
            if not choices:
                raise RuntimeError("Case reader extraction LLM returned no choices.")
            return str((choices[0].get("message") or {}).get("content") or "")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if attempt == 0 and exc.code == 400 and "temperature" in body.casefold():
                payload.pop("temperature", None)
                continue
            raise RuntimeError(f"Case reader extraction LLM request failed (HTTP {exc.code}).") from exc
    raise RuntimeError("Case reader extraction LLM request failed.")


def _case_reader_extract_evidence(prompt: str, system: str) -> dict:
    extraction_prompt = (
        "Read the IPS case below and normalize the latest evidence for a constrained category decision. "
        "Later comments supersede earlier statements. Return strict JSON only with these keys: "
        'clean_description, evidence (array), issue_subcategory, reasoning, next_action, '
        'action_owner_evidence, uncertain. '
        "The reasoning must quote or closely paraphrase the decisive wording. Do not choose the category.\n\n"
        f"{prompt}"
    )
    extraction_system = (
        system
        + " Extract case evidence only. Do not classify the issue or output a category. "
        "Keep evidence concise and preserve decisive comments."
    )
    raw = _case_reader_openai_llm(
        extraction_prompt,
        extraction_system,
        _case_reader_extraction_model_name(),
    )
    parsed = category_model._safe_parse_json(raw)
    if not parsed:
        raise RuntimeError("Case reader extraction returned invalid JSON.")
    evidence = parsed.get("evidence") or []
    if isinstance(evidence, str):
        evidence = [evidence]
    reasoning = str(parsed.get("reasoning") or "").strip()
    normalized_evidence = [str(item).strip() for item in evidence if str(item).strip()][:8]
    if not normalized_evidence and reasoning:
        normalized_evidence = [reasoning]
    return {
        "clean_description": str(parsed.get("clean_description") or "").strip(),
        "evidence": normalized_evidence,
        "issue_subcategory": str(parsed.get("issue_subcategory") or "").strip(),
        "reasoning": reasoning,
        "next_action": str(parsed.get("next_action") or "").strip(),
        "action_owner_evidence": str(parsed.get("action_owner_evidence") or "").strip(),
        "uncertain": bool(parsed.get("uncertain")),
    }


def _case_reader_systemone_llm(prompt: str, system: str) -> str:
    initial_state = {"system": system, "case": prompt}
    result = _case_reader_systemone_request(initial_state)
    answers = result.get("answers") or {}
    issue_answer = answers.get("issue_domain") or {}
    category = str(issue_answer.get("choice") or "Others").strip()
    confidence = float(issue_answer.get("confidence") or 0.0)
    extracted: dict = {}
    if _case_reader_extraction_enabled() and (
        category == "Others" or confidence < _case_reader_refinement_threshold()
    ):
        try:
            extracted = _case_reader_extract_evidence(prompt, system)
            refined_state = {"system": system, **extracted}
            result = _case_reader_systemone_request(refined_state)
            answers = result.get("answers") or {}
            issue_answer = answers.get("issue_domain") or {}
            category = str(issue_answer.get("choice") or category or "Others").strip()
            confidence = float(issue_answer.get("confidence") or 0.0)
        except Exception as exc:
            _LOG.warning("Case reader evidence refinement failed; using fast decision: %s", exc)

    owner_answer = answers.get("action_owner") or {}
    owner = str(owner_answer.get("choice") or "unknown").strip()
    fallback_next_action = {
        "intel": "Intel to review the latest case material and take the next support action.",
        "customer": "Customer to provide the information or material Intel requested.",
        "unknown": "Review the latest thread state to establish the next action owner.",
    }.get(owner, "Review the latest thread state to establish the next action owner.")
    return json.dumps({
        "clean_description": extracted.get("clean_description", ""),
        "reasoning": extracted.get("reasoning")
        or f"SystemOne selected {category} with confidence {confidence:.3f} from the latest case state.",
        "evidence": extracted.get("evidence") or [],
        "confidence": round(confidence, 4),
        "issue_domain": category,
        "issue_subcategory": extracted.get("issue_subcategory", ""),
        "action_owner": owner,
        "next_action": extracted.get("next_action") or fallback_next_action,
        "refined": bool(extracted),
    })


def _case_reader_enabled() -> bool:
    return os.environ.get("CASE_READER_ENABLED", "0").strip().lower() in {"1", "true", "yes"}


def _case_reader_llm(prompt: str, system: str) -> str:
    model = _case_reader_model_name()
    if model.casefold().startswith("microsoft-decision"):
        return _case_reader_systemone_llm(prompt, system)
    return _case_reader_openai_llm(prompt, system, model)


def _get_case_reader() -> CaseDomainReader:
    global _CASE_READER
    if _CASE_READER is None:
        with _CASE_READER_INSTANCE_LOCK:
            if _CASE_READER is None:
                _CASE_READER = CaseDomainReader(
                    ROOT / "handsfree_case_reader_handoff" / "debug_checklist.json",
                    _case_reader_llm,
                )
    return _CASE_READER


def _save_case_reader_cache(cache: dict[str, dict]) -> None:
    CASE_READER_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = CASE_READER_CACHE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    os.replace(temp_path, CASE_READER_CACHE_PATH)


def _save_case_reader_run_state() -> None:
    payload = {
        "queue_signature": CASE_READER_STATE["queue_signature"],
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }
    temp_path = CASE_READER_RUN_STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temp_path, CASE_READER_RUN_STATE_PATH)


def _hydrate_case_reader_cache(queue: dict[str, dict], queue_signature: str) -> bool:
    run_state = _read_json(CASE_READER_RUN_STATE_PATH)
    if run_state.get("queue_signature") != queue_signature:
        return False
    cache = _read_json(CASE_READER_CACHE_PATH)
    model = _case_reader_model_name()
    extraction_model = _case_reader_extraction_model_name()
    predictions: dict[str, dict] = {}
    for case_number in queue:
        cached = cache.get(case_number) or {}
        if (
            cached.get("model") != model
            or (cached.get("extraction_model") != extraction_model
                and not (extraction_model == "" and cached.get("refined") is False))
            or cached.get("prompt_version") != CASE_READER_PROMPT_VERSION
        ):
            return False
        predictions[case_number] = {
            "category": cached.get("category"),
            "domain": cached.get("domain", ""),
            "subcategory": cached.get("subcategory", ""),
            "action_owner": cached.get("action_owner", "unknown"),
            "next_action": cached.get("next_action", ""),
            "confidence": cached.get("confidence", 0.0),
            "reasoning": cached.get("reasoning", ""),
            "evidence": cached.get("evidence") or [],
            "refined": bool(cached.get("refined")),
        }
    with CASE_READER_LOCK:
        if CASE_READER_STATE["running"]:
            return False
        CASE_READER_STATE.update(
            running=False,
            done=len(queue),
            total=len(queue),
            failed=0,
            error="",
            predictions=predictions,
            queue_signature=queue_signature,
        )
    return True


def _case_reader_payload() -> dict:
    with CASE_READER_LOCK:
        return {
            "status": {
                "model": _case_reader_model_name(),
                "extraction_model": _case_reader_extraction_model_name(),
                "enabled": _case_reader_enabled(),
                "running": CASE_READER_STATE["running"],
                "done": CASE_READER_STATE["done"],
                "total": CASE_READER_STATE["total"],
                "failed": CASE_READER_STATE["failed"],
                "error": CASE_READER_STATE["error"],
            },
            "predictions": dict(CASE_READER_STATE["predictions"]),
        }


def _run_case_reader_backfill(queue: dict[str, dict]) -> None:
    model = _case_reader_model_name()
    extraction_model = _case_reader_extraction_model_name()
    cache = _read_json(CASE_READER_CACHE_PATH)
    comment_errors = []
    missing_details = [key for key in queue if key.isdigit() and key not in CATEGORY_CACHE["details"]]
    for offset in range(0, len(missing_details), 100):
        CATEGORY_CACHE["details"].update(_fetch_ips_details(missing_details[offset:offset + 100]))
    try:
        ips_case_numbers = [key for key in queue if key.isdigit()]
        comments_by_case = _fetch_case_reader_comments(ips_case_numbers)
    except Exception as exc:
        comments_by_case = {}
        comment_errors.append(f"IPS comments unavailable ({type(exc).__name__})")
    try:
        jira_by_case = {
            case_number: str(issue.get("jira_id") or "").strip()
            for case_number, issue in queue.items()
            if str(issue.get("jira_id") or "").strip()
        }
        jira_comments_by_case = _fetch_case_reader_jira_comments(jira_by_case)
    except Exception as exc:
        jira_comments_by_case = {}
        comment_errors.append(f"Jira comments unavailable ({type(exc).__name__})")
    comment_error = "; ".join(comment_errors)
    if comment_error:
        comment_error = f"{comment_error}; classifying with the available comments."

    active: dict[str, dict] = {}
    pending: list[tuple[str, dict, dict, list, str]] = []
    details_by_case = CATEGORY_CACHE["details"]
    for case_number, issue in queue.items():
        details = details_by_case.get(case_number, {})
        comments = [
            *comments_by_case.get(case_number, []),
            *jira_comments_by_case.get(case_number, []),
        ]
        inputs = {
            "subject": details.get("reader_subject") or issue["ips_title"],
            "description": details.get("reader_description", ""),
            "env_detail": details.get("reader_env_detail", {}),
            "comments": comments,
            "attachments": [],
        }
        input_hash = _detail_hash(inputs)
        cached = cache.get(case_number) or {}
        if (
            cached.get("input_hash") == input_hash
            and cached.get("model") == model
            and (cached.get("extraction_model") == extraction_model
                 or (extraction_model == "" and cached.get("refined") is False))
            and cached.get("prompt_version") == CASE_READER_PROMPT_VERSION
        ):
            active[case_number] = {
                "category": cached.get("category"),
                "domain": cached.get("domain", ""),
                "subcategory": cached.get("subcategory", ""),
                "action_owner": cached.get("action_owner", "unknown"),
                "next_action": cached.get("next_action", ""),
                "confidence": cached.get("confidence", 0.0),
                "reasoning": cached.get("reasoning", ""),
                "evidence": cached.get("evidence") or [],
                "refined": bool(cached.get("refined")),
            }
        else:
            pending.append((case_number, issue, inputs, comments, input_hash))

    reviewed_case_numbers = set(_read_category_reviews())
    pending.sort(key=lambda item: item[0] not in reviewed_case_numbers)

    with CASE_READER_LOCK:
        CASE_READER_STATE.update(
            predictions=active,
            done=len(active),
            total=len(queue),
            failed=0,
            error=comment_error,
        )

    def classify(item: tuple[str, dict, dict, list, str]) -> tuple[str, dict | None, str, str]:
        case_number, _issue, inputs, _comments, input_hash = item
        result = None
        for attempt in range(2):
            try:
                result = _get_case_reader().classify(
                    subject=inputs["subject"],
                    description=inputs["description"],
                    env_detail=inputs["env_detail"],
                    comments=inputs["comments"],
                    attachments=inputs["attachments"],
                )
                break
            except (TimeoutError, urllib.error.URLError) as exc:
                if attempt:
                    return case_number, None, input_hash, type(exc).__name__
            except Exception as exc:
                return case_number, None, input_hash, type(exc).__name__
        if result is None or "error" in result:
            return case_number, None, input_hash, "Invalid LLM response"
        domain = str(result.get("issue_domain") or "Others")
        subcategory = str(result.get("issue_subcategory") or "")
        prediction = {
            "category": _case_reader_category(domain, subcategory),
            "domain": domain,
            "subcategory": subcategory,
            "action_owner": str(result.get("action_owner") or "unknown"),
            "next_action": str(result.get("next_action") or "").strip()[:300],
            "confidence": float(result.get("confidence") or 0.0),
            "reasoning": str(result.get("reasoning") or "").strip()[:500],
            "evidence": result.get("evidence") or [],
            "refined": bool(result.get("refined")),
        }
        cache[case_number] = {
            **prediction,
            "input_hash": input_hash,
            "model": model,
            "extraction_model": extraction_model,
            "prompt_version": CASE_READER_PROMPT_VERSION,
            "predicted_at": datetime.now().isoformat(timespec="seconds"),
        }
        return case_number, prediction, input_hash, ""

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            for case_number, prediction, input_hash, error in pool.map(classify, pending):
                with CASE_READER_LOCK:
                    CASE_READER_STATE["done"] += 1
                    if error:
                        CASE_READER_STATE["failed"] += 1
                        CASE_READER_STATE["error"] = f"{CASE_READER_STATE['failed']} case-reader requests failed; retry the backfill to resume those cases."
                if prediction is not None:
                    with CASE_READER_LOCK:
                        CASE_READER_STATE["predictions"][case_number] = prediction
                    _save_case_reader_cache(cache)
    except Exception as exc:
        with CASE_READER_LOCK:
            CASE_READER_STATE["error"] = f"Case reader prediction failed ({type(exc).__name__})."
            CASE_READER_STATE["failed"] += 1
            CASE_READER_STATE["failed_at"] = datetime.now()
    finally:
        with CASE_READER_LOCK:
            CASE_READER_STATE["running"] = False
            completed_cleanly = CASE_READER_STATE["failed"] == 0
            CASE_READER_STATE["failed_at"] = None if completed_cleanly else datetime.now()
            if not completed_cleanly:
                CASE_READER_STATE["queue_signature"] = ""
            pending_queue = CASE_READER_STATE.pop("pending_queue", {})
        _save_case_reader_cache(cache)
        if completed_cleanly:
            _save_case_reader_run_state()
        else:
            CASE_READER_RUN_STATE_PATH.unlink(missing_ok=True)
        if pending_queue:
            _start_case_reader_backfill(pending_queue)


def _case_reader_queue_signature(queue: dict[str, dict]) -> str:
    source = {
        "cases": {
            case_number: {
                "title": issue.get("ips_title", ""),
                "technology": issue.get("technology", ""),
                "status": issue.get("ips_status", ""),
                "engineer": issue.get("engineer", ""),
                "details_hash": _detail_hash(CATEGORY_CACHE["details"].get(case_number, "")),
            }
            for case_number, issue in sorted(queue.items())
        },
        "model": _case_reader_model_name(),
        "extraction_model": _case_reader_extraction_model_name(),
        "prompt_version": CASE_READER_PROMPT_VERSION,
        "refine_below": _case_reader_refinement_threshold(),
    }
    return hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _start_case_reader_backfill(queue: dict[str, dict], *, force: bool = False) -> None:
    if not _case_reader_enabled() or not queue or not _case_reader_model_name():
        return
    queue_signature = _case_reader_queue_signature(queue)
    if not force and _hydrate_case_reader_cache(queue, queue_signature):
        return
    with CASE_READER_LOCK:
        failed_at = CASE_READER_STATE["failed_at"]
        if CASE_READER_STATE["running"]:
            if CASE_READER_STATE["queue_signature"] != queue_signature:
                CASE_READER_STATE.setdefault("pending_queue", {}).update(queue)
            return
        if not force and CASE_READER_STATE["queue_signature"] == queue_signature:
            return
        if failed_at and datetime.now() - failed_at < CASE_READER_RETRY_AFTER:
            return
        CASE_READER_STATE.update(
            running=True,
            done=0,
            total=len(queue),
            failed=0,
            error="",
            queue_signature=queue_signature,
        )
    threading.Thread(target=_run_case_reader_backfill, args=(dict(queue),), daemon=True).start()


def _fetch_category_issue_rows() -> tuple[list[tuple], set[str]]:
    """Current-year review rows, including their linked Jira key, plus reviewer names."""
    db = Sherlock.PostgresCustomerEngineeringDb
    connection = psycopg2.connect(
        dbname=db.database, user=db.user, password=db.password, host=db.host, port=db.port, connect_timeout=10
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = %s AND table_schema = ANY(current_schemas(false))",
                (FIELD_ISSUE_TABLE,),
            )
            available = {row[0] for row in cursor.fetchall()}
            jira_link_parts = []
            if "jira_id" in available:
                jira_link_parts.append("NULLIF(NULLIF(TRIM(jira_id::text), ''), 'NA')")
            if "ips_jira_id" in available:
                jira_link_parts.append("NULLIF(NULLIF(TRIM(ips_jira_id::text), ''), 'NA')")
            jira_link = f"COALESCE({', '.join(jira_link_parts)})" if jira_link_parts else "NULL::text"
            cursor.execute(
                sql.SQL(
                    "SELECT DISTINCT ON (ips_case_number::text) ips_case_number::text, ips_title, ips_url, ips_status, "
                    "engineer, ips_created_date, {technology}, {jira_link} FROM {table} "
                    "WHERE ips_created_date >= make_date(%s, 1, 1) AND ips_created_date < make_date(%s, 1, 1) "
                    "AND ips_case_number::text ~ '^[0-9]+$' "
                    "AND NULLIF(NULLIF(TRIM(ips_title::text), ''), 'NA') IS NOT NULL "
                    "ORDER BY ips_case_number::text, ips_created_date DESC"
                ).format(
                    technology=sql.SQL(_category_technology_expr(available)),
                    jira_link=sql.SQL(jira_link),
                    table=sql.Identifier(FIELD_ISSUE_TABLE),
                ),
                (CURRENT_YEAR, CURRENT_YEAR + 1),
            )
            rows = cursor.fetchall()
            cursor.execute(
                sql.SQL(
                    "SELECT DISTINCT TRIM(engineer::text) FROM {table} "
                    "WHERE NULLIF(NULLIF(TRIM(engineer::text), ''), 'NA') IS NOT NULL"
                ).format(table=sql.Identifier(FIELD_ISSUE_TABLE))
            )
            reviewers = {row[0] for row in cursor.fetchall()}
    finally:
        connection.close()
    return rows, reviewers


def _load_category_queue() -> dict[str, dict]:
    model_mtime = CATEGORY_MODEL_PATH.stat().st_mtime
    if CATEGORY_CACHE["model_mtime"] != model_mtime:
        CATEGORY_CACHE.update(
            model_mtime=model_mtime,
            bundle=category_model.load_category_model(str(CATEGORY_MODEL_PATH)),
            predictions={},
        )

    rows, reviewers = _fetch_category_issue_rows()
    details = CATEGORY_CACHE["details"]
    missing = [case_number for case_number, *_ in rows if case_number not in details]
    details.update(_fetch_ips_details(missing))

    queue: dict[str, dict] = {}
    for row in rows:
        case_number, title, url, status, engineer, created, technology = row[:7]
        jira_id = _field_issue_text(row[7]) if len(row) > 7 else ""
        technology = _field_issue_text(technology)
        title = _field_issue_text(title)
        description = details.get(case_number, {}) if CATEGORY_ML_USE_DETAILS else ""
        key = (case_number, title, technology, _detail_hash(description))
        if technology.lower() == "software":
            predicted, confidence, secondary = "ICPS/Killer", 1.0, None
        elif key not in CATEGORY_CACHE["predictions"]:
            bundle = CATEGORY_CACHE["bundle"]
            if bundle.get("feature_mode") == "dual_structured_v2":
                context = description if isinstance(description, dict) else category_model.extract_structured_ips_context(title, "", "")
                predicted, confidence, secondary = category_model._predict_dual_feature_model(
                    bundle, title, technology, context,
                )
                CATEGORY_CACHE["predictions"][key] = (predicted, confidence, secondary)
            else:
                predicted, confidence = category_model.classify_issue_title(
                    bundle, title, technology=technology, description=description, use_llm=False
                )
                CATEGORY_CACHE["predictions"][key] = (predicted, confidence, None)
        else:
            predicted, confidence, secondary = CATEGORY_CACHE["predictions"][key]
        queue[case_number] = {
            "ips_case_number": case_number,
            "ips_title": title,
            "ips_url": _field_issue_text(url),
            "ips_status": _field_issue_text(status),
            "jira_id": jira_id,
            "engineer": _field_issue_text(engineer) or "Unassigned",
            "created": created.date().isoformat() if created else "",
            "technology": technology,
            "predicted_category": predicted,
            "confidence": round(float(confidence), 4),
            "ml_secondary_category": secondary,
        }
    CATEGORY_CACHE["queue"] = queue
    CATEGORY_CACHE["reviewers"] = reviewers
    CATEGORY_QUEUE_STATE["loaded_at"] = datetime.now().timestamp()
    return queue


def _refresh_category_queue() -> None:
    try:
        queue = _load_category_queue()
        _start_case_reader_backfill(queue, force=True)
    except Exception as exc:
        print(f"[dashboard] Category queue refresh failed ({type(exc).__name__}); keeping previous data.")
    finally:
        CATEGORY_QUEUE_STATE["refreshing"] = False


def _cached_category_queue() -> dict[str, dict]:
    if not CATEGORY_QUEUE_STATE["loaded_at"]:
        return _load_category_queue()
    if datetime.now().timestamp() - CATEGORY_QUEUE_STATE["loaded_at"] > CATEGORY_QUEUE_MAX_AGE:
        with CATEGORY_QUEUE_LOCK:
            if not CATEGORY_QUEUE_STATE["refreshing"]:
                CATEGORY_QUEUE_STATE["refreshing"] = True
                threading.Thread(target=_refresh_category_queue, daemon=True).start()
    return CATEGORY_CACHE["queue"]


def _slot_model(slot: str) -> str:
    primary = category_model.llm_model_name()
    if slot == "llm":
        return primary
    return LLM_COMPARE_MODEL if primary and LLM_COMPARE_MODEL != primary else ""


def _llm_predictions(slot: str) -> dict[str, dict]:
    state = LLM_SLOTS[slot]
    with LLM_LOCK:
        if state["predictions"] is None:
            state["predictions"] = _read_json(state["cache_path"])
        return state["predictions"]


def _save_llm_predictions(slot: str) -> None:
    state = LLM_SLOTS[slot]
    with LLM_LOCK:
        snapshot = json.dumps(state["predictions"] or {}, ensure_ascii=False)
    cache_path = state["cache_path"]
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = cache_path.with_suffix(".tmp")
    temp_path.write_text(snapshot, encoding="utf-8")
    os.replace(temp_path, cache_path)


def _llm_prediction_for(issue: dict, slot: str = "llm") -> dict | None:
    cached = _llm_predictions(slot).get(issue["ips_case_number"])
    # A title, details, model, or prompt-version change invalidates the cached answer.
    if not cached or cached.get("title") != issue["ips_title"] or cached.get("technology") != issue["technology"]:
        return None
    if cached.get("prompt_version") != category_model.PROMPT_VERSION:
        return None
    if cached.get("details_hash", "") != _detail_hash(CATEGORY_CACHE["details"].get(issue["ips_case_number"], "")):
        return None
    return cached if cached.get("llm_model") == _slot_model(slot) else None


def _run_llm_backfill(slot: str, missing: list[dict], llm_model: str) -> None:
    bundle = CATEGORY_CACHE["bundle"]
    state = LLM_SLOTS[slot]

    def predict(issue: dict) -> tuple[dict, dict | None]:
        description = CATEGORY_CACHE["details"].get(issue["ips_case_number"], "")
        return issue, category_model.classify_issue_title_llm_record(
            bundle, issue["ips_title"], technology=issue["technology"], description=description, model=llm_model
        )

    def record(issue: dict, result: dict | None) -> None:
        with LLM_LOCK:
            state["done"] += 1
            if result is None:
                state["failed"] += 1
                return
            state["predictions"][issue["ips_case_number"]] = {
                "title": issue["ips_title"],
                "technology": issue["technology"],
                "details_hash": _detail_hash(CATEGORY_CACHE["details"].get(issue["ips_case_number"], "")),
                "category": result["primary_category"],
                "secondary_category": result.get("secondary_category"),
                "confidence": round(float(result["confidence"]), 4),
                "evidence_quote": result.get("evidence_quote", ""),
                "reasoning": result.get("reasoning", ""),
                "llm_model": llm_model,
                "prompt_version": category_model.PROMPT_VERSION,
                "predicted_at": datetime.now().isoformat(timespec="seconds"),
            }

    error = ""
    try:
        consecutive_failures = 0
        batch_size = 4
        with ThreadPoolExecutor(max_workers=batch_size) as pool:
            for start in range(0, len(missing), batch_size):
                for issue, result in pool.map(predict, missing[start : start + batch_size]):
                    record(issue, result)
                    consecutive_failures = consecutive_failures + 1 if result is None else 0
                if consecutive_failures >= LLM_MAX_CONSECUTIVE_FAILURES:
                    error = "LLM requests keep failing (for example HTTP 401/403). Check that GNAI_TOKEN in .env is valid and not expired, then restart the server."
                    break
                # Persist every batch so a crash or restart never re-spends tokens on finished issues.
                _save_llm_predictions(slot)
    finally:
        _save_llm_predictions(slot)
        with LLM_LOCK:
            state.update(running=False, error=error, failed_at=datetime.now() if error else None)


def _start_llm_backfill(queue: dict[str, dict]) -> None:
    for slot, state in LLM_SLOTS.items():
        llm_model = _slot_model(slot)
        if not llm_model:
            continue
        missing = [issue for issue in queue.values() if _llm_prediction_for(issue, slot) is None]
        with LLM_LOCK:
            if state["running"] or not missing:
                continue
            if state["failed_at"] and datetime.now() - state["failed_at"] < LLM_RETRY_AFTER:
                continue
            state.update(running=True, done=0, total=len(missing), failed=0, error="")
        threading.Thread(target=_run_llm_backfill, args=(slot, missing, llm_model), daemon=True).start()


def _llm_status(slot: str = "llm") -> dict:
    state = LLM_SLOTS[slot]
    with LLM_LOCK:
        return {
            "model": _slot_model(slot),
            "running": state["running"],
            "done": state["done"],
            "total": state["total"],
            "failed": state["failed"],
            "error": state["error"],
        }


def _llm_payload() -> dict:
    payload: dict = {}
    hybrid_predictions = {}
    for slot in LLM_SLOTS:
        predictions = {}
        for case_number, issue in CATEGORY_CACHE["queue"].items():
            cached = _llm_prediction_for(issue, slot)
            if cached:
                predictions[case_number] = {
                    "category": cached["category"],
                    "secondary_category": cached.get("secondary_category"),
                    "confidence": cached["confidence"],
                }
        payload[slot] = {"status": _llm_status(slot), "predictions": predictions}
    case_reader_predictions = _case_reader_payload()["predictions"]
    for case_number, issue in CATEGORY_CACHE["queue"].items():
        cached1 = _llm_prediction_for(issue, "llm")
        cached2 = _llm_prediction_for(issue, "llm2")
        case_reader = case_reader_predictions.get(case_number) or {}
        hybrid_predictions[case_number] = category_model.predict_issue_category_hybrid(
            {
                "ips_case_number": case_number,
                "ips_title": issue["ips_title"],
                "technology": issue["technology"],
                "ml_pred": issue["predicted_category"],
                "ml_confidence": issue["confidence"],
                "ml_secondary_category": issue.get("ml_secondary_category"),
                "llm1": cached1,
                "llm2": cached2,
                "case_reader_category": case_reader.get("category"),
            },
            model_bundle=CATEGORY_CACHE["bundle"],
        )
    payload["hybrid"] = {"predictions": hybrid_predictions}
    payload["case_reader"] = _case_reader_payload()
    return payload


def _load_category_prediction() -> dict:
    queue = _cached_category_queue()
    _start_llm_backfill(queue)
    _start_case_reader_backfill(queue)
    reviews = _read_category_reviews()
    case_reader_predictions = _case_reader_payload()["predictions"]
    issues = []
    for case_number, issue in queue.items():
        review = reviews.get(case_number)
        row = {**issue, "review": {key: review.get(key, "") for key in REVIEW_SUMMARY_KEYS} if review else None}
        llm_records = {}
        for slot in LLM_SLOTS:
            llm = _llm_prediction_for(issue, slot)
            row[f"{slot}_category"] = llm["category"] if llm else None
            row[f"{slot}_confidence"] = llm["confidence"] if llm else None
            row[f"{slot}_secondary_category"] = llm.get("secondary_category") if llm else None
            llm_records["llm1" if slot == "llm" else "llm2"] = llm
        case_reader = case_reader_predictions.get(case_number) or {}
        route = category_model.predict_issue_category_hybrid(
            {
                "ips_case_number": case_number,
                "ips_title": issue["ips_title"],
                "technology": issue["technology"],
                "ml_pred": issue["predicted_category"],
                "ml_confidence": issue["confidence"],
                "ml_secondary_category": issue.get("ml_secondary_category"),
                "case_reader_category": case_reader.get("category"),
                **llm_records,
            },
            model_bundle=CATEGORY_CACHE["bundle"],
        )
        row.update({
            "hybrid_category": route["primary_category"],
            "provisional_category": route["provisional_category"],
            "routing_tier": route["routing_tier"],
            "secondary_category": route["secondary_category"],
            "needs_human_review": route["needs_human_review"],
        })
        row["case_reader_category"] = case_reader.get("category")
        row["case_reader_domain"] = case_reader.get("domain", "")
        row["case_reader_subcategory"] = case_reader.get("subcategory", "")
        row["case_reader_action_owner"] = case_reader.get("action_owner", "unknown")
        row["case_reader_next_action"] = case_reader.get("next_action", "")
        row["case_reader_confidence"] = case_reader.get("confidence", 0.0)
        row["case_reader_reasoning"] = case_reader.get("reasoning", "")
        row["case_reader_evidence"] = case_reader.get("evidence") or []
        row["case_reader_refined"] = bool(case_reader.get("refined"))
        issues.append(row)
    return {
        "year": CURRENT_YEAR,
        "loaded_at": datetime.now().isoformat(timespec="seconds"),
        "model": _category_model_status(),
        **{slot: _llm_status(slot) for slot in LLM_SLOTS},
        "case_reader": _case_reader_payload()["status"],
        "categories": _category_labels(),
        "reviewers": sorted(CATEGORY_CACHE["reviewers"], key=str.casefold),
        "review_file": CATEGORY_REVIEW_PATH.name,
        "issues": issues,
    }


def _category_review_loading_impact(
    issue: dict, previous_category: str, human_category: str,
    *, previous_valid: bool = True, current_valid: bool = True,
) -> dict:
    model_bundle = CATEGORY_CACHE["bundle"] or category_model.load_category_model(str(CATEGORY_MODEL_PATH))
    category_weights, technology_weights, default_weight = category_model.load_weight_map(str(WEIGHT_MAP_PATH))
    row = {
        "ips_case_number": issue.get("ips_case_number", ""),
        "jira_id": issue.get("jira_id", ""),
        "hsd_id": issue.get("hsd_id", ""),
        "title": issue["ips_title"],
        "technology": issue["technology"],
        "is_field_issue": "field issue" in issue["ips_title"].casefold(),
    }
    previous_override = (
        str(previous_category or "").strip()
        if previous_valid else category_model.NON_WIRELESS_OVERRIDE
    )
    current_override = (
        str(human_category or "").strip()
        if current_valid else category_model.NON_WIRELESS_OVERRIDE
    )
    issue_key = category_model.category_override_key(row)
    previous = category_model.classify_and_weight_rows(
        [row], model_bundle=model_bundle, category_weights=category_weights,
        category_technology_weights=technology_weights, default_weight=default_weight,
        category_overrides={issue_key: previous_override} if previous_override else {},
    )[0]
    current = category_model.classify_and_weight_rows(
        [row], model_bundle=model_bundle, category_weights=category_weights,
        category_technology_weights=technology_weights, default_weight=default_weight,
        category_overrides={issue_key: current_override} if current_override else {},
    )[0]
    previous_weight = float(previous.get("issue_weight") or 0.0)
    current_weight = float(current.get("issue_weight") or 0.0)
    active_loading = _load_test_team_loading()
    engineer_key = issue["engineer"].casefold()
    engineer_row = next(
        (item for item in active_loading.get("rows") or [] if str(item.get("name") or "").casefold() == engineer_key),
        None,
    )
    engineer_total = float((engineer_row or {}).get("weighted_loading_value") or 0.0)
    team_total = sum(float(item.get("weighted_loading_value") or 0.0) for item in active_loading.get("rows") or [])
    weight_delta = round(current_weight - previous_weight, 4)
    return {
        "previous_category": str(previous.get("predicted_human_category") or ""),
        "category": str(current.get("predicted_human_category") or ""),
        "previous_issue_weight": round(previous_weight, 4),
        "issue_weight": round(current_weight, 4),
        "issue_weight_delta": weight_delta,
        "engineer": issue["engineer"],
        "engineer_weighted_loading": round(engineer_total, 2),
        "overall_weighted_loading": round(team_total, 2),
    }


def _save_category_review(payload: dict) -> dict:
    case_number = str(payload.get("ips_case_number") or "").strip()
    jira_id = str(payload.get("jira_id") or "").strip().upper()
    hsd_id = str(payload.get("hsd_id") or "").strip()
    human_category = str(payload.get("human_category") or "").strip()
    valid_raw = payload.get("is_valid_wireless_issue", True)
    is_valid_wireless_issue = str(valid_raw).strip().lower() not in {"0", "false", "no"}
    reviewer = str(payload.get("reviewer") or "").strip()
    if case_number and case_number not in CATEGORY_CACHE["queue"]:
        _load_category_queue()
    issue = CATEGORY_CACHE["queue"].get(case_number) if case_number else None
    if issue is None and (jira_id or hsd_id):
        active_loading = _load_test_team_loading()
        for engineer_row in active_loading.get("rows") or []:
            if jira_id:
                detail = next(
                    (
                        item for item in (engineer_row.get("issue_details") or [])
                        if str(item.get("source_type") or "").strip().lower() == "jira"
                        and str(item.get("jira_id") or "").strip().upper() == jira_id
                    ),
                    None,
                )
            else:
                detail = next(
                    (
                        item for item in (engineer_row.get("issue_details") or [])
                        if str(item.get("source_type") or "").strip().lower() == "hsd"
                        and str(item.get("hsd_id") or "").strip() == hsd_id
                    ),
                    None,
                )
            if detail:
                technology = str(detail.get("technology") or "").strip()
                if not technology and jira_id:
                    technology = {
                        "WIFI": "WiFi",
                        "BT": "BT",
                        "CIE": "Software",
                        "WOT": "Tools",
                    }.get(jira_id.partition("-")[0], "")
                issue = {
                    "ips_case_number": "",
                    "jira_id": jira_id,
                    "hsd_id": "" if jira_id else hsd_id,
                    "ips_title": str(detail.get("ips_title") or "").strip(),
                    "technology": technology,
                    "predicted_category": str(detail.get("category") or "").strip(),
                    "engineer": str(engineer_row.get("name") or "").strip(),
                }
                break
    if issue is None:
        raise ValueError("This issue is not in the current loading list. Reload the page.")
    if reviewer not in CATEGORY_CACHE["reviewers"]:
        raise ValueError("Choose your name under 'Reviewing as' before saving.")
    if human_category and human_category not in _category_labels():
        raise ValueError("Pick a category from the list.")

    issue_key = category_model.category_override_key(issue)
    with CATEGORY_LOCK:
        reviews = _read_category_reviews()
        previous_review = reviews.get(issue_key) or {}
        previous_category = str(previous_review.get("human_category") or "").strip()
        previous_valid = str(previous_review.get("is_valid_wireless_issue", "1")).strip().lower() not in {
            "0", "false", "no"
        }
        if not human_category and is_valid_wireless_issue:
            reviews.pop(issue_key, None)
            _write_category_reviews(reviews)
        else:
            llm = _llm_prediction_for(issue) if case_number else None
            llm2 = _llm_prediction_for(issue, "llm2") if case_number else None
            case_reader = _case_reader_payload()["predictions"].get(case_number) or {} if case_number else {}
            review = {
                "issue_key": issue_key,
                "jira_id": jira_id,
                "hsd_id": "" if (case_number or jira_id) else hsd_id,
                "ips_title": issue["ips_title"],
                # Saved so the weekly retrain learns from the same description/environment text the model predicts on.
                "ips_description": CATEGORY_CACHE["details"].get(case_number, {}).get("llm_context", ""),
                "predicted_category": issue["predicted_category"],
                "technology": issue["technology"],
                "human_category": human_category,
                "is_valid_wireless_issue": "1" if is_valid_wireless_issue else "0",
                "ips_case_number": case_number,
                "verdict": "excluded" if not is_valid_wireless_issue else (
                    "correct" if human_category == issue["predicted_category"] else "corrected"
                ),
                "llm_category": llm["category"] if llm else "",
                "llm2_category": llm2["category"] if llm2 else "",
                "case_reader_category": case_reader.get("category") or "",
                "reviewer": reviewer,
                "reviewed_at": datetime.now().isoformat(timespec="seconds"),
            }
            reviews[issue_key] = review
            _write_category_reviews(reviews)
    weighting = _category_review_loading_impact(
        issue,
        previous_category,
        human_category,
        previous_valid=previous_valid,
        current_valid=is_valid_wireless_issue,
    )
    has_review = bool(human_category) or not is_valid_wireless_issue
    return {
        "ips_case_number": case_number,
        "jira_id": jira_id,
        "issue_key": issue_key,
        "review": {key: review[key] for key in REVIEW_SUMMARY_KEYS} if has_review else None,
        "weighting": weighting,
    }


def _review_workspace() -> ReviewWorkspace:
    global REVIEW_WORKSPACE
    with REVIEW_INIT_LOCK:
        if REVIEW_WORKSPACE is None:
            REVIEW_WORKSPACE = ReviewWorkspace(REVIEW_DATA_PATH, _ensure_activity_workbook, ACTIVITY_WORKBOOK_PATH)
    return REVIEW_WORKSPACE


class LoadingDashboardHandler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/avatar-usage":
            self._send_avatar_usage()
            return
        if parsed.path == "/api/avatar-non-use-reason-submit":
            self._handle_avatar_non_use_reason_submit(from_post=False)
            return
        if parsed.path == "/api/avatar-result-feedback-submit":
            self._handle_avatar_result_feedback_submit(from_post=False)
            return
        requested_path = Path(self.translate_path(self.path)).resolve()
        if requested_path == REVIEW_DATA_PATH.resolve() or REVIEW_DATA_PATH.resolve() in requested_path.parents:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        # Never serve dotfiles such as .env (DB credentials) or .venv.
        is_offload_bucket = requested_path.parent == FIELD_OFFLOAD_BUCKET.parent.resolve() and requested_path.name.startswith(FIELD_OFFLOAD_BUCKET.name)
        if requested_path in BLOCKED_STATIC_PATHS or requested_path in {FIELD_OFFLOAD_HISTORY.resolve(), FIELD_OFFLOAD_HISTORY.with_suffix(".json.tmp").resolve()} or is_offload_bucket or any(
            part.startswith(".") for part in unquote(parsed.path).split("/")
        ):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if parsed.path == "/api/engineer-review":
            self._engineer_review_request()
            return
        if parsed.path == "/api/activity":
            self._send_activity(parse_qs(parsed.query).get("refresh", ["0"])[0] == "1")
            return
        if parsed.path == "/api/field-issues":
            self._send_field_issues()
            return
        if parsed.path == "/api/field-offload-history":
            try:
                self._send_json(_field_offload_history())
            except (OSError, ValueError, sqlite3.Error, psycopg2.Error) as exc:
                self._send_json({"message": f"Unable to load offload history ({type(exc).__name__})."}, HTTPStatus.BAD_GATEWAY)
            return
        if parsed.path == "/api/yearly-issues":
            query = parse_qs(parsed.query)
            self._send_yearly_issues(
                query.get("year", [None])[0],
                query.get("source", [FIELD_ISSUE_TABLE])[0],
                query.get("refresh", ["0"])[0] == "1",
            )
            return
        if parsed.path == "/api/loading-v2":
            self._send_test_team_loading(parse_qs(parsed.query).get("refresh", ["0"])[0] == "1")
            return
        if parsed.path == "/api/loading-feedback/summary":
            self._send_json(load_feedback_summary())
            return
        if parsed.path == "/api/category-prediction":
            self._send_category_prediction()
            return
        if parsed.path == "/api/category-llm":
            self._send_json(_llm_payload())
            return
        if parsed.path == "/api/prize-photos":
            voter_id = parse_qs(parsed.query).get("voter", [""])[0]
            self._send_json(_prize_photo_payload(voter_id))
            return
        if parsed.path == "/api/loading":
            self._send_snapshot(parse_qs(parsed.query).get("date", ["latest"])[0])
            return
        if parsed.path == "/api/dates":
            self._send_dates()
            return
        if parsed.path == "/api/weights":
            self._send_weights()
            return
        if parsed.path == "/api/batch":
            self._send_batch_status()
            return
        if parsed.path == "/api/category-golden":
            payload = _read_json(GOLDEN_BENCHMARK_PATH)
            if payload:
                from category_golden_benchmark import REVIEW_PATH, read_golden_reviews
                reviews = read_golden_reviews()
                for issue in payload["issues"]:
                    row = reviews.get(str(issue.get("row_id")), {})
                    issue.update({key: row.get(key, "") for key in ("selected_category", "reviewer", "reviewed_at")})
                payload["review_file"] = REVIEW_PATH.name
                payload["categories"] = _category_labels()
                self._send_json(payload)
            else:
                self._send_json({"message": "No golden-set result yet. Run category_golden_benchmark.py."}, HTTPStatus.NOT_FOUND)
            return
        if parsed.path in ("", "/"):
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in {"/api/loading-feedback/context", "/api/loading-feedback/respond"}:
            self._loading_feedback_request(parsed.path.endswith("/respond"))
            return
        if parsed.path in {"/api/engineer-review/task", "/api/engineer-review/goal", "/api/engineer-review/review", "/api/engineer-review/action", "/api/engineer-review/impact", "/api/engineer-review/access", "/api/engineer-review/preparation"}:
            self._engineer_review_request(parsed.path.rsplit("/", 1)[-1])
            return
        if parsed.path == "/api/field-issue-offload":
            self._submit_field_issue_offload()
            return
        if parsed.path == "/api/prize-refresh":
            self._refresh_prize_photos()
            return
        if parsed.path == "/api/prize-like":
            self._save_prize_like()
            return
        if parsed.path == "/api/run-batch":
            self._start_batch()
            return
        if parsed.path == "/api/restart":
            self._restart_server()
            return
        if parsed.path == "/api/avatar-non-use-reason-submit":
            self._handle_avatar_non_use_reason_submit(from_post=True)
            return
        if parsed.path == "/api/avatar-result-feedback-submit":
            self._handle_avatar_result_feedback_submit(from_post=True)
            return
        if parsed.path == "/api/avatar-non-use-reason":
            self._save_avatar_non_use_reason()
            return
        if parsed.path == "/api/avatar-result-feedback":
            self._save_avatar_result_feedback()
            return
        if parsed.path == "/api/category-review":
            self._save_category_review()
            return
        if parsed.path == "/api/category-golden-review":
            self._save_golden_review()
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def _loading_feedback_request(self, submit: bool) -> None:
        try:
            if self.headers.get("Sec-Fetch-Site", "") in {"same-site", "cross-site"}:
                self._send_json({"message": "Use the response form on this dashboard."}, HTTPStatus.FORBIDDEN)
                return
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Send responses as JSON.")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 8192:
                raise ValueError("Invalid request size.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid response.")
            token = payload.get("token")
            result = save_response(token, payload.get("reason"), payload.get("comment", "")) if submit else invitation_context(token)
            self._send_json(result)
        except (ValueError, UnicodeError) as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except OSError:
            self._send_json({"message": "Unable to save or load your response. Please try again."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._add_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _engineer_review_request(self, operation: str = "") -> None:
        try:
            store = _review_workspace()
            authorization = self.headers.get("Authorization", "")
            personal_engineer = self.headers.get("X-Review-Engineer", "")
            manager = not personal_engineer and authorization.startswith("Bearer ") and store.authorized(authorization[7:])
            personal = bool(personal_engineer) and authorization.startswith("Bearer ") and store.engineer_authorized(personal_engineer, authorization[7:])
            if not manager and not personal:
                self._send_json({"message": "Manager access required. Unlock the review workspace."}, HTTPStatus.UNAUTHORIZED)
                return
            origin = self.headers.get("Origin")
            fetch_site = self.headers.get("Sec-Fetch-Site", "")
            if fetch_site in {"same-site", "cross-site"} or (origin and fetch_site != "same-origin"):
                self._send_json({"message": "Review requests must come from this dashboard."}, HTTPStatus.FORBIDDEN)
                return
            if not operation:
                engineer = parse_qs(urlparse(self.path).query).get("engineer", [""])[0]
                if personal and name_key(engineer) != name_key(personal_engineer):
                    self._send_json({"message": "Your access is limited to your own review."}, HTTPStatus.FORBIDDEN)
                    return
                self._send_json(self._review_visibility(store.read(engineer), manager))
                return
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Send review updates as JSON.")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 65536:
                raise ValueError("Request must be between 1 and 65536 bytes.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("engineer"), str) or not isinstance(payload.get("record"), dict):
                raise ValueError("Engineer and record are required.")
            engineer, record = payload["engineer"], payload["record"]
            if personal and (name_key(engineer) != name_key(personal_engineer) or operation in {"review", "access"}):
                self._send_json({"message": "Manager access is required for this operation."}, HTTPStatus.FORBIDDEN)
                return
            if operation == "access":
                store.set_engineer_access(engineer, record.get("password", ""))
                self._send_json(self._review_visibility(store.read(engineer), manager))
                return
            if personal and operation == "action":
                existing = next((item for item in store.read(engineer)["actions"] if item["id"] == record.get("id")), None)
                if record.get("owner") != "engineer" or (existing and existing["owner"] != "engineer"):
                    self._send_json({"message": "Only the manager can update manager actions."}, HTTPStatus.FORBIDDEN)
                    return
            if operation == "task":
                result = store.save_task(engineer, record, payload.get("revision", ""), actor="review-manager" if manager else name_key(engineer))
                with ACTIVITY_LOCK:
                    ACTIVITY_CACHE.update(key=None, payload=None, checked_at=0.0)
            else:
                workload = None
                if operation == "review":
                    rows = attach_loading_feedback(_load_test_team_loading().get("rows", []))
                    member = next((row for row in rows if name_key(row.get("name", "")) == name_key(engineer)), {})
                    active_ips = member.get("active_uips", max(0, int(member.get("uips", 0)) - int(member.get("stale_ips", 0)) - int(member.get("close_pending", 0))))
                    active_hsd = member.get("active_hsd", max(0, int(member.get("uhsd", 0)) - int(member.get("stale_hsd", 0))))
                    workload = {"issue_count": int(active_ips) + int(active_hsd) + int(member.get("jira", 0)),
                                "weighted": float(member["weighted_loading_value"]) if member.get("weighted_loading_value") is not None else None,
                                "issues": [issue for issue in member.get("issue_details", []) if not issue.get("is_stale") and not issue.get("excluded_no_reply")]}
                result = store.save_record(engineer, operation, record, workload, actor="review-manager" if manager else name_key(engineer))
            self._send_json(self._review_visibility(result, manager))
        except ConflictError as exc:
            self._send_json({"message": str(exc), "conflict": True}, HTTPStatus.CONFLICT)
        except (ValueError, UnicodeDecodeError, TypeError) as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except PermissionError:
            self._send_json({"message": "Workbook is locked by Excel or the service account cannot write to the source share. Close Excel and retry."}, HTTPStatus.LOCKED)
        except OSError:
            self._send_json({"message": "Source workbook or protected review storage is unavailable. No successful write-back was confirmed."}, HTTPStatus.SERVICE_UNAVAILABLE)
        except Exception as exc:
            print(f"[dashboard] Engineer review failed ({type(exc).__name__}).")
            self._send_json({"message": "Review operation failed. Reload to verify current state before retrying."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    @staticmethod
    def _review_visibility(result, manager):
        result["role"] = "manager" if manager else "engineer"
        if not manager:
            for review in result.get("reviews", []):
                review.pop("private_notes", None)
            result["task_peers"] = [{key: value for key, value in peer.items() if key != "name"} for peer in result.get("task_peers", [])]
        return result

    def _save_prize_like(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 4096:
            self._send_json({"message": "Invalid request body."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            self._send_json(_save_prize_like(payload.get("photo_id"), payload.get("voter_id")))
        except ValueError as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"message": f"Unable to save prize like ({type(exc).__name__})."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _refresh_prize_photos(self) -> None:
        from prize_album_monitor import check_for_updates

        try:
            result = check_for_updates()
            self._send_json({**_prize_photo_payload(), **result})
        except Exception as exc:
            self._send_json({"message": f"Prize album refresh failed ({type(exc).__name__})."}, HTTPStatus.BAD_GATEWAY)

    def _submit_field_issue_offload(self) -> None:
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site", "")
        if (origin and fetch_site != "same-origin") or fetch_site in {"same-site", "cross-site"} or self.headers.get_content_type() != "application/json":
            self._send_json({"message": "Invalid request origin or content type."}, HTTPStatus.FORBIDDEN)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 4096:
                raise ValueError("Invalid request body.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("case_number"), str):
                raise ValueError("Enter a valid IPS number.")
            self._send_json(_submit_field_issue_offload(payload["case_number"]))
        except (ValueError, UnicodeDecodeError, RuntimeError) as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"message": f"Unable to submit offload request ({type(exc).__name__})."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _add_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._add_cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_snapshot(self, selected_date: str) -> dict | None:
        path = SNAPSHOT_PATH if selected_date in ("", "latest") else HISTORY_PATH / f"{selected_date}.json"
        try:
            with path.open("r", encoding="utf-8") as handle:
                snapshot = json.load(handle)
            return snapshot if isinstance(snapshot, dict) else None
        except (OSError, ValueError):
            if selected_date not in ("", "latest"):
                latest = self._read_snapshot("latest")
                if latest and str(latest.get("generated_at", ""))[:10] == selected_date:
                    return latest
            return None

    def _send_dates(self) -> None:
        dates = []
        if HISTORY_PATH.exists():
            dates = sorted(
                (path.stem for path in HISTORY_PATH.glob("????-??-??.json")),
                reverse=True,
            )
        latest = self._read_snapshot("latest")
        latest_date = str(latest.get("generated_at", ""))[:10] if latest else ""
        if latest_date and latest_date not in dates:
            dates.insert(0, latest_date)
        self._send_json({"dates": dates})

    def _send_weights(self) -> None:
        payload = {"default_weight": 1.0, "category_weights": {}, "category_technology_weights": {}}
        try:
            with WEIGHT_MAP_PATH.open("r", encoding="utf-8") as handle:
                source = json.load(handle)
            if isinstance(source, dict):
                payload.update(
                    {
                        "default_weight": source.get("default_weight", 1.0),
                        "category_weights": source.get("category_weights") or {},
                        "category_technology_weights": source.get("category_technology_weights") or {},
                    }
                )
        except (OSError, ValueError):
            payload["message"] = "Weight configuration is unavailable."
        self._send_json(payload)

    def _send_snapshot(self, selected_date: str) -> None:
        payload = {
            "generated_at": None,
            "categories": [],
            "rows": [],
            "available": False,
            "selected_date": selected_date,
            "message": "No batch result is available yet. Run the daily loading batch first.",
            "jira_base_url": Sherlock.Jira.server.rstrip("/"),
        }
        snapshot = self._read_snapshot(selected_date)
        feedback_summary = load_feedback_summary()
        if snapshot is not None:
            payload.update(
                {
                    "generated_at": snapshot.get("generated_at"),
                    "categories": snapshot.get("categories") or [],
                    "rows": attach_loading_feedback(
                        _attach_team_loading_ownership(snapshot.get("rows") or []),
                        feedback_summary,
                    ),
                    "loading_feedback": feedback_summary,
                    "available": True,
                    "message": "",
                }
            )
        else:
            payload["loading_feedback"] = feedback_summary

        self._send_json(payload)

    def _send_activity(self, force: bool = False) -> None:
        try:
            self._send_json(_load_activity_workbook(force))
        except FileNotFoundError as exc:
            self._send_json(
                {"available": False, "message": f"Workbook unavailable: {exc}"},
                HTTPStatus.OK,
            )
        except ValueError as exc:
            self._send_json({"available": False, "message": f"Workbook unavailable: {exc}"}, HTTPStatus.OK)
        except PermissionError as exc:
            print(f"[dashboard] Permission denied reading activity workbook '{ACTIVITY_WORKBOOK_PATH}': {exc}")
            traceback.print_exc()
            self._send_json(
                {
                    "available": False,
                    "message": "Access denied to the activity workbook. Verify that the dashboard service account can read the configured workbook path.",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        except Exception as exc:
            print(f"[dashboard] Unable to read activity workbook '{ACTIVITY_WORKBOOK_PATH}': {exc}")
            traceback.print_exc()
            self._send_json(
                {"available": False, "message": f"Unable to read workbook ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _send_field_issues(self) -> None:
        try:
            self._send_json(_load_field_issues())
        except Exception as exc:
            self._send_json(
                {"issues": [], "message": f"Unable to query {FIELD_ISSUE_TABLE} ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _send_yearly_issues(self, year_text: str | None, source_table: str, force: bool = False) -> None:
        try:
            selected_year = int(year_text) if year_text else None
            if selected_year is not None and not 1900 <= selected_year <= 2200:
                raise ValueError
        except (TypeError, ValueError):
            self._send_json({"message": "Year must be a valid four-digit calendar year."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            if source_table not in {FIELD_ISSUE_TABLE, TEAM_LOADING_TEST_TABLE}:
                raise ValueError("Unsupported issue source table")
            self._send_json(_cached_yearly_issues(selected_year, source_table, force))
        except Exception as exc:
            self._send_json(
                {"message": f"Unable to query {source_table} ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _send_avatar_usage(self) -> None:
        try:
            self._send_json(_load_avatar_usage())
        except Exception as exc:
            print(f"[dashboard] Unable to load AVATAR usage ({type(exc).__name__}): {exc}")
            traceback.print_exc()
            self._send_json(
                {"message": f"Unable to load AVATAR usage ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _save_avatar_non_use_reason(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 4096:
            self._send_json({"message": "Invalid request body."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid request body.")
            self._send_json(_save_avatar_non_use_reason(payload))
        except ValueError as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json(
                {"message": f"Unable to save reason ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _save_avatar_result_feedback(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 4096:
            self._send_json({"message": "Invalid request body."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid request body.")
            self._send_json(_save_avatar_result_feedback(payload))
        except ValueError as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json(
                {"message": f"Unable to save feedback ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _send_html(self, body_html: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = body_html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_avatar_non_use_reason_submit(self, *, from_post: bool) -> None:
        params: dict[str, str] = {}
        if from_post:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 8192:
                self._send_html(_render_avatar_reason_submit_html({}, error_message="Invalid submission size."), HTTPStatus.BAD_REQUEST)
                return
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            content_type = self.headers.get_content_type()
            if content_type == "application/json":
                try:
                    parsed_json = json.loads(raw)
                    if isinstance(parsed_json, dict):
                        params = {str(k): str(v or "") for k, v in parsed_json.items()}
                except ValueError:
                    self._send_html(_render_avatar_reason_submit_html({}, error_message="Invalid JSON submission."), HTTPStatus.BAD_REQUEST)
                    return
            else:
                params = {key: values[0] for key, values in parse_qs(raw, keep_blank_values=True).items() if values}
        if not from_post:
            case_number = _normalize_avatar_case_number(params.get("ips_case_number"))
            existing = _read_avatar_non_use_reasons().get(case_number) if case_number else None
            if existing:
                for field in ("note", "engineer", "issue_created", "issue_title"):
                    if field not in params and existing.get(field):
                        params[field] = str(existing[field])
        else:
            parsed = urlparse(self.path)
            params = {key: values[0] for key, values in parse_qs(parsed.query, keep_blank_values=True).items() if values}

        reason_code = str(params.get("reason_code") or "").strip()
        if not reason_code:
            self._send_html(_render_avatar_reason_submit_html(params))
            return
        try:
            saved = _save_avatar_non_use_reason(params)
            self._send_html(_render_avatar_reason_submit_html(params, saved_result=saved))
        except ValueError as exc:
            self._send_html(_render_avatar_reason_submit_html(params, error_message=str(exc)), HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_html(
                _render_avatar_reason_submit_html(params, error_message=f"Unable to save reason ({type(exc).__name__})."),
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _handle_avatar_result_feedback_submit(self, *, from_post: bool) -> None:
        params: dict[str, str] = {}
        if from_post:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 8192:
                self._send_html(_render_avatar_result_feedback_submit_html({}, error_message="Invalid submission size."), HTTPStatus.BAD_REQUEST)
                return
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            content_type = self.headers.get_content_type()
            if content_type == "application/json":
                try:
                    parsed_json = json.loads(raw)
                    if isinstance(parsed_json, dict):
                        params = {str(k): str(v or "") for k, v in parsed_json.items()}
                except ValueError:
                    self._send_html(_render_avatar_result_feedback_submit_html({}, error_message="Invalid JSON submission."), HTTPStatus.BAD_REQUEST)
                    return
            else:
                params = {key: values[0] for key, values in parse_qs(raw, keep_blank_values=True).items() if values}
        else:
            parsed = urlparse(self.path)
        if not from_post:
            case_number = _normalize_avatar_case_number(params.get("ips_case_number"))
            existing = _read_avatar_result_feedback().get(case_number) if case_number else None
            if existing:
                for field in ("skill_area", "note", "technology", "use_kind", "engineer", "issue_created", "issue_title", "issue_url"):
                    if field not in params and existing.get(field):
                        params[field] = str(existing[field])
            params = {key: values[0] for key, values in parse_qs(parsed.query, keep_blank_values=True).items() if values}

        raw_code = str(params.get("feedback_code") or "").strip()
        feedback_code = AVATAR_RESULT_FEEDBACK_LEGACY_ALIASES.get(raw_code, raw_code)
        if not feedback_code:
            self._send_html(_render_avatar_result_feedback_submit_html(params))
            return
        try:
            saved = _save_avatar_result_feedback(params, require_failure_reason=from_post)
            self._send_html(_render_avatar_result_feedback_submit_html(params, saved_result=saved))
        except ValueError as exc:
            self._send_html(_render_avatar_result_feedback_submit_html(params, error_message=str(exc)), HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_html(
                _render_avatar_result_feedback_submit_html(params, error_message=f"Unable to save rating ({type(exc).__name__})."),
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _send_test_team_loading(self, force: bool = False) -> None:
        try:
            payload = dict(_cached_team_loading(force))
            feedback_summary = load_feedback_summary()
            payload["rows"] = attach_loading_feedback(payload.get("rows") or [], feedback_summary)
            payload["loading_feedback"] = feedback_summary
            self._send_json(payload)
        except Exception as exc:
            self._send_json(
                {"available": False, "rows": [], "message": f"Unable to query {TEAM_LOADING_TEST_TABLE} ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _send_category_prediction(self) -> None:
        try:
            self._send_json(_load_category_prediction())
        except FileNotFoundError:
            self._send_json(
                {"issues": [], "message": f"Category model not found: {CATEGORY_MODEL_PATH.name}."},
                HTTPStatus.NOT_FOUND,
            )
        except Exception as exc:
            self._send_json(
                {"issues": [], "message": f"Unable to load predictions ({type(exc).__name__})."},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _save_category_review(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 4096:
            self._send_json({"message": "Invalid request body."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid request body.")
            result = _save_category_review(payload)
            _invalidate_api_payloads()
            self._send_json(result)
        except ValueError as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"message": f"Unable to save review ({type(exc).__name__})."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _save_golden_review(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 4096:
            self._send_json({"message": "Invalid request body."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid request body.")
            result = _read_json(GOLDEN_BENCHMARK_PATH)
            if not result:
                raise ValueError("Golden benchmark is unavailable. Refresh it before reviewing.")
            from category_golden_benchmark import save_golden_review
            review = save_golden_review(
                result, payload.get("row_id"), payload.get("selected_category"),
                payload.get("reviewer"), set(_category_labels()),
            )
            self._send_json({"row_id": payload.get("row_id"), "review": review})
        except ValueError as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"message": f"Unable to save golden review ({type(exc).__name__})."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _send_batch_status(self) -> None:
        global RUN_FINISHED_AT, RUN_RETURN_CODE
        with RUN_LOCK:
            process = RUN_PROCESS
            if process is not None and process.poll() is not None:
                RUN_RETURN_CODE = process.returncode
                if RUN_FINISHED_AT is None:
                    RUN_FINISHED_AT = datetime.now().isoformat(timespec="seconds")
            running = process is not None and process.poll() is None
            payload = {
                "running": running,
                "started_at": RUN_STARTED_AT,
                "finished_at": RUN_FINISHED_AT,
                "return_code": RUN_RETURN_CODE,
            }
        self._send_json(payload)

    def _start_batch(self) -> None:
        global RUN_PROCESS, RUN_STARTED_AT, RUN_FINISHED_AT, RUN_RETURN_CODE
        with RUN_LOCK:
            if RUN_PROCESS is not None and RUN_PROCESS.poll() is None:
                self._send_json({"running": True, "message": "The batch is already running."}, HTTPStatus.CONFLICT)
                return
            if not BATCH_PATH.exists():
                self._send_json({"running": False, "message": f"Batch file not found: {BATCH_PATH.name}"}, HTTPStatus.NOT_FOUND)
                return
            if os.name == "nt":
                command = ["cmd.exe", "/d", "/c", f"{BATCH_PATH} --no-email"]
            else:
                command = ["sh", str(BATCH_PATH), "--no-email"]
            RUN_PROCESS = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            RUN_STARTED_AT = datetime.now().isoformat(timespec="seconds")
            RUN_FINISHED_AT = None
            RUN_RETURN_CODE = None
        self._send_json({"running": True, "started_at": RUN_STARTED_AT}, HTTPStatus.ACCEPTED)

    def _restart_server(self) -> None:
        global RESTART_REQUESTED_AT
        if os.name != "nt" or not RESTART_SCRIPT_PATH.is_file():
            self._send_json({"message": "Restart is only available on the Windows server."}, HTTPStatus.BAD_REQUEST)
            return
        with RUN_LOCK:
            now = datetime.now()
            if RESTART_REQUESTED_AT and now - RESTART_REQUESTED_AT < RESTART_COOLDOWN:
                self._send_json({"message": "A restart was requested less than 2 minutes ago."}, HTTPStatus.CONFLICT)
                return
            # Launch via WMI so the script is not a child of this process and survives the task stop it performs.
            inner = f'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{RESTART_SCRIPT_PATH}"'
            launcher = (
                "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
                f"-Arguments @{{CommandLine='{inner.replace(chr(39), chr(39) * 2)}'}}; exit $r.ReturnValue"
            )
            try:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", launcher],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._send_json({"message": f"Unable to start restart ({type(exc).__name__})."}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            if result.returncode != 0:
                self._send_json({"message": f"Unable to start restart (code {result.returncode})."}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            RESTART_REQUESTED_AT = now
        self._send_json({"restarting": True}, HTTPStatus.ACCEPTED)

    def log_message(self, format: str, *args: object) -> None:
        print(f"[dashboard] {self.address_string()} - {format % args}")


def _warm_caches() -> None:
    """Pre-load the slow data and Reader predictions used by active loading."""
    for name, loader in (
        ("activity workbook", _load_activity_workbook),
        ("category queue", _cached_category_queue),
        ("team loading", _cached_team_loading),
        ("yearly issues", lambda: _cached_yearly_issues(None, TEAM_LOADING_TEST_TABLE)),
    ):
        try:
            loader()
            print(f"[dashboard] Warmed {name} cache.")
        except Exception as exc:
            print(f"[dashboard] Could not warm {name} cache ({type(exc).__name__}).")
    try:
        _start_case_reader_backfill(_cached_category_queue())
    except Exception as exc:
        print(f"[dashboard] Could not start case-reader backfill ({type(exc).__name__}).")


def _start_snapshot_refresh() -> bool:
    global RUN_PROCESS, RUN_STARTED_AT, RUN_FINISHED_AT, RUN_RETURN_CODE
    with RUN_LOCK:
        if RUN_PROCESS is not None and RUN_PROCESS.poll() is None:
            return False
        if RUN_PROCESS is not None and RUN_PROCESS.returncode:
            print(f"[dashboard] Previous loading refresh exited with code {RUN_PROCESS.returncode}; retrying.")
        python_path = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        command = [str(python_path) if python_path.is_file() else sys.executable,
                   str(ROOT / "offload_reporter_issues.py"), "--snapshot-only"]
        log_path = ROOT / "logs" / "loading_auto_refresh.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as output:
            RUN_PROCESS = subprocess.Popen(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
        RUN_STARTED_AT = datetime.now().isoformat(timespec="seconds")
        RUN_FINISHED_AT = None
        RUN_RETURN_CODE = None
        print(f"[dashboard] Automatic loading refresh started at {RUN_STARTED_AT}.")
        return True


def _refresh_loading_periodically(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _start_snapshot_refresh()
        except Exception as exc:
            print(f"[dashboard] Unable to start loading refresh ({type(exc).__name__}); retrying in 10 minutes.")
        try:
            _field_offload_history()
        except Exception as exc:
            print(f"[dashboard] Unable to refresh field offload history ({type(exc).__name__}); retrying in 10 minutes.")
        try:
            if os.environ.get("PRIZE_MONITOR_ENABLED", "1").strip().casefold() in {"1", "true", "yes"}:
                from prize_album_monitor import check_for_updates
                result = check_for_updates(
                    album_url=os.environ.get("PRIZE_ALBUM_URL", "https://photos.app.goo.gl/nGhPx6gMRjqmHste7"),
                    page_url=os.environ.get("PRIZE_PAGE_URL", "https://wireless-ce-dashboard.intel.com/prize_2027.html"),
                )
                if result.get("new_photo_count"):
                    print(f"[dashboard] Sent prize update notification for {result['new_photo_count']} new photo(s).")
        except Exception as exc:
            print(f"[dashboard] Prize album check failed ({type(exc).__name__}); retrying in 10 minutes.")
        if stop.wait(LOADING_REFRESH_SECONDS):
            return


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the weighted team loading dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    try:
        _initialize_yearly_db_pool()
        print("[dashboard] Warmed yearly issue database connection pool.")
        _warm_test_team_loading_resources()
        print("[dashboard] Warmed Team loading model and schema metadata.")
    except Exception as exc:
        print(f"[dashboard] Could not warm yearly issue resources ({type(exc).__name__}).")
    server = ThreadingHTTPServer((args.host, args.port), LoadingDashboardHandler)
    print(f"Loading dashboard: http://{args.host}:{args.port}/")
    threading.Thread(target=_warm_caches, daemon=True).start()
    refresh_stop = threading.Event()
    refresh_thread = threading.Thread(target=_refresh_loading_periodically, args=(refresh_stop,), daemon=True)
    refresh_thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        refresh_stop.set()
        refresh_thread.join(timeout=5)
        server.server_close()
        _close_yearly_db_pool()


if __name__ == "__main__":
    main()
