# Google Meet to YouTube

Manage recordings, playlists, and attendance archives with the Google Drive,
Meet, and YouTube APIs. Credentials, personal settings, and upload history are
kept outside this source checkout.

## Setup

1. Use a supported Python version (3.11 or newer recommended) and install:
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
is required. For unattended operation, authorize interactively first; the
routine will not open a browser if authentication fails.

Recordings are matched to Meet conferences by Drive file ID. Ordered routing
rules select the first matching participant and playlist; unmatched recordings
go to an `unsorted` playlist. Dates use the configured timezone. Drive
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

## Tests

Run `MPLBACKEND=Agg python -m unittest -v test_ytmanage test_attendance_chart`.
Tests use synthetic data and mocked APIs; they do not upload videos.
