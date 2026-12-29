# Engineer Review Workspace

Engineer Status supports a performance overview, weighted issue handling,
peer benchmarks, Excel-backed tasks and projects, milestones, yearly goals,
contributions, shared biweekly reviews, manager follow-ups and an annual summary.
The Performance tab selects the year and specialty or whole-team comparison.
Annual weighted handling follows the existing creation-year issue population.
Current weighted loading is a snapshot. Review snapshots build the loading trend.
Neither measure estimates work completed between meetings.

IPS engagement time starts when all required debug data is available to the
engineer and ends at Jira promotion. The first timestamp is currently missing,
so the page reports this measure as unavailable and never substitutes IPS creation.

## Manager Access

Use HTTPS on the client-facing IIS site. Review APIs require manager or personal
engineer access and reject cross-origin browser requests. Set `CFE_REVIEW_PASSWORD` in
the server environment or `.env` before restarting the backend. Do not commit the
password or put it in a URL. Enter it directly into the page's **Unlock reviews**
password field; the browser holds it in memory only, not local/session storage.

The requested initial manager password is `123`. The local `.env` sets this value.
If the environment variable is absent, the first authentication attempt creates
`.engineer_reviews/access-password` with `123` only if that file does not exist.
An existing password file is preserved.
Passwords are never returned through an API. **Lock reviews** clears the password,
forms, and loaded private records from the page. Rotate access by replacing the
configured password or deleting the generated password file while the backend is stopped.

Manager access uses a shared credential. Managers can select **Set engineer access**
to provision a personal password for the selected engineer. Personal passwords
are stored as salted PBKDF2 hashes. Select **Selected engineer** in the unlock
dialog to use personal access. This allows updates to their own tasks, goals,
contributions and engineer follow-ups, and reading their shared review history.
They cannot save final reviews, change manager actions, provision access or read
private manager observations. Switching to another engineer clears personal access.
Engineers can save a preparation with their self-assessment, accomplishments,
blockers and development needs. The manager sees that preparation during the meeting.
This implementation uses personal passwords rather than organizational SSO.

Restrict the `.engineer_reviews` directory with Windows ACLs to the dashboard
service account and approved administrators. It contains private notes, a SQLite
database, the generated password, and source-workbook backups. It is ignored by Git
and blocked by both the Python static handler and IIS. Do not publish backups
through another file server. Files are not encrypted at rest by the application.

## Excel Write-Back

`CFE_ACTIVITY_WORKBOOK_FILE` must point to the real, writable `.xlsx` or `.xlsm`
workbook, including an authenticated UNC share. Existing workbook credentials
remain configured with `CFE_ACTIVITY_WORKBOOK_USER` and
`CFE_ACTIVITY_WORKBOOK_PASSWORD`. The dashboard service account needs create,
replace, and delete permissions in the workbook's directory for safe saves.

SharePoint/download fallback is read-only. The app deliberately refuses to
write a local downloaded cache: this would not update the remote source. Direct
Microsoft Graph workbook editing is not implemented. To write a SharePoint-backed
workbook, configure a synchronized writable source path and verify synchronization
at the deployment before enabling edits. OneDrive synchronization does not provide
cross-device transaction locking; avoid concurrent editing from other devices.

Task sheets require a title column (`Tasks`, `Task`, `Task / Project`, `Project`,
or `Title`) and an owner column (`Owner`, `Engineer`, `Assignee`, or
`Technical Owner`). An existing `Year` column limits tasks to the current year.
New tasks go to `CFE_tasks`. Existing source rows and unrelated sheets are retained.

On task saves, the app writes the source title, owner, year, priority, and
`Complete` (`Y` for Done, `N` otherwise), and appends tracking columns as needed:

- `CE Task ID`, `CE Status`, `CE Type`, `CE Due Date`, `CE Updated At`
- `CE Next Action`, `CE Blocker`, `CE Milestones`, `CE Goal ID`, `CE Evidence`
- `CE Completed At`, `CE Original Due`, `CE Scope`

Completion dates are recorded on transitions to Done. Existing completed tasks
without a completion date retain unknown dates. Reopening clears the completion
date. The original due date is retained when the current due date changes.
On-time delivery reports only tasks with both dates and displays sample coverage.
Unfinished work from earlier years remains available after January rollover.

Milestones are JSON stored in a cell. Progress is completed milestones / total
milestones, not a guessed percentage. Blocked tasks require a blocker description.
Imported rows receive a persisted `CE Task ID` on their first task save. Before
that, their temporary identity includes the source row. Save commitment tasks
once before their first review if workbook rows may be rearranged in Excel.
Existing year labels such as `2026 H2` are preserved when editing a task.
Task evidence and blockers are visible to everyone who can read the workbook;
put private performance discussions in the protected 1:1 form instead.

Each save checks a whole-workbook SHA-256 revision, acquires an exclusive sidecar
lock, creates a backup, preserves formulas by loading without `data_only`, writes
a temporary workbook, checks the source again, and atomically replaces it. Text
cells are written as strings to prevent spreadsheet formula injection. The hidden
`_CE_Audit` worksheet records task before/after values in the same workbook save.
Hidden audit sheets are an organizational convenience, not a security boundary.

Excel-held file locks, stale revisions, unavailable shares, unsupported interactive
features, and formula-cell replacement are reported rather than silently ignored.
Openpyxl does not preserve every Excel feature. Slicers, ActiveX and signed files
are blocked; validate a copy of any feature-rich workbook before production use.
Keep the workbook closed in desktop Excel while saving through the dashboard.

## Reviews and Goals

Yearly goals have a measure, target, current result, target date, status, and
evidence. Task/project records can link to these goals. Goals use version checks.

A saved 1:1 contains the review and next-review dates, accomplishments, discussion,
support needed, decisions, evidence, linked task commitments, and snapshots of
tasks, goals, and workload. Saved reviews are immutable; create a follow-up review
to correct or add context. Previous commitments show their current Excel status.
Issue Loading compares the current issue count to the latest saved review and
provides drill-down from the existing loading data.

The 1:1 tab includes the 30-minute agenda, task and milestone changes since the
latest dated review, previous commitments and follow-ups with owners and due dates.
The manager saves shared check-in, self-assessment and development notes alongside
private observations. Contributions record date, category, impact and evidence.
The Year Review tab assembles the selected year's metrics, goals, contributions
and quarterly meeting evidence and downloads them as text. No overall rating is
generated automatically. Task benchmarks include workbook owners with task data.
Personal views hide benchmark names and use the workbook team for task comparison.

Private review and goal records are stored in
`.engineer_reviews/reviews.sqlite3`, not in the shared workbook. Back up this
directory securely along with the source workbook. Review drafts remain in browser
memory while switching engineers and disappear when the page is closed or locked.

## Recovery and Verification

On a 409 conflict, keep the open form's contents, reload the workbook state, and
reconcile with the other editor before saving again. Do not repeatedly submit a
stale revision. Permission/lock failures require closing desktop Excel or fixing
the service account's share permissions.

If a process crashes during a save, an administrator must confirm no dashboard
writer is running before removing the source directory's
`.<workbook name>.ce-write.lock` sidecar. Never remove an active lock.

To restore a workbook, stop dashboard writers, close Excel, save the current file
for investigation, and restore the chosen checksum-named backup from
`.engineer_reviews/backups`. Restart and reload all open review pages afterward.

Run the focused temporary-workbook and authenticated HTTP tests with:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_engineer_reviews.py
```

Restart the existing supervised backend using the repository deployment procedure
before using the new APIs. Refresh open tabs after deployment. Never use a
production workbook for automated UI write tests.
