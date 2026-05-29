# Georgetown GMS Student Job Monitor
Problem: Georgetown's GMS student job portal requires manual checking, leading to missed opportunities for high-demand positions.

This script automates the monitoring of student job postings within the Georgetown GMS (Workday) portal.

Key Features:
Session Persistence: Supports manual initial login (NetID + Duo) to save session states, enabling subsequent automated runs.

Automated Scraper: Periodically fetches job listings in the background.

Delta Notifications: Compares current listings with historical data and only triggers notifications for new postings.

Flexible Reporting: Supports both Gmail alerts and structured Markdown reports.

## 0. Quick Start
To get started, you can either clone this repository using Git or download the source code as a ZIP file from the "Code" button above.

## 1. Installation

```bash
cd [downloaded file location]
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

## 2. Email Environment Configuration
Run:
```bash
export GMS_GMAIL_USER='your personal email'
export GMS_GMAIL_APP_PASSWORD='app password'
export GMS_NOTIFY_TO='your personal email'
```

## 3. Log in (first time or expired)

```bash
python gms_job_monitor.py login --base-url 'Your GMS Homepage URL'
```

Running this will launch a visible browser window:

Manually enter your NetID.

Complete the Duo 2FA authentication.

Stay on the logged-in page for a few seconds; the script will automatically save the session to `state/workday_storage_state.json`

## 4. Automated Monitor Mode

```bash
python gms_job_monitor.py run --base-url 'Your GMS Homepage URL' --notify both
```

`--notify` options：
- `none`
- `email`
- `md`
- `both`

The output (Email/Markdown) includes structured fields:
JRID (e.g., JR25062)
Job Title
Posting Date

Note: The script automatically deduplicates postings by JRID to prevent redundant notifications.
## 5. Output Files

`state/` directory：
- `workday_storage_state.json`：Saved browser session/cookies
- `job_titles_history.json`：Historical log of tracked job IDs.
- `new_jobs_report.md`：the latest report of new job findings
- `latest_scan_results.json`：latest scan results for GUI display
- `monitor.log`：Runtime logs and error diagnostic information.

## 6. GUI App

Run:

```bash
cd path/to/gms_job_monitor
./.venv/bin/python gms_gui_app.py
```

Or double-click:

- `open_gui.command`

Features:
- Login status
- `Only Login / Only Scan / Login + Scan / View Recent Logs`
- Scan results table
- `Job Description` toggle panel
## 7. Scheduled Execution (macOS cron Example)

To run the monitor daily at 5:00 PM (Local Time):

```cron
0 17 * * * cd /path/to/gms_job_monitor && ./.venv/bin/python gms_job_monitor.py run --base-url 'Your GMS Homepage URL' --notify email >> state/cron.log 2>&1
```

## 8. Important Notes
Authentication: Since Duo requires manual interaction, this script utilizes a "Manual Login + Session Reuse" strategy.

Session Maintenance: If the session expires, the automated run will log a failure. Simply re-run the login mode to refresh the session.

Selectors: Workday's UI structure is subject to change. If the logs indicate elements cannot be found, CSS/XPath selectors in the script may need minor adjustments.
