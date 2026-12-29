"""Serve isolated browser-test data without reading or editing the live workbook."""
import json
import os
import sys
import tempfile
from datetime import date
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["CFE_REVIEW_PASSWORD"] = "123"
import loading_dashboard as dashboard
from engineer_reviews import ReviewWorkspace
from openpyxl import Workbook

root = Path(__file__).resolve().parents[1]
year = date.today().year
with tempfile.TemporaryDirectory(prefix="cfe-review-browser-") as directory:
    directory = Path(directory)
    source = directory / "tasks.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "CFE_tasks"
    sheet.append(["Tasks", "Year", "Owner", "Complete"])
    sheet.append(["Debug roaming", year, "Timdaway Lai", "N"])
    sheet.append(["Customer report", year, "Sam Hsu", "Y"])
    workbook.save(source)
    workbook.close()
    store = ReviewWorkspace(directory / ".reviews", lambda: source, source)
    dashboard._review_workspace = lambda: store
    loading = [{"name": "Timdaway Lai", "weighted_loading_value": 12, "weighted_loading": "12", "active_uips": 2, "active_hsd": 0, "jira": 1, "issue_details": []},
               {"name": "Sam Hsu", "weighted_loading_value": 8, "weighted_loading": "8", "active_uips": 1, "jira": 0, "issue_details": []}]
    dashboard._load_test_team_loading = lambda: {"rows": loading}
    dashboard.attach_loading_feedback = lambda rows: rows
    activity = {"sheets": [{"name": "CFE_tasks", "columns": [{"label": value} for value in ["Tasks", "Year", "Owner", "Complete"]],
                              "rows": [{"row": 2, "values": ["Debug roaming", str(year), "Timdaway Lai", "N"]}, {"row": 3, "values": ["Customer report", str(year), "Sam Hsu", "Y"]}]}]}

    class Handler(dashboard.LoadingDashboardHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/loading-v2":
                self._send_json({"rows": loading})
            elif path == "/api/activity":
                self._send_json(activity)
            elif path == "/api/loading-feedback/summary":
                self._send_json({"summary": {}})
            elif path == "/api/yearly-issues":
                from urllib.parse import parse_qs, urlparse
                selected = int(parse_qs(urlparse(self.path).query).get("year", [year])[0])
                self._send_json({"selected_year": selected, "years": [year], "engineers": {"groups": [{"name": "Timdaway Lai", "weighted_loading": 120, "total_issue_count": 99}, {"name": "Sam Hsu", "weighted_loading": 80, "total_issue_count": 100}]}})
            else:
                super().do_GET()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root)))
    print(json.dumps({"port": server.server_port}), flush=True)
    server.serve_forever()
