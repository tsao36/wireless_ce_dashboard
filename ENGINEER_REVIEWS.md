# Engineer Review Workspace

The Engineer Status page supports Excel-backed task/project tracking, milestones,
yearly goals, biweekly reviews, issue drill-down, and update history. Issue counts
and rankings are workload context, not performance ratings. The illustrative
name-generated radar and morale claim have been removed.

## Manager Access

Use HTTPS on the client-facing IIS site. All review APIs require the manager
password and reject cross-origin browser requests. Set `CFE_REVIEW_PASSWORD` in
the server environment or `.env` before restarting the backend. Do not commit the
password or put it in a URL. Enter it directly into the page's **Unlock reviews**
password field; the browser holds it in memory only, not local/session storage.

If the environment variable is absent, the first authentication attempt generates
`.engineer_reviews/access-password` on the server. An administrator can open that
file locally and distribute the password securely to authorized reviewers.
Passwords are never returned through an API. **Lock reviews** clears the password,
forms, and loaded private records from the page. Rotate access by replacing the
configured password or deleting the generated password file while the backend is stopped.

This is a shared review-manager credential, not individual SSO or per-engineer
authorization. Audit records identify the role as `review-manager`. Only give
the password to people authorized to review the entire team. For individual actor
attribution, integrate organizational SSO before wider deployment.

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