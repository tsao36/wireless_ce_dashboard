from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.table import TableColumn


STATUSES = ("not_started", "in_progress", "blocked", "on_hold", "done")
GOAL_STATUSES = ("on_track", "at_risk", "achieved")
FIELDS = {
    "title": ("Tasks", "Task", "Task / Project", "Project", "Title"),
    "owner": ("Owner", "Engineer", "Assignee", "Technical Owner"),
    "year": ("Year",), "priority": ("Priority",), "complete": ("Complete", "Completed"),
    "id": ("CE Task ID",), "status": ("CE Status",), "due": ("CE Due Date",),
    "next_action": ("CE Next Action",), "blocker": ("CE Blocker",),
    "milestones": ("CE Milestones",), "goal_id": ("CE Goal ID",),
    "evidence": ("CE Evidence",), "kind": ("CE Type",), "updated_at": ("CE Updated At",),
}
LOCK = threading.RLock()


class ConflictError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def name_key(value: str) -> str:
    key = " ".join(str(value).strip().lower().split())
    return {"jack lee": "jackx lee", "steven chen": "steven1 chen", "steven": "steven1 chen", "bingyue": "bingyue sun",
            "zou juan": "juan zou", "timdaway": "timdaway lai", "kj": "kj fang",
            "brenton": "brenton wu", "sam": "sam hsu", "wesley": "wesley kuo",
            "yu-wei": "yu-wei chen", "henry su": "henryx su"}.get(key, key)


def text(value, limit=4000) -> str:
    if not isinstance(value, str) or len(value) > limit or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
        raise ValueError(f"Expected text of at most {limit} characters.")
    return value.strip()


def iso_date(value) -> str:
    value = text(value, 10)
    if value:
        date.fromisoformat(value)
    return value


def columns(sheet) -> dict:
    headers = {str(cell.value or "").strip().casefold(): cell.column for cell in sheet[1]}
    return {field: next((headers[label.casefold()] for label in labels if label.casefold() in headers), None)
            for field, labels in FIELDS.items()}


def cell_text(value) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return str(value) if value is not None else ""


def task_rows(workbook) -> list:
    tasks = []
    for sheet in workbook.worksheets:
        mapping = columns(sheet)
        if not mapping["title"] or not mapping["owner"]:
            continue
        for row in range(2, sheet.max_row + 1):
            values = {key: cell_text(sheet.cell(row, column).value).strip() if column else ""
                      for key, column in mapping.items()}
            if not values["title"] or not values["owner"]:
                continue
            if mapping["year"] and not re.search(rf"(?<!\d){date.today().year}(?!\d)", values["year"]):
                continue
            identity = f"{sheet.title}:{row}:{values['title']}:{name_key(values['owner'])}"
            values["id"] = values["id"] or hashlib.sha256(identity.encode()).hexdigest()[:32]
            if values["complete"].casefold() in {"y", "yes", "true", "done", "complete", "1"}:
                values["status"] = "done"
            elif values["status"] not in STATUSES or values["status"] == "done":
                values["status"] = "in_progress" if values["complete"] else "not_started"
            try:
                milestones = json.loads(values["milestones"] or "[]")
                values["milestones"] = validate_milestones(milestones)
            except (ValueError, TypeError):
                values["milestones"] = []
            values.update(sheet=sheet.title, row=row, kind=values["kind"] or "task")
            tasks.append(values)
    return tasks


def validate_milestones(value) -> list:
    if not isinstance(value, list) or len(value) > 40:
        raise ValueError("Use at most 40 milestones.")
    result = []
    for milestone in value:
        if not isinstance(milestone, dict) or not isinstance(milestone.get("done"), bool):
            raise ValueError("Each milestone needs a title and completion state.")
        title = text(milestone.get("title"), 200)
        if not title:
            raise ValueError("Milestone title is required.")
        result.append({"title": title, "done": milestone["done"]})
    return result


def extend_task_table(sheet, mapping: dict, row: int) -> None:
    for table in sheet.tables.values():
        left, top, right, bottom = range_boundaries(table.ref)
        if top != 1 or not (left <= mapping["title"] <= right and left <= mapping["owner"] <= right):
            continue
        if table.totalsRowCount and row >= bottom:
            raise ValueError("Appending into a table with totals is not supported. Add the row in Excel first.")
        last_column = max(right, max(column for column in mapping.values() if column))
        for column in range(right + 1, last_column + 1):
            header = str(sheet.cell(1, column).value or "").strip()
            if not header:
                raise ValueError("Cannot extend a structured table across an empty header.")
            table.tableColumns.append(TableColumn(id=len(table.tableColumns) + 1, name=header))
        table.ref = f"{get_column_letter(left)}1:{get_column_letter(last_column)}{max(bottom, row)}"
        if table.autoFilter:
            table.autoFilter.ref = table.ref


class ReviewWorkspace:
    def __init__(self, directory: Path, source, source_path: Path):
        self.directory = Path(directory)
        self.source = source
        self.source_path = Path(source_path)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = self.directory / "reviews.sqlite3"
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, kind TEXT NOT NULL, engineer TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL)")

    def authorized(self, password: str) -> bool:
        expected = os.environ.get("CFE_REVIEW_PASSWORD", "").strip()
        if not expected:
            path = self.directory / "access-password"
            with LOCK:
                if not path.exists():
                    with path.open("x", encoding="utf-8") as handle:
                        handle.write(secrets.token_urlsafe(36))
                    path.chmod(0o600)
                expected = path.read_text(encoding="utf-8").strip()
        return bool(password) and hmac.compare_digest(password.encode(), expected.encode())

    def _open(self):
        path = self.source()
        content = path.read_bytes()
        workbook = load_workbook(io.BytesIO(content), keep_vba=path.suffix.lower() == ".xlsm", keep_links=True)
        return path, content, hashlib.sha256(content).hexdigest(), workbook

    def _records(self, engineer: str, kind: str) -> list:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            rows = connection.execute("SELECT payload, version FROM records WHERE engineer=? AND kind=? ORDER BY rowid DESC", (name_key(engineer), kind)).fetchall()
        return [{**json.loads(payload), "version": version} for payload, version in rows]

    def read(self, engineer: str) -> dict:
        engineer = text(engineer, 160)
        if not engineer:
            raise ValueError("Choose an engineer.")
        with LOCK:
            path, content, revision, workbook = self._open()
            try:
                tasks = [task for task in task_rows(workbook) if name_key(task["owner"]) == name_key(engineer)]
                history = []
                if "_CE_Audit" in workbook.sheetnames:
                    for row in workbook["_CE_Audit"].iter_rows(min_row=2, values_only=True):
                        if len(row) >= 6 and name_key(str(row[2])) == name_key(engineer):
                            history.append({"at": row[0], "task_id": row[1], "owner": row[2], "actor": row[3],
                                            "before": json.loads(row[4] or "null"), "after": json.loads(row[5])})
                return {"engineer": engineer, "revision": revision, "tasks": tasks,
                        "goals": self._records(engineer, "goal"), "reviews": self._records(engineer, "review"),
                        "history": history[-100:][::-1], "source": path.name,
                        "writeback_available": str(path).casefold() == str(self.source_path).casefold()}
            finally:
                workbook.close()

    @contextmanager
    def _write_lock(self, path):
        lock_path = path.with_name(f".{path.name}.ce-write.lock")
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise ConflictError("Workbook is being updated. Reload and retry. A stale lock requires administrator review.") from exc
        try:
            os.close(descriptor)
            yield
        finally:
            lock_path.unlink(missing_ok=True)

    def save_task(self, engineer: str, payload: dict, revision: str) -> dict:
        engineer = text(engineer, 160)
        if not engineer or not isinstance(payload, dict):
            raise ValueError("Engineer and task are required.")
        values = {key: text(payload.get(key, ""), 160 if key in {"id", "goal_id", "priority"} else 4000)
                  for key in ("id", "title", "status", "priority", "next_action", "blocker", "goal_id", "evidence", "kind")}
        values.update(owner=engineer, due=iso_date(payload.get("due", "")),
                      milestones=validate_milestones(payload.get("milestones", [])), updated_at=now())
        if not values["title"] or values["status"] not in STATUSES or values["kind"] not in {"task", "project"}:
            raise ValueError("Task title, valid status, and task/project type are required.")
        if values["status"] == "blocked" and not values["blocker"]:
            raise ValueError("Describe the blocker before marking a task blocked.")
        if values["goal_id"] and values["goal_id"] not in {goal["id"] for goal in self._records(engineer, "goal")}:
            raise ValueError("Choose a goal belonging to this engineer.")
        with LOCK:
            path = self.source()
            if str(path).casefold() != str(self.source_path).casefold():
                raise ValueError("Source workbook is unavailable. Refusing to write to a downloaded cache.")
            with self._write_lock(path):
                path, content, actual_revision, workbook = self._open()
                temporary = None
                try:
                    if not revision or revision != actual_revision:
                        raise ConflictError("Workbook changed since loading. Reload before saving; your changes were not applied.")
                    with zipfile.ZipFile(io.BytesIO(content)) as archive:
                        if any(name.startswith(("xl/slicerCaches/", "xl/activeX/", "_xmlsignatures/")) for name in archive.namelist()):
                            raise ValueError("Workbook contains unsupported signed or interactive features; write-back was blocked to preserve them.")
                    tasks = task_rows(workbook)
                    before = next((task for task in tasks if task["id"] == values["id"]), None)
                    if values["id"] and (not before or name_key(before["owner"]) != name_key(engineer)):
                        raise ConflictError("Task moved, changed owner, or was removed. Reload before saving.")
                    if before:
                        sheet, row = workbook[before["sheet"]], before["row"]
                    else:
                        sheet = workbook["CFE_tasks"] if "CFE_tasks" in workbook.sheetnames else workbook.create_sheet("CFE_tasks")
                        row = max(2, sheet.max_row + 1)
                        values["id"] = uuid.uuid4().hex
                    mapping = columns(sheet)
                    preserve_year = bool(before) or (bool(mapping["title"]) and not mapping["year"])
                    values.update(year=before["year"] if before else str(date.today().year), complete="Y" if values["status"] == "done" else "N")
                    for key, value in values.items():
                        if key not in FIELDS:
                            continue
                        if key == "year" and preserve_year:
                            continue
                        column = mapping.get(key)
                        if not column:
                            column = max((cell.column for cell in sheet[1] if str(cell.value or "").strip()), default=0) + 1
                            if any(sheet.cell(index, column).value is not None for index in range(2, sheet.max_row + 1)):
                                raise ValueError("An unlabelled source column contains data. Add a header in Excel before extending tracking fields.")
                            sheet.cell(1, column, FIELDS[key][0]).font = Font(bold=True)
                            mapping[key] = column
                        cell = sheet.cell(row, column)
                        if cell.data_type == "f":
                            raise ValueError(f"Cannot replace a formula in {sheet.title}!{cell.coordinate}.")
                        cell.value = int(value) if key == "year" else json.dumps(value, ensure_ascii=False) if key == "milestones" else value
                        cell.data_type = "n" if key == "year" else "s"
                    extend_task_table(sheet, mapping, row)
                    if "_CE_Audit" not in workbook.sheetnames:
                        audit = workbook.create_sheet("_CE_Audit")
                        audit.append(["UTC", "Task ID", "Owner", "Actor", "Before", "After"])
                        audit.sheet_state = "hidden"
                    audit = workbook["_CE_Audit"]
                    audit_before = json.dumps(before, ensure_ascii=False)
                    audit_after = json.dumps(values, ensure_ascii=False)
                    if max(len(audit_before), len(audit_after)) > 32767:
                        raise ValueError("Task history exceeds Excel's cell limit. Shorten the combined notes or milestone titles before saving.")
                    audit.append([now(), values["id"], engineer, "review-manager",
                                  audit_before, audit_after])
                    for cell in audit[audit.max_row]:
                        if isinstance(cell.value, str):
                            cell.data_type = "s"
                    backup = self.directory / "backups"
                    backup.mkdir(exist_ok=True)
                    backup_path = backup / f"{actual_revision}{path.suffix}"
                    if not backup_path.exists():
                        backup_path.write_bytes(content)
                    descriptor, filename = tempfile.mkstemp(prefix=".ce-review-", suffix=path.suffix, dir=path.parent)
                    os.close(descriptor)
                    temporary = Path(filename)
                    workbook.save(temporary)
                    if hashlib.sha256(path.read_bytes()).hexdigest() != actual_revision:
                        raise ConflictError("Excel changed during save. No changes were applied; reload and retry.")
                    os.replace(temporary, path)
                finally:
                    workbook.close()
                    if temporary:
                        temporary.unlink(missing_ok=True)
        return self.read(engineer)

    def save_record(self, engineer: str, kind: str, payload: dict, workload=None) -> dict:
        engineer = text(engineer, 160)
        if not engineer or not isinstance(payload, dict):
            raise ValueError("Engineer and review data are required.")
        workspace = self.read(engineer)
        if kind == "goal":
            record = {key: text(payload.get(key, ""), 1000) for key in ("title", "metric", "target", "current", "evidence", "status")}
            if not record["title"] or not record["metric"] or not record["target"] or record["status"] not in GOAL_STATUSES:
                raise ValueError("Goal title, measure, target, and valid status are required.")
            record.update(due=iso_date(payload.get("due", "")), year=date.today().year)
        elif kind == "review":
            record = {key: text(payload.get(key, ""), 8000) for key in ("accomplishments", "discussion", "support", "decisions", "evidence")}
            if not record["discussion"] and not record["accomplishments"]:
                raise ValueError("Record an accomplishment or discussion before saving a review.")
            record.update(date=iso_date(payload.get("date", "")), next_date=iso_date(payload.get("next_date", "")))
            if not record["date"]:
                raise ValueError("Review date is required.")
            commitments = payload.get("commitment_ids", [])
            if not isinstance(commitments, list) or any(not isinstance(item, str) for item in commitments):
                raise ValueError("Choose valid commitment tasks.")
            if set(commitments) - {task["id"] for task in workspace["tasks"]}:
                raise ValueError("A commitment task no longer exists. Reload before saving.")
            record.update(commitment_ids=commitments, tasks=workspace["tasks"], goals=workspace["goals"], workload=workload or {})
        else:
            raise ValueError("Unknown review record type.")
        identity = text(payload.get("id", ""), 80) or uuid.uuid4().hex
        record.update(id=identity, updated_at=now(), actor="review-manager")
        with LOCK, closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute("SELECT version, kind, engineer FROM records WHERE id=?", (identity,)).fetchone()
            if previous:
                if kind == "review":
                    raise ValueError("Saved review snapshots are immutable. Create a follow-up review instead.")
                if previous[1:] != (kind, name_key(engineer)) or previous[0] != payload.get("version"):
                    raise ConflictError("Goal changed since loading. Reload before saving.")
            elif payload.get("id"):
                raise ConflictError("Record no longer exists. Reload before saving.")
            version = previous[0] + 1 if previous else 1
            connection.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?,?)",
                               (identity, kind, name_key(engineer), version, json.dumps(record, ensure_ascii=True)))
        return {**workspace, "goals": self._records(engineer, "goal"), "reviews": self._records(engineer, "review")}