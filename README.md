# Wireless CE Team Dashboard

An independent Wireless CE team loading dashboard and offload management system for IPS customer cases and issue tracking.

---

## 📁 Project Structure

```
wireless_ce_dashboard/
├── .env                                       # Local environment variables & secrets
├── .gitignore                                 # Git ignore rules
├── requirements.txt                           # Python dependencies
├── README.md                                  # Project documentation
│
├── offload_reporter_issues.py                 # Core offload automation logic & email dispatcher
├── watch_offload_csv_notify.py                # CSV watcher sentinel for offload log changes
├── db_health_notify.py                        # Database health sentinel updater
├── Wireless_bug_dashboard.py                  # Postgres database connector shim (DbConnector)
├── Meeting_agenda_OneNote.py                  # Microsoft Graph token & mail delivery client
├── issue_category_model.py                    # ML issue classifier and row weight analyzer
│
├── recipients.json                            # Default email recipients mapping
├── issue_category_weights.json                # Weight configuration map for categories
├── offload_reassignment_history.json          # Historical record of case reassignments
├── _tmp_offload_history_empty.json            # Template for resetting history
├── offload_mechanism_rules.md                 # Rule specifications for offload logic
├── offload_mechanism_one_pager.md             # One-page executive summary
│
├── APIs/
│   └── Sherlock.py                            # Database configuration loader
├── models/
│   └── issue_category_model.joblib            # Pre-trained ML category classifier model
└── logs/                                      # Execution logs directory
```

---

## 🚀 Quick Start

### 1. Environment Setup
Ensure Python 3.10+ (or Python 3.14) is installed. You can set up a local virtual environment:

```cmd
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure Credentials (.env)
Ensure `.env` contains valid DB and Graph API credentials:
- `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASS`
- `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `GRAPH_SENDER_UPN`

### Deploy Dashboard Changes
Engineer task write-back, manager access, private 1:1 records, and backup recovery are documented in [ENGINEER_REVIEWS.md](ENGINEER_REVIEWS.md).

Run [Launch-WirelessCEDashboard.ps1](Launch-WirelessCEDashboard.ps1) from an administrator PowerShell window to restart the running backend with the latest code before opening the dashboard. If the backend is stopped, the launcher starts it and waits for a healthy response.

After changing Python backend code, run the following from an administrator PowerShell window on the dashboard server:

```powershell
& 'C:\Wireless_CFE_App\wireless_ce_dashboard\Deploy-Dashboard.ps1'
```

The command restarts the existing supervised backend and checks that the shared dashboard responds on its configured local port. It does not start a second server. Run it with `-CheckOnly` to check availability without restarting. The existing supervisor must already be configured to restart the backend; failures are reported rather than starting a competing process. Refresh open browser tabs after deployment.

The Jira Cloud base URL defaults to `https://jira.idoc.intel.com`. For example, the issue `WIFI-335395` opens at `https://jira.idoc.intel.com/browse/WIFI-335395`. Set `JIRA_CLOUD_SERVER` to override the base URL; use only the host/base path, without `/browse/<issue-key>`. The retired Data Center host is not used. Existing connector credentials are still read from `JIRA_USER` and `JIRA_PASSWORD`. Confirm the required Cloud authentication procedure with the internal Jira automation runbook before configuring those credentials.

### Case Reader Categories
Current Team Loading and Yearly Issues use the category model and human reviews for IPS and Jira weighting. Team Loading shows the separate Case Reader result beside each active issue. The Yearly Issues comparison section can filter disagreements, matches, and unavailable results. Both views show available reader reasoning and evidence without changing the loading category or weight. HSDs remain uncategorized with a fixed weight of one.

Case Reader runs asynchronously when `CASE_READER_ENABLED=1` and sends available issue text and comments to the configured service. The standard dashboard batch sets this flag by default. Existing unrefined Microsoft decisions can be reused; decisions refined by another model are recalculated. Historical backfills may take time. Attachment metadata and image descriptions are not collected.

### Field Issue Offload History
The Field Issues page provides a monthly, searchable history of emailed offload recommendations from both the page and the scheduled offload process. The server maintains `field_issue_offload_history.json` as operational data; do not commit it. The dashboard checks the current issue owner every 10 minutes and when the history is opened or refreshed, recording when assignment to the recommended engineer was first observed, not when it actually happened. Scheduled recommendations use the timestamp recorded immediately after sending; older page requests without a recorded send time show it as unavailable.

### 3. Category Review Reminder Email (SMTP)
`category_review_reminder.py` emails each engineer their current-year IPS issues that still need a category review, with a link to `category_prediction.html?reviewer=<name>`. SMTP settings are read from `.env` in the project root, so no credentials are needed on the command line, in Task Scheduler, or in deployment scripts.

> **`.env` contains real credentials and must never be committed to Git.** It is listed in `.gitignore` and hidden from IIS in `web.config`. Only `.env.example` (placeholder values) is tracked.

**Set up on the server:**
1. Copy `.env.example` to `.env` in the project root (or add the SMTP lines below to the existing `.env`) and fill in the relay details from IT:
   ```dotenv
   SMTP_HOST=smtp.example.com
   SMTP_PORT=587
   SMTP_USER=your-account@example.com
   SMTP_PASSWORD=replace-with-secret
   SMTP_FROM=your-account@example.com
   ```
   `SMTP_PASS` remains supported as a backwards-compatible alias when `SMTP_PASSWORD` is not set.

   | Setting | Required | Notes |
   |---|---|---|
   | `SMTP_HOST` | Yes | SMTP relay host name. |
   | `SMTP_PORT` | No | Defaults to `587`. |
   | `SMTP_USER` / `SMTP_PASSWORD` | Together or not at all | Set both for an authenticated relay, or leave both empty for an unauthenticated internal relay. `SMTP_PASS` is accepted as an alias. |
   | `SMTP_FROM` | Yes | Sender address the relay allows this account to send as. |
   | `SMTP_SECURITY` | No | `starttls` (default), `ssl` (default for port 465), or `none` (unauthenticated internal relay only; not allowed with a login). TLS always verifies the server certificate. |
   | `CATEGORY_REMINDER_CC`, `CATEGORY_PREDICTION_URL` | No | Comma-separated CC list; page link used in the emails. |
2. Restrict `.env` so only the account that runs the scheduled task (and administrators) can read it.

**Precedence:** saved `.env` values are authoritative, including intentionally blank `SMTP_USER`, `SMTP_PASSWORD`, and `SMTP_PASS`. Stale process or terminal `SMTP_*` variables are ignored unless a caller explicitly passes `allow_environment_override=True`. This prevents an old interactive shell or scheduled-task environment from replacing updated credentials. Keep `SMTP_*` unset in Task Scheduler and system services as a defense in depth.

**Loading-quality notification:** `send_notification.py` accepts the JSON payload documented in the monitoring request, renders one Outlook-oriented inline-styled issue card per array entry with Jinja2, and sends the result through `smtp_mailer.py`. A payload with no issues (or `items_count: 0`) is a successful no-op and does not connect to SMTP. The loading-quality monitor calls the same builder automatically for anomaly emails.

```cmd
python -m pip install -r requirements.txt
python send_notification.py --payload cache\notification_payload.json --dry-run --output-html cache\notification_preview.html
python send_notification.py --payload cache\notification_payload.json --to you@example.com
```

**Deploy / restart:** the reminder runs as a separate process each time, so editing `.env` takes effect on the next run; no service restart is needed. `run_category_review_reminder.bat` changes to the project folder before starting Python, so `.env` is always found. Register it in Task Scheduler with *Start in* set to the project folder (for example weekly on Monday morning). Logs go to `logs\category_review_reminder_*.log`; the password is never logged.

**Test without emailing the team:**
```cmd
python smtp_mailer.py --check
python smtp_mailer.py --send-test you@example.com
run_category_review_reminder.bat --dry-run
run_category_review_reminder.bat --engineer "Brenton Wu" --to-override you@example.com
```
`--check` connects, verifies the TLS certificate, logs in and confirms the sender without sending anything; `--send-test` sends one plain test email. `--dry-run` prints the reminders without connecting to SMTP, and `--to-override` sends one real reminder only to your own address; check the log for `Sent 1 of 1 reminder(s)`.

All SMTP handling lives in `smtp_mailer.py`, which depends only on `python-dotenv`. To add email to another Python project, copy it next to that project's `.env`.

Unit tests (no network, no real email): `python -m unittest tests.test_category_review_reminder`.

### 2027 PRIZE Album Notifications
`prize_album_monitor.py` checks the shared Google Photos album every 10 minutes from the running dashboard process. It records the current photos as a baseline on first run, then sends one SMTP email to the `to` and `cc` addresses in `recipients.json` whenever new photo IDs appear. Removed photos do not trigger alerts, and all previously seen IDs remain recorded.

Optional `.env` settings are `PRIZE_MONITOR_ENABLED=1`, `PRIZE_ALBUM_URL`, and `PRIZE_PAGE_URL`. SMTP uses the same `SMTP_*` configuration above. State is stored in `cache/prize_album_state.json`, which is not part of the Git history.

Validate access without sending email:
```cmd
python prize_album_monitor.py --dry-run
python smtp_mailer.py --check
python -m unittest tests.test_prize_album_monitor
```

After changing the monitor code or `.env`, restart the dashboard backend so the periodic process reloads the configuration.

---

## 🏃 Running the Automation

### Daily Summary Execution
Run `run_offload_loading_summary_daily.bat` to analyze workload and generate daily reports:
```cmd
run_offload_loading_summary_daily.bat
```

The summary email contains separate colorful Wi-Fi and BT weighted-loading bar charts and highlights the most-loaded engineer in each group. To schedule it for the full team at 08:00 each day under the current interactive Windows account:

```powershell
powershell -ExecutionPolicy Bypass -File Register-DailyLoadingSummaryTask.ps1
```

Use `-Time "09:30"` to select another local time. The first delegated Graph run may require Microsoft sign-in so the cached token can send subsequent scheduled messages.

### Offload Reporter & Reassignment Engine
Run `run_offload_reporter_issues.bat` directly or with options:
```cmd
run_offload_reporter_issues.bat --send-email
```

### Loading Dashboard Backend (IIS API proxy target)
The IIS site proxies `/api/*` to a local `loading_dashboard.py` server on port 8010
(see `web.config`). This backend does not start on its own — run `run_loading_dashboard.bat`
to launch it (it loops and restarts the server if it crashes). To make it survive a
server reboot, register it as a startup Scheduled Task once (elevated PowerShell):
```powershell
powershell -ExecutionPolicy Bypass -File Register-DashboardStartupTask.ps1
```
This creates a "Wireless CE Dashboard Backend" task that runs `run_loading_dashboard.bat`
at every system boot under SYSTEM.

Note: IIS site bindings (physical path, host headers, certificate) are configured directly
in IIS, not via this repo — if the project folder is ever moved or renamed, the IIS site's
physical path must be updated to match, or the site will fail with a 500.19 error.


### Batch Runners & Schedulers
- `run_offload_reporter_issues_send_email_scheduler.bat`: Windows Task Scheduler wrapper with network/VPN reachability checks.
- `run_offload_csv_watcher.bat`: Local watcher for real-time offload CSV updates.

## Team Activity Dashboard
Run `loading_dashboard.py` from the project root to serve the dashboard and its local APIs:

```cmd
python loading_dashboard.py --host 127.0.0.1 --port 8010
```

The activity view reads `CFE work overview.xlsx` from the project root. Replace that local workbook with the latest SharePoint copy, then select **Refresh workbook** in the page. The view includes current-year data and unversioned operating/reference sheets; worksheets explicitly labeled for other years remain in Excel. Formula results use the values saved by Excel.

In Field Issues, select **Submit IPS for offload** and enter any active IPS number from `ips_jira_bugs_v2`, or open an engineer's issue list and select **Request offload**. The server immediately recalculates weighted loading, selects the lowest-loaded eligible Wi-Fi engineer other than the current engineer, and emails that person with Jonathan copied. The recipient must assign the IPS to themselves; this does not change IPS ownership. Requests are recorded separately from the scheduled offload history in `cache/field_issue_offload.sqlite3` and cannot be submitted twice. A rejected email can be retried; if delivery is uncertain, contact Jonathan before retrying. SMTP uses the existing server `.env` settings and engineer addresses in `recipients.json`. Restart the dashboard after deployment.

To refresh the team-loading snapshot without sending notifications or changing offload history, run `python offload_reporter_issues.py --snapshot-only`. Each run also appends the engineer issue lists to `issue history/YYYY-Www.json` for the corresponding ISO week; the loading page uses the latest snapshot when a member name is opened.

Loading counts, issue details, and category weights use the same current-calendar-year and open-status eligibility rules. An IPS-only row cannot make a linked Jira active when another database record for that Jira is Closed, Verify, or Implemented. Eligible issues are selected by these rules, not by truncating an all-years issue list to match the count.

Read-only PostgreSQL regression tests use in-query fixtures without changing database records. In PowerShell, run `$env:RUN_LOADING_DB_TESTS='1'; python -m unittest discover -s tests -p test_loading_eligibility.py` with the project environment and database connectivity available.

While the dashboard server is running, it starts a snapshot-only refresh at startup and every 10 minutes, even with no browser open. Automatic refreshes share the manual batch lock and skip a tick if a batch is still running. Output is appended to `logs/loading_auto_refresh.log`; launch failures are retried on the next tick. This reads the database without updating it, sending notifications, or changing offload history. Existing browser tabs still need a page refresh to display the newly saved snapshot. Restart the server after upgrading to enable the timer; no separate Scheduled Task is required for the refresh loop.

Loading snapshots are audited by `loading_quality_monitor.py` every two days by default (`LOADING_QUALITY_INTERVAL_DAYS=2`). The deterministic checks reconcile displayed weighted load and active issue counts against issue details, then flag stale snapshots, missing or identifier-only/tag-only titles, test/placeholder language, issues older than `LOADING_QUALITY_OLD_ISSUE_DAYS` (default 30), invalid weights, missing identifiers, and issues assigned to more than one loading row. The latest report is written to `cache/loading_quality_latest.json`; audit failures are non-fatal and never change loading counts or offload decisions.

Optional AI review is disabled by default. After approving the processing of issue metadata by the configured internal model, set `LOADING_QUALITY_AI_ENABLED=1`; `GNAI_TOKEN`, `GNAI_URL`, and `GNAI_MODEL` provide the existing model configuration. AI recommends `retain`, `investigate`, `remove`, or `reweight` for suspicious candidates, with a confidence and evidence-based reason. Age alone is treated as a review signal, not proof that an issue should be removed.

Set `LOADING_QUALITY_EMAIL_ALERTS=1` to send a scoped email to every affected engineer, with `LOADING_QUALITY_SUPERVISOR_EMAIL` included on each message. The default supervisor is `jonathan.tsao@intel.com`. Alerts send only when the deterministic finding set changes; unrelated database refreshes do not cause repeat emails. SMTP uses the same settings as the category review reminder.

New aged-issue and matching-title notifications include a **Respond** link to `loading_feedback.html`. Set `LOADING_QUALITY_DASHBOARD_URL` to the engineer-accessible dashboard base URL (default `https://wireless-ce-dashboard.intel.com/`). Restart the dashboard backend after deploying the response API. Existing emails cannot be changed; a new notification is required. Do not send live invitations until the form and API are deployed on the same host and share the same private storage with the notification process.

Invitations and responses are stored as individual, atomically written JSON records under `.loading_feedback/invitations/` and `.loading_feedback/responses/`. These directories are blocked from static access and excluded from Git. Back them up privately and preserve them during deployment. Links expire after 90 days and act as bearer credentials: anyone receiving a forwarded link can respond; this is not authenticated engineer identity. Merely opening a link does not save a response. Each explicit submission adds a response record containing original findings, the selected reason, optional comment, server timestamp, suggested management action, and `pending_review` follow-up status. It does not automatically close an issue, suppress alerts, change loading, or assign a management task. The manager must review these records; there is not yet a management response dashboard. Count mismatches are emailed separately to the data owner, `jonathan.tsao@intel.com`.

The dashboard backend reads active issue data from `ips_jira_bugs_v2`, refreshes snapshot data every 10 minutes, and runs quality monitoring only when the two-day interval is due. On a machine that does not run the backend, register the standalone task from an elevated PowerShell; it runs at 8:00 AM every two days by default:

```powershell
powershell -ExecutionPolicy Bypass -File Register-LoadingQualityMonitorTask.ps1
```

Run a one-time check with:

```cmd
python loading_quality_monitor.py --no-email
```

A return code of `0` means no findings and `2` means the report contains warnings or errors. Use `--force-email` to send the current findings immediately, `--email you@example.com` to override all recipients for testing, or `--no-email` to prevent delivery.

The source workbook is excluded from Git because it contains internal team data. The Python API binds to loopback for the IIS reverse-proxy setup in `web.config`; the IIS site itself must remain restricted to the intended internal network because the dashboard does not require individual sign-in.

---

## 🚚 Moving / Deploying to Another Location
This folder is fully **self-contained**. To move it to another machine or folder:
1. Copy the entire `wireless_ce_dashboard` folder to the target location.
2. Ensure `.env` is present in the root of the folder.
3. Run `python -m venv .venv` and `pip install -r requirements.txt` on the target machine (or rely on system `python`/`py`).
4. Execute any `.bat` script directly from the new location.
