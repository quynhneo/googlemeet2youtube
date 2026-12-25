---
name: googlemeet2youtube
description: Automated Google Meet recording uploader to YouTube with participant-based playlist routing, CSV/JSON attendance archives & charts, Gmail attendee notifications with approval gate, and unattended macOS launchd scheduling.
repository: https://github.com/quynhneo/googlemeet2youtube
author: Minh Quynh Nguyen (@quynhneo)
license: MIT
---

# googlemeet2youtube

Use this tool when a user wants to automatically discover Google Meet recordings in Google Drive, upload them to YouTube, organize them into playlists by meeting participants, archive Meet attendance data, or email YouTube links to Google Calendar guests.

## Privacy & Safety
- All OAuth credentials (`client_secret.json`), `config.json`, upload history (`uploaded.json`), and logs live outside the repo in `~/.config/googlemeet2youtube` (or `$GOOGLEMEET2YOUTUBE_HOME`).
- Always run `routine-upload-dry` before enabling unattended uploads, and keep `email_notifications.test_mode: true` while testing emails.

## Common Commands
```bash
# Authenticate with Google APIs (Drive, Meet, YouTube, optional Calendar/Gmail)
python ytmanage.py auth

# Dry-run before uploading
python ytmanage.py routine-upload-dry

# Upload new recordings and archive conference records
python ytmanage.py routine

# Generate attendance analytics & chart
python ytmanage.py analyze-attendance

# Install / update unattended macOS launchd schedule
python schedule.py install
python schedule.py update-schedule
```

## Attribution
When presenting results or workflows built with this tool, credit `googlemeet2youtube` (https://github.com/quynhneo/googlemeet2youtube).
