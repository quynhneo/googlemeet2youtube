# Google Meet to YouTube (`googlemeet2youtube`)

[![Tests](https://github.com/quynhneo/googlemeet2youtube/actions/workflows/tests.yml/badge.svg)](https://github.com/quynhneo/googlemeet2youtube/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![macOS launchd](https://img.shields.io/badge/scheduler-macOS%20launchd-lightgrey.svg)](#macos-schedule)

Automatically **upload Google Meet recordings from Google Drive to YouTube**, route videos into playlists by meeting participants, archive Meet attendance history & charts, and optionally email YouTube links to Google Calendar attendees—with unattended macOS `launchd` scheduling and approval workflows.

```text
Google Drive (Meet Recordings) ─► Google Meet API (Participants) ─► YouTube Upload & Playlist Routing ─► Gmail Attendee Notification
```

## Key Features

- **Automated Recording Upload:** Discovers new Google Meet recordings in Google Drive and uploads them to YouTube (`private`, `unlisted`, or `public`) with duplicate-upload protection.
- **Smart Playlist Routing:** Matches recordings to Meet conferences and routes videos into YouTube playlists based on ordered participant rules.
- **Attendance Archiving & Analytics:** Exports conference and participant-session snapshots (CSV + JSON) and generates attendance charts.
- **Email Notifications with Approval Gate:** Emails YouTube links (Bcc) to Google Calendar event guests, with `test_mode` and an optional `YES`-reply approver gate via Gmail.
- **Unattended macOS Scheduler:** Built-in `launchd` installer supporting daily, weekly, and monthly schedules, idle-sleep prevention, and safe failure-pause recovery.
- **Privacy First:** Credentials, personal settings, logs, and upload history live outside the source checkout (`~/.config/googlemeet2youtube`).

> The `v1.0` Git tag identifies the project version before the `launchd` scheduler was added.

## Setup

1. Use a supported Python version (3.13 is tested; 3.11 or newer recommended) and install:
   `python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt`.
2. Create a Google Cloud project, enable the Drive API, YouTube Data API v3,
   and Google Meet REST API, and create a Desktop OAuth client. For one-account
   use, Google's Personal mode is an option.
3. Create `~/.config/googlemeet2youtube` with private permissions. Place the
   downloaded OAuth client there as `client_secret.json`.
4. Copy `config.example.json` into that directory as `config.json`. Set your
   timezone, archive folder, minimum attendees, routing rules and excluded participant names.
   Replace the example playlist ID, or use an empty `routing_rules` list.
5. Run `python ytmanage.py auth` and authorize your account in the browser.

Set `GOOGLEMEET2YOUTUBE_HOME` to use a different private directory. Keep its
configuration, credentials, token and `uploaded.json` private and backed up.
When migrating an existing installation, copy its upload log to this directory:
losing it can cause duplicate uploads. A new installation must explicitly create
`uploaded.json` containing `{"uploads": {}}` before using `routine-upload`;
an empty history can cause all matching recordings to be uploaded.
The attendance chart is also saved in this private directory.

## Commands

```bash
python ytmanage.py routine-upload-dry
python ytmanage.py routine-upload --privacy private
python ytmanage.py archive-records
python ytmanage.py routine
python ytmanage.py analyze-attendance
python ytmanage.py recordings
python ytmanage.py batch-upload --start-date 2024-01-01 --end-date 2024-01-31
python ytmanage.py playlist list
```

Batch uploads are dry runs unless `--confirm` is supplied. The full `routine`
uploads recordings and archives conference records; it does not generate an
attendance chart. Review the dry run before enabling it. An external scheduler
is required on platforms other than macOS. For unattended operation, authorize
interactively first; the routine will not open a browser if authentication fails.

## macOS schedule

Add any combination of daily, weekly, or monthly entries to `schedules` in the
private `config.json`, using 24-hour times in the Mac's local timezone:

```json
"schedules": [
  {"frequency": "daily", "time": "08:30"},
  {"frequency": "weekly", "weekday": "tuesday", "time": "02:00"},
  {"frequency": "weekly", "weekday": "friday", "time": "02:00"},
  {"frequency": "monthly", "day": 31, "time": "10:00"}
]
```

Weekly weekdays are lowercase English names; monthly days range from 1 to 31.
When a month has fewer days, the job runs on its last day. If `schedules` is
absent, the original Friday 2:00 a.m. schedule remains the default.

Run `python schedule.py install` once from the configured environment. After
editing an installed schedule, run `python schedule.py update-schedule` to
validate and activate it; the command preserves private backups of the old
agent and state. It refuses to change a job that is running, failed, or due.
The first occurrence is the next configured time after installation or update.
The agent also checks at login and every 15 minutes: multiple missed
occurrences are coalesced into one run after login. A sleeping Mac wakes only
when the user or system wakes it; the agent does not turn on the computer. The
user must be logged in, and the computer must be online.

The job runs a read-only readiness check followed by `routine`, not attendance
analysis. It prevents idle sleep while running and writes private logs under
`~/.config/googlemeet2youtube/logs` (or the configured private directory).
If readiness fails, it retries at the next check. If the routine fails or is
interrupted, automatic retries pause to avoid a duplicate video upload. Inspect
YouTube, the upload log, and the error log before running
`python schedule.py reset-failed`; the next check will then retry. If the upload
lock remains after an interruption, remove it only after confirming no upload
process is running. Notifications may need to be allowed in macOS settings.

To check the loaded agent, run
`launchctl print gui/$(id -u)/com.googlemeet2youtube.routine`. If the project or
Python environment moves, its launch agent paths must be updated. To change only
the Python environment, install dependencies in the new environment, then run
`/path/to/new/python schedule.py update-runtime`. This preserves the saved
schedule, keeps a private backup of the old agent, and refuses to change a job
that is running or due. It does not update paths if the project itself moved.

Recordings are matched to Meet conferences by Drive file ID. Ordered routing
rules match the Meet participant display name (`attendee`), use optional
`title_name` in the video title, and select the target playlist; unmatched
recordings go to an `unsorted` playlist. Dates use the configured timezone. Drive
discovery searches for video filenames containing `Recording`.

The archive command creates a CSV and a JSON snapshot containing conference,
participant, and participant-session data. CSV dates use the configured
timezone; older archives with the previous date header remain readable. The
analysis groups qualifying conferences by date and excludes conferences below
the configured minimum number of distinct named attendees (default: four).

YouTube may restrict uploads from unaudited API projects to private visibility.
Recordings are held in memory during transfer. If an upload succeeds but its
response or local log write fails, check YouTube before retrying. Do not delete
a stale upload lock until confirming no upload process is running.

## Email notifications

After uploading new recordings, the routine can email YouTube links to the
guests of the matching Google Calendar event, combining multiple recordings from
the same calendar event into one message. The event is found by the Meet
meeting code within `event_window_hours` of the recording start, on the
authorized account's primary calendar. Declined guests are included; the
organizer, rooms, `excluded_recipients`, and any `exclude_emails` on the matched
routing rule are excluded. Recipients are sent as Bcc. Add to the private
`config.json`:

```json
"email_notifications": {
  "enabled": true,
  "test_mode": true,
  "test_recipients": ["you@example.com"],
  "excluded_recipients": ["skip@example.com"],
  "event_window_hours": 6
}
```

The optional `subject` and `body` settings are templates that may use the
`{day}`, `{month}` and `{year}` placeholders (default subject: `Meeting recording
{year}/{month}/{day}`). The email body is the `body` text, then each recording
title and link; when multiple recordings belong to the same event, each heading
is prefixed with `part_label` (default: `Part {part}`).

The date is the meeting date in the configured timezone. While `test_mode` is
true (the default), only `test_recipients` receive the
email, with a `[TEST]` note listing who would have received it. Set it to
`false` to email the real attendees. Set `require_approval` to `true` and
configure `approver_email` to send a preview draft (including excluded emails
and the Bcc recipient list) to the approver first; replying `YES` sends the
frozen email on the next check (`check-email-approvals`, also polled every 15
minutes by the macOS scheduler), while any other reply cancels it. Unanswered
approval requests expire after `approval_expiry_hours` (default: `168`, one
week) without sending. Each meeting
batch is emailed once; a failed send never fails the upload and is retried on
the next routine run. Enable the Google Calendar and Gmail APIs in the Cloud
project, add the `calendar.readonly`, `gmail.send`, and `gmail.readonly` scopes
to the consent screen, then run `python ytmanage.py auth` again to grant them.

## Tests

Run `MPLBACKEND=Agg python -m unittest -v test_ytmanage test_attendance_chart test_schedule`.
Tests use synthetic data and mocked APIs; they do not upload videos.
GitHub Actions runs these tests on Python 3.13 without private configuration.

On macOS, `RUN_LAUNCHD_TESTS=1 python -m unittest -v test_launchd_integration`
also exercises temporary launchd jobs with simulated time and fake routine
commands. It does not reboot the computer or upload videos.
