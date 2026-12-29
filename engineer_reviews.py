from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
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
    "completed_at": ("CE Completed At",), "original_due": ("CE Original Due",), "scope": ("CE Scope",),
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


def task_rows(workbook, all_years=False) -> list:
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
            identity = f"{sheet.title}:{row}:{values['title']}:{name_key(values['owner'])}"
            values["id"] = values["id"] or hashlib.sha256(identity.encode()).hexdigest()[:32]
            if values["complete"].casefold() in {"y", "yes", "true", "done", "complete", "1"}:
                values["status"] = "done"
            elif values["status"] not in STATUSES or values["status"] == "done":
                values["status"] = "in_progress" if values["complete"] else "not_started"
            if not all_years and mapping["year"] and not re.search(rf"(?<!\d){date.today().year}(?!\d)", values["year"]) and values["status"] == "done" and not values["completed_at"].startswith(str(date.today().year)):
                continue
            try:
                milestones = json.loads(values["milestones"] or "[]")
                values["milestones"] = validate_milestones(milestones)
            except (ValueError, TypeError):
                values["milestones"] = []
            values.update(sheet=sheet.title, row=row, kind=values["kind"] or "task")
            tasks.append(values)
    return tasks


def task_metrics(tasks, year=None):
    year = year or date.today().year
    annual = [task for task in tasks if not task.get("year") or re.search(rf"(?<!\d){year}(?!\d)", task["year"])
              or str(task.get("completed_at", "")).startswith(str(year))]
    done = [task for task in annual if task["status"] == "done"]
    dated = [task for task in done if task.get("completed_at") and task.get("original_due")]
    on_time = sum(task["completed_at"][:10] <= task["original_due"] for task in dated)
    return {"assigned": len(annual), "completed": len(done),
            "projects": sum(task.get("kind") == "project" for task in done),
            "completion_rate": round(len(done) / len(annual) * 100, 1) if annual else None,
            "on_time_rate": round(on_time / len(dated) * 100, 1) if dated else None,
            "on_time_sample": len(dated), "undated_completed": len(done) - len(dated),
            "open": sum(task["status"] != "done" for task in tasks),
            "blocked": sum(task["status"] == "blocked" for task in tasks),
            "overdue": sum(bool(task.get("due")) and task["due"] < date.today().isoformat() and task["status"] != "done" for task in tasks)}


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
            connection.execute("CREATE TABLE IF NOT EXISTS engineer_access (engineer TEXT PRIMARY KEY, salt BLOB NOT NULL, digest BLOB NOT NULL)")

    def authorized(self, password: str) -> bool:
        expected = os.environ.get("CFE_REVIEW_PASSWORD", "").strip()
        if not expected:
            path = self.directory / "access-password"
            with LOCK:
                if not path.exists():
                    with path.open("x", encoding="utf-8") as handle:
                        handle.write("123")
                    path.chmod(0o600)
                expected = path.read_text(encoding="utf-8").strip()
        return bool(password) and hmac.compare_digest(password.encode(), expected.encode())

    def set_engineer_access(self, engineer, password):
        engineer, password = text(engineer, 160), text(password, 200)
        if not engineer or not password:
            raise ValueError("Engineer and personal password are required.")
        salt = os.urandom(32)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200000)
        with LOCK, closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT OR REPLACE INTO engineer_access VALUES (?,?,?)", (name_key(engineer), salt, digest))

    def engineer_authorized(self, engineer, password):
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute("SELECT salt,digest FROM engineer_access WHERE engineer=?", (name_key(engineer),)).fetchone()
        return bool(row and password) and hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", password.encode(), row[0], 200000), row[1])

    def _open(self):
        path = self.source()
        content = path.read_bytes()
        workbook = load_workbook(io.BytesIO(content), keep_vba=path.suffix.lower() == ".xlsm", keep_links=True)
        return path, content, hashlib.sha256(content).hexdigest(), workbook

    def _records(self, engineer: str, kind: str) -> list:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            rows = connection.execute("SELECT payload, version FROM records WHERE engineer=? AND kind=? ORDER BY rowid DESC", (name_key(engineer), kind)).fetchall()
        records = [{**json.loads(payload), "version": version} for payload, version in rows]
        return sorted(records, key=lambda item: (item.get("date", ""), item.get("updated_at", "")), reverse=True)

    def read(self, engineer: str) -> dict:
        engineer = text(engineer, 160)
        if not engineer:
            raise ValueError("Choose an engineer.")
        with LOCK:
            path, content, revision, workbook = self._open()
            try:
                tasks = [task for task in task_rows(workbook) if name_key(task["owner"]) == name_key(engineer)]
                all_tasks = task_rows(workbook, all_years=True)
                owners = sorted({name_key(task["owner"]) for task in all_tasks})
                metrics = task_metrics([task for task in all_tasks if name_key(task["owner"]) == name_key(engineer)])
                peers = [{"name": owner, **task_metrics([task for task in all_tasks if name_key(task["owner"]) == owner])} for owner in owners]
                history = []
                if "_CE_Audit" in workbook.sheetnames:
                    for row in workbook["_CE_Audit"].iter_rows(min_row=2, values_only=True):
                        if len(row) >= 6 and name_key(str(row[2])) == name_key(engineer):
                            history.append({"at": row[0], "task_id": row[1], "owner": row[2], "actor": row[3],
                                            "before": json.loads(row[4] or "null"), "after": json.loads(row[5])})
                return {"engineer": engineer, "revision": revision, "tasks": tasks,
                        "goals": self._records(engineer, "goal"), "reviews": self._records(engineer, "review"),
                        "actions": self._records(engineer, "action"), "impacts": self._records(engineer, "impact"),
                        "preparations": self._records(engineer, "preparation"),
                        "task_metrics": metrics, "task_peers": peers, "year": date.today().year,
                        "annual_tasks": [task for task in all_tasks if name_key(task["owner"]) == name_key(engineer)],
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

    def save_task(self, engineer: str, payload: dict, revision: str, actor="review-manager") -> dict:
        engineer = text(engineer, 160)
        if not engineer or not isinstance(payload, dict):
            raise ValueError("Engineer and task are required.")
        values = {key: text(payload.get(key, ""), 160 if key in {"id", "goal_id", "priority"} else 4000)
                  for key in ("id", "title", "status", "priority", "next_action", "blocker", "goal_id", "evidence", "kind", "scope")}
        values.update(owner=engineer, due=iso_date(payload.get("due", "")),
                      milestones=validate_milestones(payload.get("milestones", [])), updated_at=now())
        if not values["title"] or values["status"] not in STATUSES or values["kind"] not in {"task", "project"}:
            raise ValueError("Task title, valid status, and task/project type are required.")
        if values["status"] == "blocked" and not values["blocker"]:
            raise ValueError("Describe the blocker before marking a task blocked.")
        if values["scope"] not in {"", "small", "standard", "major", "strategic"}:
            raise ValueError("Choose a valid task scope.")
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
                    tasks = task_rows(workbook, all_years=True)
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
                    values["original_due"] = (before or {}).get("original_due") or (before or {}).get("due") or values["due"]
                    values["completed_at"] = ((before or {}).get("completed_at") or ("" if before and before["status"] == "done" else date.today().isoformat())) if values["status"] == "done" else ""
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
                    audit.append([now(), values["id"], engineer, actor,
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

    def save_record(self, engineer: str, kind: str, payload: dict, workload=None, actor="review-manager") -> dict:
        engineer = text(engineer, 160)
        if not engineer or not isinstance(payload, dict):
            raise ValueError("Engineer and review data are required.")
        workspace = self.read(engineer)
        if kind == "goal":
            record = {key: text(payload.get(key, ""), 1000) for key in ("title", "metric", "target", "current", "evidence", "status")}
            if not record["title"] or not record["metric"] or not record["target"] or record["status"] not in GOAL_STATUSES:
                raise ValueError("Goal title, measure, target, and valid status are required.")
            record.update(due=iso_date(payload.get("due", "")), year=int(payload.get("year", date.today().year)))
        elif kind in {"review", "preparation"}:
            record = {key: text(payload.get(key, ""), 8000) for key in ("accomplishments", "discussion", "support", "decisions", "evidence", "check_in", "self_assessment", "private_notes", "development")}
            if kind == "preparation":
                record.pop("private_notes", None)
            if not record["discussion"] and not record["accomplishments"]:
                raise ValueError("Record an accomplishment or discussion before saving a review.")
            record.update(date=iso_date(payload.get("date", "")), next_date=iso_date(payload.get("next_date", "")))
            if not record["date"]:
                raise ValueError("Review date is required.")
            if record["next_date"] and record["next_date"] < record["date"]:
                raise ValueError("Next review cannot be before this review.")
            commitments = payload.get("commitment_ids", [])
            if not isinstance(commitments, list) or any(not isinstance(item, str) for item in commitments):
                raise ValueError("Choose valid commitment tasks.")
            if set(commitments) - {task["id"] for task in workspace["tasks"]}:
                raise ValueError("A commitment task no longer exists. Reload before saving.")
            record.update(commitment_ids=commitments, tasks=workspace["tasks"], goals=workspace["goals"], workload=workload or {},
                          actions=workspace["actions"], impacts=workspace["impacts"], task_metrics=workspace["task_metrics"])
        elif kind == "action":
            record = {key: text(payload.get(key, ""), 4000) for key in ("title", "owner", "status", "evidence")}
            if not record["title"] or record["owner"] not in {"manager", "engineer"} or record["status"] not in {"open", "done", "blocked"}:
                raise ValueError("Action title, owner, and valid status are required.")
            record.update(due=iso_date(payload.get("due", "")))
            previous_action = next((item for item in workspace["actions"] if item["id"] == payload.get("id")), {})
            record["original_due"] = previous_action.get("original_due") or previous_action.get("due") or record["due"]
            record["completed_at"] = (previous_action.get("completed_at") or date.today().isoformat()) if record["status"] == "done" else ""
        elif kind == "impact":
            record = {key: text(payload.get(key, ""), 4000) for key in ("title", "category", "impact", "evidence")}
            if not record["title"] or not record["impact"]:
                raise ValueError("Contribution and impact are required.")
            record.update(date=iso_date(payload.get("date", "")))
            if not record["date"]:
                raise ValueError("Contribution date is required.")
        else:
            raise ValueError("Unknown review record type.")
        identity = text(payload.get("id", ""), 80) or uuid.uuid4().hex
        record.update(id=identity, updated_at=now(), actor=actor)
        with LOCK, closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute("SELECT version, kind, engineer FROM records WHERE id=?", (identity,)).fetchone()
            if previous:
                if kind in {"review", "preparation"}:
                    raise ValueError("Saved review snapshots are immutable. Create a follow-up review instead.")
                if previous[1:] != (kind, name_key(engineer)) or previous[0] != payload.get("version"):
                    raise ConflictError("Record changed since loading. Reload before saving.")
            elif payload.get("id"):
                raise ConflictError("Record no longer exists. Reload before saving.")
            version = previous[0] + 1 if previous else 1
            connection.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?,?)",
                               (identity, kind, name_key(engineer), version, json.dumps(record, ensure_ascii=True)))
        return {**workspace, "goals": self._records(engineer, "goal"), "reviews": self._records(engineer, "review"),
                "preparations": self._records(engineer, "preparation"),
                "actions": self._records(engineer, "action"), "impacts": self._records(engineer, "impact")}
