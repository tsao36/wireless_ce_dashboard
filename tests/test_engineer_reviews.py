import json
import os
import tempfile
import unittest
import threading
import urllib.error
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.utils import range_boundaries
from openpyxl.worksheet.table import Table
from openpyxl.styles import Font

from engineer_reviews import ConflictError, ReviewWorkspace


class ReviewWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "tasks.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "CFE_tasks"
        sheet.append(["Tasks", "Year", "Priority", "Owner", "Complete", "Formula"])
        from datetime import date
        sheet.append(["Roaming test", date.today().year, "P1", "Timdaway Lai", "N", "=1+2"])
        sheet.append(["Other engineer", date.today().year, "P2", "Sam Hsu", "N"])
        sheet.add_table(Table(displayName="tblTasks", ref="A1:F3"))
        sheet.cell(1, 40).font = Font(bold=True)
        workbook.save(self.path)
        workbook.close()
        self.store = ReviewWorkspace(self.root / ".private", lambda: self.path, self.path)

    def task(self):
        state = self.store.read("Timdaway Lai")
        return state, {**state["tasks"][0], "status": "in_progress", "kind": "task"}

    def test_writeback_preserves_formulas_and_tracks_history(self):
        state, task = self.task()
        task.update(status="done", next_action="Share report", milestones=[{"title": "Report", "done": True}])
        saved = self.store.save_task("Timdaway Lai", task, state["revision"])
        self.assertEqual(saved["tasks"][0]["status"], "done")
        self.assertEqual(saved["history"][0]["after"]["next_action"], "Share report")
        workbook = load_workbook(self.path)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook["CFE_tasks"]["F2"].value, "=1+2")
        self.assertEqual(workbook["CFE_tasks"]["E2"].value, "Y")
        self.assertEqual(workbook["_CE_Audit"].sheet_state, "hidden")
        self.assertEqual(len(list((self.store.directory / "backups").iterdir())), 1)

    def test_stale_save_is_rejected_without_overwriting(self):
        state, task = self.task()
        self.store.save_task("Timdaway Lai", task, state["revision"])
        with self.assertRaises(ConflictError):
            self.store.save_task("Timdaway Lai", task, state["revision"])

    def test_new_task_and_formula_injection_are_safe(self):
        state = self.store.read("Timdaway Lai")
        saved = self.store.save_task("Timdaway Lai", {"title": "=WEBSERVICE(\"bad\")", "kind": "project", "status": "not_started"}, state["revision"])
        self.assertEqual(len(saved["tasks"]), 2)
        workbook = load_workbook(self.path)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook["CFE_tasks"].cell(4, 1).data_type, "s")
        table = workbook["CFE_tasks"].tables["tblTasks"]
        self.assertEqual(range_boundaries(table.ref)[3], 4)
        self.assertEqual(len(table.tableColumns), max(cell.column for cell in workbook["CFE_tasks"][1] if cell.value))

    def test_cache_write_is_rejected(self):
        store = ReviewWorkspace(self.root / ".cache-private", lambda: self.path, self.root / "real.xlsx")
        state, task = self.task()
        with self.assertRaisesRegex(ValueError, "cache"):
            store.save_task("Timdaway Lai", task, state["revision"])

    def test_other_engineer_task_cannot_be_updated(self):
        state, task = self.task()
        with self.assertRaises(ConflictError):
            self.store.save_task("Sam Hsu", task, state["revision"])

    def test_short_owner_names_can_be_read_and_updated(self):
        from datetime import date
        workbook = load_workbook(self.path)
        sheet = workbook["CFE_tasks"]
        for owner in ("Steven", "Yu-Wei", "Henry Su"):
            sheet.append([f"Task for {owner}", date.today().year, "P1", owner, "N"])
        workbook.save(self.path)
        workbook.close()
        for engineer, owner in (("Steven1 Chen", "Steven"), ("Yu-Wei Chen", "Yu-Wei"), ("Henryx Su", "Henry Su")):
            with self.subTest(engineer=engineer):
                state = self.store.read(engineer)
                self.assertEqual([task["owner"] for task in state["tasks"]], [owner])
                saved = self.store.save_task(engineer, {**state["tasks"][0], "status": "in_progress"}, state["revision"])
                self.assertEqual(saved["tasks"][0]["owner"], engineer)

    def test_external_excel_completion_is_respected(self):
        state, task = self.task()
        self.store.save_task("Timdaway Lai", {**task, "status": "done"}, state["revision"])
        workbook = load_workbook(self.path)
        workbook["CFE_tasks"]["E2"] = "N"
        workbook.save(self.path)
        workbook.close()
        self.assertEqual(self.store.read("Timdaway Lai")["tasks"][0]["status"], "in_progress")

    def test_half_year_assignments_are_included_and_preserved(self):
        from datetime import date
        workbook = load_workbook(self.path)
        original_year = f"{date.today().year} H2"
        workbook["CFE_tasks"]["B2"] = original_year
        workbook.save(self.path)
        workbook.close()
        state, task = self.task()
        self.store.save_task("Timdaway Lai", task, state["revision"])
        workbook = load_workbook(self.path)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook["CFE_tasks"]["B2"].value, original_year)

    def test_lock_and_failed_replace_do_not_change_source(self):
        state, task = self.task()
        original = self.path.read_bytes()
        lock = self.path.with_name(f".{self.path.name}.ce-write.lock")
        lock.touch()
        with self.assertRaises(ConflictError):
            self.store.save_task("Timdaway Lai", task, state["revision"])
        lock.unlink()
        with patch("engineer_reviews.os.replace", side_effect=PermissionError("Excel lock")):
            with self.assertRaises(PermissionError):
                self.store.save_task("Timdaway Lai", task, state["revision"])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(lock.exists())

    def test_unicode_tracking_and_audit_are_not_truncated(self):
        state, task = self.task()
        note = "\u6e2c\u8a66" * 2000
        task.update(title=note, next_action=note, blocker=note, evidence=note,
                    milestones=[{"title": "\u9a57\u8b49" * 100, "done": False} for _ in range(40)])
        result = self.store.save_task("Timdaway Lai", task, state["revision"])
        self.assertEqual(result["history"][0]["after"]["next_action"], note)
        self.assertEqual(len(result["tasks"][0]["milestones"]), 40)

    def test_oversized_audit_is_rejected_without_changing_excel(self):
        state, task = self.task()
        original = self.path.read_bytes()
        note = "\\" * 4000
        task.update(title=note, next_action=note, blocker=note, evidence=note,
                    milestones=[{"title": "\\" * 200, "done": False} for _ in range(40)])
        with self.assertRaisesRegex(ValueError, "cell limit"):
            self.store.save_task("Timdaway Lai", task, state["revision"])
        self.assertEqual(original, self.path.read_bytes())

    def test_goals_conflict_and_reviews_are_immutable_snapshots(self):
        state = self.store.save_record("Timdaway Lai", "goal", {"title": "Quality", "metric": "Reopen rate", "target": "Under 5%", "status": "on_track"})
        goal = state["goals"][0]
        saved = self.store.save_record("Timdaway Lai", "review", {"date": "2026-12-13", "discussion": "Agreed next steps", "commitment_ids": [state["tasks"][0]["id"]]}, {"issue_count": 7})
        review = saved["reviews"][0]
        self.assertEqual(review["workload"]["issue_count"], 7)
        self.assertEqual(len(review["tasks"]), 1)
        self.store.save_record("Timdaway Lai", "goal", {**goal, "current": "4%"})
        with self.assertRaises(ConflictError):
            self.store.save_record("Timdaway Lai", "goal", goal)
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.store.save_record("Timdaway Lai", "review", review)
        self.assertEqual(self.store.read("Sam Hsu")["reviews"], [])
        self.assertEqual(self.store.read("Timdaway Lai")["reviews"][0]["goals"][0].get("current"), "")

    def test_carryover_and_completion_dates_preserve_delivery_evidence(self):
        from datetime import date
        workbook = load_workbook(self.path)
        workbook["CFE_tasks"].cell(2, 2, date.today().year - 1)
        workbook.save(self.path)
        workbook.close()
        state, task = self.task()
        task.update(due=date.today().isoformat())
        state = self.store.save_task("Timdaway Lai", task, state["revision"])
        task = state["tasks"][0]
        self.assertEqual(task["original_due"], date.today().isoformat())
        state = self.store.save_task("Timdaway Lai", {**task, "status": "done", "due": "2099-01-01"}, state["revision"])
        annual = state["annual_tasks"][0]
        self.assertEqual(annual["completed_at"], date.today().isoformat())
        self.assertEqual(annual["original_due"], date.today().isoformat())
        self.assertEqual(state["task_metrics"]["completed"], 1)
        self.assertEqual(state["task_metrics"]["on_time_rate"], 100)

    def test_imported_completion_date_is_not_inferred_and_reviews_sort_by_date(self):
        state, task = self.task()
        workbook = load_workbook(self.path)
        workbook["CFE_tasks"].cell(2, 5, "Y")
        workbook.save(self.path)
        workbook.close()
        state = self.store.read("Timdaway Lai")
        state = self.store.save_task("Timdaway Lai", {**state["tasks"][0], "kind": "task"}, state["revision"])
        self.assertEqual(state["tasks"][0]["completed_at"], "")
        self.assertIsNone(state["task_metrics"]["on_time_rate"])
        for review_date in ["2026-12-29", "2026-01-05"]:
            self.store.save_record("Timdaway Lai", "review", {"date": review_date, "discussion": "Review"})
        self.assertEqual(self.store.read("Timdaway Lai")["reviews"][0]["date"], "2026-12-29")

    def test_blocker_validation_and_password_access(self):
        state, task = self.task()
        with self.assertRaisesRegex(ValueError, "blocker"):
            self.store.save_task("Timdaway Lai", {**task, "status": "blocked"}, state["revision"])
        with patch.dict(os.environ, {"CFE_REVIEW_PASSWORD": "test-manager-password"}):
            self.assertFalse(self.store.authorized(""))
            self.assertFalse(self.store.authorized("wrong"))
            self.assertTrue(self.store.authorized("test-manager-password"))


class ReviewApiTests(ReviewWorkspaceTests):
    def setUp(self):
        super().setUp()
        import loading_dashboard as dashboard
        self.dashboard = dashboard
        self.patches = [patch.object(dashboard, "_review_workspace", return_value=self.store),
                        patch.object(dashboard, "REVIEW_DATA_PATH", self.store.directory),
                        patch.dict(os.environ, {"CFE_REVIEW_PASSWORD": "test-manager-password"}),
                        patch.object(dashboard, "_load_test_team_loading", return_value={"rows": []})]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(dashboard.LoadingDashboardHandler, directory=str(self.root)))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, path, payload=None, password="test-manager-password", extra=None):
        headers = {"Authorization": f"Bearer {password}", **(extra or {})}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        request = urllib.request.Request(self.base + path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_api_requires_access_and_rejects_cross_origin(self):
        path = "/api/engineer-review?engineer=Timdaway%20Lai"
        self.assertEqual(self.request(path, password="")[0], 401)
        self.assertEqual(self.request(path, extra={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})[0], 403)
        status, state = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(len(state["tasks"]), 1)

    def test_personal_access_is_scoped_and_hides_private_notes(self):
        self.store.set_engineer_access("Timdaway Lai", "personal-test")
        self.store.save_record("Timdaway Lai", "review", {"date": "2026-12-29", "discussion": "Shared discussion", "private_notes": "Manager only"})
        headers = {"X-Review-Engineer": "Timdaway Lai"}
        status, result = self.request("/api/engineer-review?engineer=Timdaway%20Lai", password="personal-test", extra=headers)
        self.assertEqual(status, 200)
        self.assertEqual(result["role"], "engineer")
        self.assertNotIn("private_notes", result["reviews"][0])
        self.assertTrue(all("name" not in peer for peer in result["task_peers"]))
        self.assertEqual(self.request("/api/engineer-review?engineer=Sam%20Hsu", password="personal-test", extra=headers)[0], 403)
        self.assertEqual(self.request("/api/engineer-review/review", {"engineer": "Timdaway Lai", "record": {"date": "2026-12-29", "discussion": "Attempt"}}, password="personal-test", extra=headers)[0], 403)
        self.assertEqual(self.request("/api/engineer-review/access", {"engineer": "Timdaway Lai", "record": {"password": "changed"}}, password="personal-test", extra=headers)[0], 403)

    def test_engineer_can_contribute_and_cannot_change_manager_action(self):
        self.store.set_engineer_access("Timdaway Lai", "personal-test")
        state = self.store.save_record("Timdaway Lai", "action", {"title": "Provide equipment", "owner": "manager", "status": "open", "due": "2027-01-04"})
        action = state["actions"][0]
        headers = {"X-Review-Engineer": "Timdaway Lai"}
        self.assertEqual(self.request("/api/engineer-review/action", {"engineer": "Timdaway Lai", "record": {**action, "owner": "engineer", "status": "done"}}, password="personal-test", extra=headers)[0], 403)
        status, result = self.request("/api/engineer-review/impact", {"engineer": "Timdaway Lai", "record": {"date": "2026-12-29", "title": "Debug tool", "impact": "Saved investigation time"}}, password="personal-test", extra=headers)
        self.assertEqual(status, 200)
        self.assertEqual(result["impacts"][0]["actor"], "timdaway lai")
        status, result = self.request("/api/engineer-review/preparation", {"engineer": "Timdaway Lai", "record": {"date": "2026-12-29", "accomplishments": "Engineer notes", "private_notes": "Disallowed"}}, password="personal-test", extra=headers)
        self.assertEqual(status, 200)
        self.assertNotIn("private_notes", result["preparations"][0])
        self.assertEqual(result["reviews"], [])

    def test_api_save_writes_source_and_rejects_stale_version(self):
        state, task = self.task()
        payload = {"engineer": "Timdaway Lai", "record": {**task, "status": "done"}, "revision": state["revision"]}
        status, result = self.request("/api/engineer-review/task", payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["tasks"][0]["complete"], "Y")
        self.assertEqual(self.request("/api/engineer-review/task", payload)[0], 409)

    def test_private_files_cannot_be_downloaded(self):
        self.assertEqual(self.request("/.private/reviews.sqlite3")[0], 404)

    def test_api_rejects_large_request(self):
        self.assertEqual(self.request("/api/engineer-review/task", {"engineer": "A", "record": {}, "padding": "x" * 70000})[0], 400)


if __name__ == "__main__":
    unittest.main()
