#!/usr/bin/env python3
"""Upload Google Meet recordings from Drive to YouTube and manage playlists."""
from __future__ import annotations

import argparse
import base64
import csv
import html
import io
import itertools
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from collections import defaultdict

import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Rectangle

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaIoBaseUpload, MediaInMemoryUpload

from auth import (UPLOADED_LOG, calendar_service, drive_service, get_credentials, gmail_service,
                  meet_service, youtube_service)
from settings import CONFIG_FILE, DATA_DIR, load_settings

SETTINGS = load_settings()
DISPLAY_TIMEZONE = ZoneInfo(SETTINGS["timezone"] if SETTINGS else "UTC")
ROUTING_RULES = SETTINGS["routing_rules"] if SETTINGS else []
EXCLUDED_PARTICIPANTS = set(SETTINGS["excluded_participants"]) if SETTINGS else set()
PLAYLIST_NAMES = {rule["playlist_name"]: rule["playlist_id"] for rule in ROUTING_RULES}
PLAYLIST_NAMES["unsorted"] = None
ATTENDANCE_FOLDER_NAME = SETTINGS["archive_folder"] if SETTINGS else "conference_records"
MINIMUM_ATTENDEES = SETTINGS.get("minimum_attendees", 4) if SETTINGS else 4


def require_settings() -> None:
    if SETTINGS is None:
        raise RuntimeError(f"Missing private configuration: {CONFIG_FILE}. See README.md.")


def attendance_chart(meetings_to_attendees: dict, min_date: str, max_date: str,
                     num_unique_meetings: int):
    """Create a 2:1 portrait attendance chart with non-overlapping boxes."""
    fig, ax = plt.subplots(figsize=(10, 20), dpi=150)
    ax.set_position([0, 0, 1, 1])
    width, height = fig.canvas.get_width_height()
    ax.set_xlim(0, width)
    ax.set_ylim(height, 0)
    ax.set_axis_off()
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    counts = sorted(meetings_to_attendees, reverse=True)
    margin = width * 0.05
    border_width = 5
    border_half = border_width * fig.dpi / 144
    title = f"Attendance Analysis\n{min_date} to {max_date}\n({num_unique_meetings} meetings)"

    def text_size(text, font):
        artist = ax.text(0, 0, text, fontproperties=font)
        extent = artist.get_window_extent(renderer)
        artist.remove()
        return extent.width, extent.height

    def wrap(text, font, max_width):
        lines, line = [], ""
        for word in text.split():
            candidate = f"{line} {word}" if line else word
            if text_size(candidate, font)[0] <= max_width:
                line = candidate
                continue
            if line:
                lines.append(line)
                line = ""
            for char in word:
                if line and text_size(line + char, font)[0] > max_width:
                    lines.append(line)
                    line = ""
                line += char
        if line:
            lines.append(line)
        return "\n".join(lines)

    # Fit the whole chart to the PNG, using the same font for title, counts and names.
    for size in range(40, 2, -1):
        font = FontProperties(size=size, weight="bold")
        font_px = size * fig.dpi / 72
        padding = max(font_px * 0.18, border_half + 1)
        gap = max(font_px * 1.15 * 0.5, 2 * border_half + 1)
        number_width = max(text_size(str(count), font)[0] for count in counts)
        number_height = max(text_size(str(count), font)[1] for count in counts)
        box_width = width - 2 * margin - number_width - padding * 2
        labels = [wrap(", ".join(sorted(meetings_to_attendees[count])), font,
                       box_width - 2 * padding) for count in counts]
        title_width, title_height = text_size(title, font)
        box_heights = [max(text_size(label, font)[1] + 2 * padding, number_height)
                       for label in labels]
        total_height = title_height + sum(box_heights) + gap * len(counts)
        if title_width <= width - 2 * margin and total_height <= height - 2 * margin:
            break
    else:
        plt.close(fig)
        raise ValueError("Attendance chart has too much text to fit on a phone-sized image.")

    ax.text(width / 2, margin, title, fontproperties=font, ha="center", va="top")
    y = margin + title_height + gap
    norm = mcolors.Normalize(vmin=1, vmax=counts[0])
    for count, label, box_height in zip(counts, labels, box_heights):
        color = plt.cm.jet(0.11 + 0.78 * (norm(count) if counts[0] > 1 else 1))
        ax.add_patch(Rectangle((margin, y), box_width, box_height,
                               facecolor="white", edgecolor="none"))
        ax.add_patch(Rectangle((margin, y), box_width * count / counts[0], box_height,
                               facecolor=color, edgecolor="none", alpha=0.3))
        ax.add_patch(Rectangle((margin, y), box_width, box_height,
                               facecolor="none", edgecolor=color, linewidth=border_width))
        ax.text(margin + box_width + padding, y + box_height / 2,
                str(count), fontproperties=font, ha="left", va="center")
        ax.text(margin + padding, y + padding, label, fontproperties=font,
                ha="left", va="top", color="black")
        y += box_height + gap
    return fig


def load_uploaded() -> dict:
    if not UPLOADED_LOG.exists():
        return {"uploads": {}}
    data = json.loads(UPLOADED_LOG.read_text())
    if isinstance(data, list) and all(isinstance(fid, str) for fid in data):
        return {"uploads": {fid: {} for fid in data}}
    if not isinstance(data, dict) or not isinstance(data.get("uploads"), dict):
        raise ValueError(f"Invalid upload tracking data in {UPLOADED_LOG}")
    if any(not isinstance(fid, str) or not isinstance(entry, dict)
           for fid, entry in data["uploads"].items()):
        raise ValueError(f"Invalid upload entries in {UPLOADED_LOG}")
    if "pending_approvals" in data and (
        not isinstance(data["pending_approvals"], dict)
        or any(not isinstance(aid, str) or not isinstance(item, dict)
               for aid, item in data["pending_approvals"].items())
    ):
        raise ValueError(f"Invalid pending_approvals in {UPLOADED_LOG}")
    if data.get("last_uploaded_time"):
        parse_api_time(data["last_uploaded_time"])
    return data


def save_uploaded(uploaded: dict) -> None:
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=UPLOADED_LOG.parent,
                                         prefix=".uploaded-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(uploaded, temporary, ensure_ascii=False, indent=2)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(UPLOADED_LOG)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


@contextmanager
def upload_lock():
    lock_path = UPLOADED_LOG.with_name(UPLOADED_LOG.name + ".lock")
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise RuntimeError(
            f"Another upload may be running, or {lock_path} is stale. "
            "Remove the lock only after confirming no upload process is running."
        ) from exc
    try:
        with os.fdopen(descriptor, "w") as lock_file:
            lock_file.write(f"{os.getpid()}\n")
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def api_items(resource, response_key: str, **kwargs):
    """Yield every page of a Google API list response."""
    request = resource.list(**kwargs)
    while request:
        response = request.execute()
        if response.get("incompleteSearch"):
            raise RuntimeError("Google Drive returned an incomplete search; retry before using the results.")
        yield from response.get(response_key, [])
        request = resource.list_next(request, response)


def recording_files(drive, query: str, order_by: str = "createdTime"):
    return api_items(
        drive.files(), "files", q=query, orderBy=order_by, pageSize=100,
        fields="nextPageToken,incompleteSearch,files(id,name,size,createdTime)",
        includeItemsFromAllDrives=True, supportsAllDrives=True, corpora="allDrives",
    )


def parse_api_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp has no timezone: {value}")
    return parsed


def routine_watermark(drive, uploaded: dict) -> str | None:
    """Recover missing creation times in legacy logs before applying the cutoff."""
    times = []
    previous = uploaded.get("last_uploaded_time")
    if previous:
        times.append(previous)
    for file_id, entry in uploaded["uploads"].items():
        created_time = entry.get("created_time")
        if not created_time:
            try:
                metadata = drive.files().get(fileId=file_id, fields="createdTime",
                                             supportsAllDrives=True).execute()
            except HttpError as exc:
                if exc.resp.status != 404:
                    raise
                raise RuntimeError(
                    f"Cannot determine the creation time for tracked Drive file {file_id}; "
                    "restore the file or repair its created_time in uploaded.json before running the routine."
                ) from exc
            created_time = metadata["createdTime"]
            entry["created_time"] = created_time
        times.append(created_time)
    if not times:
        return None
    watermark = max(times, key=parse_api_time)
    uploaded["last_uploaded_time"] = watermark
    return watermark


def recording_query(watermark: str | None = None) -> str:
    query = "name contains 'Recording' and mimeType contains 'video/' and trashed = false"
    if watermark:
        parse_api_time(watermark)
        query += f" and createdTime >= '{watermark}'"
    return query


def matching_routing_rule(participants: set[str]) -> dict | None:
    return next((rule for rule in ROUTING_RULES if rule["attendee"] in participants), None)


def title_for_recording(video: dict, participants: set[str], recording_start: str | None = None) -> str:
    meeting_date = parse_api_time(recording_start or video["createdTime"]).astimezone(DISPLAY_TIMEZONE).strftime("%Y %m %d")
    rule = matching_routing_rule(participants)
    key_name = (rule.get("title_name") or rule["attendee"]) if rule else "Meeting"
    return f"{meeting_date} | {key_name}"


def to_local_time(ts: str) -> str:
    if not ts:
        return "?"
    dt = parse_api_time(ts).astimezone(DISPLAY_TIMEZONE)
    return dt.strftime("%Y-%m-%d %H:%M %Z")


def attendance_folder(drive, create: bool = False) -> str | None:
    query = (f"name = '{ATTENDANCE_FOLDER_NAME}' and "
             "mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    folders = list(api_items(
        drive.files(), "files", q=query, fields="nextPageToken,incompleteSearch,files(id)", pageSize=100,
        includeItemsFromAllDrives=True, supportsAllDrives=True, corpora="allDrives",
    ))
    if len(folders) > 1:
        raise RuntimeError(f"Multiple Drive folders are named '{ATTENDANCE_FOLDER_NAME}'; "
                           "rename the duplicates before archiving or analyzing.")
    if folders:
        return folders[0]["id"]
    if create:
        return drive.files().create(
            body={"name": ATTENDANCE_FOLDER_NAME, "mimeType": "application/vnd.google-apps.folder"},
            fields="id",
        ).execute()["id"]
    return None


def participant_duration_minutes(sessions: list[dict]) -> str:
    """Return joined minutes from the union of complete participant sessions."""
    if not sessions or any(not session.get("startTime") or not session.get("endTime")
                           for session in sessions):
        return ""
    intervals = sorted((parse_api_time(session["startTime"]).astimezone(timezone.utc),
                        parse_api_time(session["endTime"]).astimezone(timezone.utc))
                       for session in sessions)
    if any(end < start for start, end in intervals):
        raise ValueError("Participant session ends before it starts.")
    start, end = intervals[0]
    duration = timedelta()
    for next_start, next_end in intervals[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            duration += end - start
            start, end = next_start, next_end
    duration += end - start
    return str(int(duration.total_seconds() // 60))


def archive_attendance_records(drive, meet) -> None:
    """Archive conference records, participants and sessions in Drive."""
    require_settings()
    folder_id = attendance_folder(drive, create=True)
    records_resource = meet.conferenceRecords()
    records = list(api_items(records_resource, "conferenceRecords", pageSize=100))
    if not records:
        print("No conference records to archive.")
        return

    print(f"Processing {len(records)} conference records...")
    rows = [["Meeting Date (Local)", "Start Time", "End Time", "Participant Name",
             "Join Time", "Leave Time", "Duration (min)", "Conference Record"]]
    raw_records = []
    participants_resource = records_resource.participants()
    sessions_resource = participants_resource.participantSessions()

    for rec in records:
        start_dt = parse_api_time(rec["startTime"]).astimezone(DISPLAY_TIMEZONE)
        end_dt = parse_api_time(rec["endTime"]).astimezone(DISPLAY_TIMEZONE) if rec.get("endTime") else None
        participants = list(api_items(participants_resource, "participants",
                                      parent=rec["name"], pageSize=250))
        raw_participants = []
        if not participants:
            rows.append([start_dt.strftime("%Y-%m-%d"), start_dt.strftime("%H:%M"),
                         (end_dt.strftime("%H:%M") if end_dt else "?"), "N/A", "", "", "", rec["name"]])
        else:
            for i, p in enumerate(participants):
                sessions = list(api_items(sessions_resource, "participantSessions",
                                          parent=p["name"], pageSize=250))
                raw_participants.append({"participant": p, "sessions": sessions})
                who = (p.get("signedinUser") or p.get("anonymousUser") or p.get("phoneUser") or {}).get("displayName", "?")
                join_dt = parse_api_time(p["earliestStartTime"]).astimezone(DISPLAY_TIMEZONE) if p.get("earliestStartTime") else None
                leave_dt = parse_api_time(p["latestEndTime"]).astimezone(DISPLAY_TIMEZONE) if p.get("latestEndTime") else None
                rows.append([
                    start_dt.strftime("%Y-%m-%d") if i == 0 else "",
                    start_dt.strftime("%H:%M") if i == 0 else "",
                    (end_dt.strftime("%H:%M") if end_dt else "?") if i == 0 else "",
                    who,
                    join_dt.strftime("%H:%M") if join_dt else "",
                    leave_dt.strftime("%H:%M") if leave_dt else "",
                    participant_duration_minutes(sessions),
                    rec["name"] if i == 0 else "",
                ])
        raw_records.append({"conferenceRecord": rec, "participants": raw_participants})

    csv_content = io.StringIO()
    writer = csv.writer(csv_content)
    writer.writerows(rows)

    timestamp = datetime.now(DISPLAY_TIMEZONE).strftime("%Y-%m-%d_%H-%M-%S")
    raw_filename = f"conference_records_{timestamp}.json"
    raw_content = json.dumps(
        {"version": 1, "archivedAt": datetime.now(timezone.utc).isoformat(),
         "conferenceRecords": raw_records},
        ensure_ascii=False, indent=2,
    )
    raw_media = MediaInMemoryUpload(raw_content.encode("utf-8"), mimetype="application/json", resumable=True)
    drive.files().create(body={"name": raw_filename, "parents": [folder_id]},
                         media_body=raw_media, fields="id").execute()

    filename = f"attendance_{timestamp}.csv"
    media = MediaInMemoryUpload(csv_content.getvalue().encode("utf-8-sig"), mimetype="text/csv", resumable=True)
    drive.files().create(body={"name": filename, "parents": [folder_id]},
                         media_body=media, fields="id").execute()
    print(f"✓ Archived {len(records)} meeting records to {filename} and {raw_filename}")


def collect_attendance_meetings(content: bytes, filename: str, participants_by_meeting: dict) -> None:
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    date_column = next((name for name in ("Meeting Date (Local)", "Meeting Date (EST)")
                        if reader.fieldnames and name in reader.fieldnames), None)
    required = {"Start Time", "Participant Name"}
    if not date_column or not reader.fieldnames or not required.issubset(reader.fieldnames):
        raise ValueError(f"{filename} is missing required attendance CSV columns.")
    current_meeting = None
    for row in reader:
        meeting_date = (row.get(date_column) or "").strip()
        if meeting_date:
            date.fromisoformat(meeting_date)
            start_time = (row.get("Start Time") or "").strip()
            if not start_time:
                raise ValueError(f"{filename} has a meeting without a start time.")
            record_id = (row.get("Conference Record") or "").strip()
            current_meeting = (meeting_date, start_time, record_id)
            participants_by_meeting.setdefault(current_meeting, set())
        participant = (row.get("Participant Name") or "").strip()
        if participant and participant not in {"N/A", "?"}:
            if current_meeting is None:
                raise ValueError(f"{filename} has a participant before the first meeting date.")
            participants_by_meeting[current_meeting].add(participant)


def attendance_by_date(participants_by_meeting: dict) -> tuple[dict, set]:
    """Apply the attendee threshold per conference, then count by local date."""
    known_records = defaultdict(set)
    for meeting_date, start_time, record_id in participants_by_meeting:
        if record_id:
            known_records[(meeting_date, start_time)].add(record_id)
    meetings = {key: set(names) for key, names in participants_by_meeting.items()}
    for (meeting_date, start_time, record_id), names in participants_by_meeting.items():
        if record_id:
            continue
        matching = known_records[(meeting_date, start_time)]
        if len(matching) > 1 and names:
            raise ValueError(
                f"Legacy attendance for {meeting_date} at {start_time} matches multiple conference records."
            )
        if len(matching) == 1:
            target = (meeting_date, start_time, next(iter(matching)))
            meetings[target].update(names)
            del meetings[(meeting_date, start_time, record_id)]
    attendee_meetings = defaultdict(set)
    meeting_dates = set()
    for (meeting_date, _, _), participants in meetings.items():
        if len(participants) >= MINIMUM_ATTENDEES:
            meeting_dates.add(meeting_date)
            for participant in participants:
                attendee_meetings[participant].add(meeting_date)
    return attendee_meetings, meeting_dates


def analyze_attendance_archive(args) -> None:
    """Count local meeting dates after excluding conferences below the threshold."""
    require_settings()
    drive = drive_service()
    folder_id = attendance_folder(drive)
    if not folder_id:
        raise SystemExit(f"Archive folder '{ATTENDANCE_FOLDER_NAME}' not found.")

    csv_files = [
        item for item in api_items(
            drive.files(), "files",
            q=f"'{folder_id}' in parents and name contains 'attendance_' and trashed = false",
            fields="nextPageToken,incompleteSearch,files(id,name)", pageSize=100,
            includeItemsFromAllDrives=True, supportsAllDrives=True, corpora="allDrives",
        )
        if item["name"].lower().endswith(".csv")
    ]
    if not csv_files:
        raise SystemExit("No attendance CSV files found in archive.")

    print(f"Found {len(csv_files)} attendance file(s). Analyzing...")
    participants_by_meeting = {}
    for csv_file in csv_files:
        request = drive.files().get_media(fileId=csv_file["id"], supportsAllDrives=True)
        file_io = io.BytesIO()
        downloader = MediaIoBaseDownload(file_io, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        collect_attendance_meetings(file_io.getvalue(), csv_file["name"], participants_by_meeting)

    attendee_meetings, all_meeting_dates = attendance_by_date(participants_by_meeting)

    if not attendee_meetings:
        print(f"No conferences with at least {MINIMUM_ATTENDEES} distinct named attendees; no chart generated.")
        return

    # Convert sets to counts for sorting
    attendee_counts = {name: len(meetings) for name, meetings in attendee_meetings.items()}

    # Group attendees by number of meetings attended
    meetings_to_attendees = {}
    for name, count in attendee_counts.items():
        if count not in meetings_to_attendees:
            meetings_to_attendees[count] = []
        meetings_to_attendees[count].append(name)

    # Sort by meeting count (descending) and get unique bars
    sorted_meeting_counts = sorted(meetings_to_attendees.keys(), reverse=True)
    bar_heights = sorted_meeting_counts
    # Count unique meeting dates with 4+ attendees
    num_unique_meetings = len(all_meeting_dates)
    min_date = min(all_meeting_dates)
    max_date = max(all_meeting_dates)

    fig = attendance_chart(meetings_to_attendees, min_date, max_date, num_unique_meetings)
    output_file = DATA_DIR / "attendance_chart.png"
    fig.savefig(output_file, dpi=150)
    print(f"✓ Chart saved to {output_file}")
    print(f"  Total attendees: {len(attendee_counts)}")
    print(f"  Date range: {min_date} to {max_date}")
    print(f"  Total unique meetings: {num_unique_meetings}")
    print(f"  Top attendance: {bar_heights[0]} meetings")
    for count, attendees in sorted(meetings_to_attendees.items(), reverse=True):
        print(f"    {count} meetings: {', '.join(sorted(attendees))}")

    if args.upload:
        # Upload to Drive
        file_metadata = {"name": output_file.name}
        media = MediaFileUpload(str(output_file), mimetype="image/png", resumable=True)
        drive.files().create(body=file_metadata, media_body=media, fields="id").execute()
        print(f"✓ Uploaded to Google Drive")

    plt.close(fig)


def find_recording_record(meet, file_id: str) -> tuple[dict, dict] | None:
    """Return the (conference record, recording) whose Drive destination is file_id."""
    records_resource = meet.conferenceRecords()
    recordings_resource = records_resource.recordings()
    for record in api_items(records_resource, "conferenceRecords", pageSize=100):
        recordings = api_items(recordings_resource, "recordings", parent=record["name"], pageSize=100)
        matching = next((recording for recording in recordings
                         if recording.get("driveDestination", {}).get("file") == file_id), None)
        if matching:
            return record, matching
    return None


def get_recording_context(meet, file_id: str) -> tuple[set[str], str | None]:
    """Match the Drive file to the Meet recording and return its attendees and start."""
    found = find_recording_record(meet, file_id)
    if not found:
        print(f"Warning: no Meet conference matched Drive file {file_id}; using unsorted.", file=sys.stderr)
        return set(), None
    record, matching = found
    participants = api_items(meet.conferenceRecords().participants(), "participants",
                             parent=record["name"], pageSize=250)
    names = set()
    for participant in participants:
        who = (participant.get("signedinUser") or participant.get("anonymousUser")
               or participant.get("phoneUser") or {}).get("displayName", "")
        if who and who not in EXCLUDED_PARTICIPANTS:
            names.add(who)
    return names, matching.get("startTime") or record.get("startTime")


def get_meeting_code(meet, file_id: str) -> str | None:
    found = find_recording_record(meet, file_id)
    if not found or not found[0].get("space"):
        return None
    return meet.spaces().get(name=found[0]["space"]).execute().get("meetingCode")


def find_calendar_event(cal, meeting_code: str, start: str, window_hours: int) -> dict | None:
    """Find the event whose Meet conference ID matches, closest to the recording start."""
    start_time = parse_api_time(start)
    window = timedelta(hours=window_hours)
    events = api_items(cal.events(), "items", calendarId="primary",
                       timeMin=(start_time - window).isoformat(), timeMax=(start_time + window).isoformat(),
                       singleEvents=True, orderBy="startTime", maxResults=250)
    matches = [event for event in events
               if (event.get("conferenceData") or {}).get("conferenceId") == meeting_code]

    def distance(event: dict) -> float:
        scheduled = event.get("start", {}).get("dateTime")
        return abs((parse_api_time(scheduled) - start_time).total_seconds()) if scheduled else float("inf")

    return min(matches, key=distance, default=None)


def rule_for_upload_entry(entry: dict) -> dict | None:
    attendee = entry.get("routing_attendee")
    if attendee:
        matched = next((rule for rule in ROUTING_RULES if rule["attendee"] == attendee), None)
        if matched is not None:
            return matched
    playlist = entry.get("playlist")
    if playlist and playlist != "unsorted":
        return next((rule for rule in ROUTING_RULES if rule["playlist_name"] == playlist), None)
    return None


def highest_priority_rule(rules: list[dict | None]) -> dict | None:
    matched = [rule for rule in rules if rule is not None]
    if not matched:
        return None
    return next((rule for rule in ROUTING_RULES if rule in matched), matched[0])


def excluded_notification_emails(rule: dict | None = None) -> set[str]:
    options = SETTINGS.get("email_notifications", {})
    addresses = list(options.get("excluded_recipients", []))
    if rule is not None:
        addresses.extend(rule.get("exclude_emails", []))
    return {address.strip().lower() for address in addresses if address.strip()}


def event_attendee_emails(event: dict, excluded: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Attendee emails including declined guests, excluding the organizer, rooms, and excluded addresses."""
    organizer = (event.get("organizer") or {}).get("email", "").lower()
    blocked = {address.strip().lower() for address in excluded}
    emails = {}
    for attendee in event.get("attendees", []):
        email = attendee.get("email", "").strip().lower()
        if not email or attendee.get("resource") or attendee.get("organizer") \
                or attendee.get("self") or email == organizer or email in blocked:
            continue
        emails[email] = None
    return sorted(emails)


DEFAULT_EMAIL_SUBJECT = "Meeting recording {year}/{month}/{day}"
DEFAULT_EMAIL_BODY = "Please watch the recording of the meeting on {year}/{month}/{day}."
DEFAULT_EMAIL_PART_LABEL = "Part {part}"
DEFAULT_APPROVAL_EXPIRY_HOURS = 168


def approval_expiry_hours() -> int:
    return int(SETTINGS.get("email_notifications", {}).get("approval_expiry_hours", DEFAULT_APPROVAL_EXPIRY_HOURS))


def format_expiry_duration(hours: int) -> str:
    if hours % 24 == 0:
        days = hours // 24
        return f"{days} day" if days == 1 else f"{days} days"
    return f"{hours} hour" if hours == 1 else f"{hours} hours"


def render_email_text(template: str, recording_start: str) -> str:
    day = parse_api_time(recording_start).astimezone(DISPLAY_TIMEZONE)
    return template.format(day=f"{day:%d}", month=f"{day:%m}", year=f"{day:%Y}")


def email_subject(recording_start: str) -> str:
    template = SETTINGS.get("email_notifications", {}).get("subject", DEFAULT_EMAIL_SUBJECT)
    return render_email_text(template, recording_start)


def email_intro(recording_start: str) -> str:
    template = SETTINGS.get("email_notifications", {}).get("body", DEFAULT_EMAIL_BODY)
    return render_email_text(template, recording_start)


def email_part_label(part: int) -> str:
    template = SETTINGS.get("email_notifications", {}).get("part_label", DEFAULT_EMAIL_PART_LABEL)
    return template.format(part=part)


def format_email_videos(videos: list[tuple[str, str]]) -> str:
    if len(videos) == 1:
        title, url = videos[0]
        return f"{title}\n{url}"
    blocks = []
    for index, (title, url) in enumerate(videos, start=1):
        label = email_part_label(index)
        heading = f"{label} — {title}" if label else title
        blocks.append(f"{heading}\n{url}")
    return "\n\n".join(blocks)


def send_raw_bcc_email(gmail, recipients: list[str], subject: str, body: str) -> None:
    message = EmailMessage()
    message["Bcc"] = ", ".join(recipients)
    message["Subject"] = subject
    message.set_content(body)
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode()
    gmail.users().messages().send(userId="me", body={"raw": encoded}).execute()


def send_video_link_email(gmail, recipients: list[str], recording_start: str,
                          videos: list[tuple[str, str]] | str, url: str | None = None,
                          note: str = "") -> None:
    items = [(videos, url)] if isinstance(videos, str) else list(videos)
    subject = email_subject(recording_start)
    body = f"{note}{email_intro(recording_start)}\n\n{format_email_videos(items)}\n"
    send_raw_bcc_email(gmail, recipients, subject, body)


def calendar_event_key(event: dict, meeting_code: str) -> tuple:
    if event.get("id"):
        return ("id", event["id"])
    start = (event.get("start") or {}).get("dateTime") or (event.get("start") or {}).get("date") or ""
    return ("code_start", meeting_code, start)


def prepare_meeting_notification(event: dict,
                                 items: list[tuple[str, dict, str, dict | None]]) -> dict | None:
    """Build the combined notification payload and recipient/exclusion breakdown for a meeting."""
    options = SETTINGS.get("email_notifications", {})
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(
        items,
        key=lambda item: (
            parse_api_time(item[2]),
            parse_api_time(item[1]["created_time"]) if item[1].get("created_time") else epoch,
            item[0],
        ),
    )
    rule = highest_priority_rule([item[3] for item in ordered])
    configured_excluded = sorted(excluded_notification_emails(rule))
    all_guests = event_attendee_emails(event)
    attendees = event_attendee_emails(event, set(configured_excluded))
    if not attendees:
        return None
    calendar_excluded = sorted(set(all_guests) - set(attendees))
    organizer_email = ((event.get("organizer") or {}).get("email") or "").strip().lower()
    playlist_name = rule["playlist_name"] if rule else "unsorted"
    earliest_start = ordered[0][2]
    videos = [(entry.get("title") or entry.get("name", file_id), f"https://youtu.be/{entry['video_id']}")
              for file_id, entry, *_ in ordered]
    subject = email_subject(earliest_start)
    if options.get("test_mode", True):
        delivery_mode = "test"
        recipients = list(options["test_recipients"])
        note = (f"[TEST] In live mode this would be sent to {len(attendees)} attendee(s):\n"
                + "\n".join(attendees) + "\n\n")
    else:
        delivery_mode = "live"
        recipients = list(attendees)
        note = ""
    body = f"{note}{email_intro(earliest_start)}\n\n{format_email_videos(videos)}\n"
    return {
        "ordered": ordered,
        "playlist_name": playlist_name,
        "delivery_mode": delivery_mode,
        "recipients": recipients,
        "live_attendees": attendees,
        "configured_excluded": configured_excluded,
        "calendar_excluded": calendar_excluded,
        "organizer_email": organizer_email,
        "earliest_start": earliest_start,
        "videos": videos,
        "note": note,
        "subject": subject,
        "body": body,
    }


def format_approval_draft(
    mass_subject: str,
    mass_body: str,
    recipients: list[str],
    live_attendees: list[str],
    configured_excluded: list[str],
    calendar_excluded: list[str],
    organizer_email: str,
    playlist_name: str,
    delivery_mode: str,
    banner: str = "",
) -> str:
    lines = []
    if banner:
        lines.extend([banner, ""])
    expiry_text = format_expiry_duration(approval_expiry_hours())
    lines.extend([
        f"Reply YES on the first line to send this email, or NO to cancel (expires after {expiry_text}).",
        "",
        f"Playlist: {playlist_name}",
    ])
    if delivery_mode == "test":
        lines.append(
            f"Delivery mode: TEST MODE (will send only to test_recipients: {', '.join(recipients)}; "
            f"{len(live_attendees)} live attendee(s) matched)"
        )
    else:
        lines.append(f"Delivery mode: LIVE (Bcc to {len(recipients)} recipient(s))")
    lines.append("")
    calendar_excluded_set = set(calendar_excluded)
    if configured_excluded:
        lines.append(
            f"Excluded emails ({len(configured_excluded)} configured; "
            f"{len(calendar_excluded)} removed from calendar invite):"
        )
        for address in configured_excluded:
            tag = (" (on calendar invite — excluded)"
                   if address in calendar_excluded_set else " (configured exclusion)")
            lines.append(f"- {address}{tag}")
    else:
        lines.append("Excluded emails (0): (none)")
    if organizer_email:
        lines.append(f"Organizer excluded automatically: {organizer_email}")
    lines.extend(["", f"Recipients to be Bcc'd ({len(recipients)}):"])
    for address in recipients:
        lines.append(f"- {address}")
    lines.extend([
        "",
        "-" * 70,
        "DRAFT EMAIL PREVIEW",
        "-" * 70,
        f"Subject: {mass_subject}",
        "",
        mass_body.rstrip("\n"),
        "",
    ])
    return "\n".join(lines)


def send_approval_request_email(gmail, approver_email: str, subject: str, draft_text: str) -> dict:
    rfc_message_id = make_msgid(domain="googlemeet2youtube.local")
    message = EmailMessage()
    message["To"] = approver_email
    message["Subject"] = subject
    message["Message-ID"] = rfc_message_id
    message["X-GoogleMeet2YouTube"] = "approval-request"
    message.set_content(draft_text)
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode()
    sent = gmail.users().messages().send(userId="me", body={"raw": encoded}).execute()
    return {
        "id": sent["id"],
        "threadId": sent.get("threadId", sent["id"]),
        "rfc_message_id": rfc_message_id,
    }


def send_approval_status_reply(gmail, record: dict, status_text: str) -> None:
    message = EmailMessage()
    message["To"] = record["approver_email"]
    message["Subject"] = f"Re: [APPROVAL REQUIRED] {record['subject']}"
    if record.get("rfc_message_id"):
        message["In-Reply-To"] = record["rfc_message_id"]
        message["References"] = record["rfc_message_id"]
    message["X-GoogleMeet2YouTube"] = "approval-status"
    message.set_content(status_text + "\n")
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode()
    gmail.users().messages().send(
        userId="me", body={"raw": encoded, "threadId": record["thread_id"]}
    ).execute()


def decode_gmail_body(body: dict) -> str:
    data = (body or {}).get("data", "")
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")


def strip_html_to_text(raw_html: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style|head)\b.*?>.*?</\1>", "", raw_html)
    cleaned = re.sub(r"(?is)<div\b[^>]*class=[\"'][^\"']*gmail_quote[^\"']*[\"'][^>]*>.*$", "", cleaned)
    cleaned = re.sub(r"(?is)<blockquote\b.*?>.*?</blockquote>", "", cleaned)
    cleaned = re.sub(r"(?i)<br\s*/?>", "\n", cleaned)
    cleaned = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return html.unescape(cleaned)


def extract_gmail_message_text(payload: dict) -> str:
    mime_type = (payload.get("mimeType") or "").lower()
    if mime_type == "text/plain":
        return decode_gmail_body(payload.get("body", {}))
    parts = payload.get("parts") or []
    for part in parts:
        if (part.get("mimeType") or "").lower() == "text/plain":
            text = decode_gmail_body(part.get("body", {}))
            if text.strip():
                return text
    for part in parts:
        if (part.get("mimeType") or "").lower().startswith("multipart/"):
            text = extract_gmail_message_text(part)
            if text.strip():
                return text
    if mime_type == "text/html":
        return strip_html_to_text(decode_gmail_body(payload.get("body", {})))
    for part in parts:
        if (part.get("mimeType") or "").lower() == "text/html":
            text = strip_html_to_text(decode_gmail_body(part.get("body", {})))
            if text.strip():
                return text
    return decode_gmail_body(payload.get("body", {}))


QUOTE_BOUNDARY_RE = re.compile(
    r"^(?:On\s+.+wrote:|Vào\s+.+đã viết:|From:\s+.+|"
    r"_{5,}|-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,})\s*$",
    flags=re.IGNORECASE,
)


def parse_approval_reply(text: str) -> tuple[str, str]:
    """Return ('approved' | 'rejected', first_unquoted_line) from an approver's reply."""
    lines = text.splitlines()
    unquoted = []
    for index, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if stripped.startswith(">") or QUOTE_BOUNDARY_RE.match(stripped):
            break
        if re.match(r"^(?:On|Vào)\s+", stripped, flags=re.IGNORECASE) and any(
            re.search(r"(?:wrote:|đã viết:)\s*$", lines[lookahead].strip(), flags=re.IGNORECASE)
            for lookahead in range(index + 1, min(index + 4, len(lines)))
        ):
            break
        unquoted.append(stripped)
    first_line = next((line for line in unquoted if line), "")
    token = re.sub(r"^[\s\"'`]+|[\s\"'`.!,;:?]+$", "", first_line).casefold()
    if token in {"yes", "y"}:
        return "approved", first_line
    return "rejected", first_line


def find_approver_decision(thread: dict, record: dict) -> tuple[str, str] | None:
    """Inspect a Gmail thread for the approver's latest reply after the request message."""
    messages = thread.get("messages") or []
    request_id = record.get("request_message_id")
    approver = record["approver_email"].strip().lower()
    has_request = any(msg.get("id") == request_id for msg in messages)
    seen_request = not has_request
    latest_decision = None
    for msg in messages:
        if msg.get("id") == request_id:
            seen_request = True
            continue
        if not seen_request:
            continue
        if "DRAFT" in (msg.get("labelIds") or []):
            continue
        payload = msg.get("payload") or {}
        headers = {header["name"].lower(): header.get("value", "")
                   for header in (payload.get("headers") or []) if header.get("name")}
        if "x-googlemeet2youtube" in headers:
            continue
        if headers.get("auto-submitted", "no").strip().lower() != "no":
            continue
        sender = parseaddr(headers.get("from", ""))[1].strip().lower()
        if sender != approver:
            continue
        text = extract_gmail_message_text(payload)
        latest_decision = parse_approval_reply(text)
    return latest_decision


def check_pending_approvals(uploaded: dict, gmail=None, now: datetime | None = None) -> int:
    """Process any pending email approvals; returns the number of resolved requests."""
    pending = uploaded.get("pending_approvals")
    if not isinstance(pending, dict) or not pending:
        return 0
    gmail = gmail or gmail_service(interactive=False)
    current_time = now or datetime.now(timezone.utc)
    expiry_window = timedelta(hours=approval_expiry_hours())
    resolved = 0
    for approval_id, record in list(pending.items()):
        now_iso = current_time.isoformat()
        requested_at = record.get("requested_at")
        if requested_at and current_time - parse_api_time(requested_at) >= expiry_window:
            for file_id in record.get("file_ids", []):
                if file_id in uploaded["uploads"]:
                    uploaded["uploads"][file_id]["notified"] = "expired"
                    uploaded["uploads"][file_id]["expired_at"] = now_iso
            del pending[approval_id]
            if not pending:
                uploaded.pop("pending_approvals", None)
            save_uploaded(uploaded)
            resolved += 1
            print(f"Approval request {approval_id} expired; mass email cancelled.")
            try:
                send_approval_status_reply(
                    gmail, record,
                    f"Approval request expired after {format_expiry_duration(approval_expiry_hours())} "
                    "without approval — mass email was not sent.",
                )
            except (HttpError, OSError) as exc:
                print(f"Warning: could not send expiration confirmation reply: {exc}", file=sys.stderr)
            continue
        try:
            thread = gmail.users().threads().get(
                userId="me", id=record["thread_id"], format="full"
            ).execute()
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 404:
                for file_id in record.get("file_ids", []):
                    if file_id in uploaded["uploads"]:
                        uploaded["uploads"][file_id]["notified"] = "rejected"
                        uploaded["uploads"][file_id]["rejected_at"] = now_iso
                del pending[approval_id]
                if not pending:
                    uploaded.pop("pending_approvals", None)
                save_uploaded(uploaded)
                resolved += 1
                print(
                    f"Approval thread {record['thread_id']} was deleted; mass email cancelled.",
                    file=sys.stderr,
                )
            else:
                print(f"Email approval check failed for {approval_id}: {exc}", file=sys.stderr)
            continue
        except OSError as exc:
            print(f"Email approval check failed for {approval_id}: {exc}", file=sys.stderr)
            continue

        outcome = find_approver_decision(thread, record)
        if outcome is None:
            continue
        decision, reply_line = outcome
        if decision == "approved":
            try:
                send_raw_bcc_email(gmail, record["recipients"], record["subject"], record["body"])
            except (HttpError, OSError) as exc:
                print(f"Failed to send approved email for {approval_id}: {exc}", file=sys.stderr)
                continue
            for file_id in record.get("file_ids", []):
                if file_id in uploaded["uploads"]:
                    uploaded["uploads"][file_id]["notified"] = record["delivery_mode"]
                    uploaded["uploads"][file_id]["approved_at"] = now_iso
            del pending[approval_id]
            if not pending:
                uploaded.pop("pending_approvals", None)
            save_uploaded(uploaded)
            resolved += 1
            print(f"Approved by {record['approver_email']}; emailed {len(record['recipients'])} recipient(s).")
            try:
                send_approval_status_reply(
                    gmail, record, f"Approved — email sent to {len(record['recipients'])} recipient(s)."
                )
            except (HttpError, OSError) as exc:
                print(f"Warning: could not send approval confirmation reply: {exc}", file=sys.stderr)
        else:
            for file_id in record.get("file_ids", []):
                if file_id in uploaded["uploads"]:
                    uploaded["uploads"][file_id]["notified"] = "rejected"
                    uploaded["uploads"][file_id]["rejected_at"] = now_iso
            del pending[approval_id]
            if not pending:
                uploaded.pop("pending_approvals", None)
            save_uploaded(uploaded)
            resolved += 1
            print(
                f"Not approved by {record['approver_email']} "
                f"(reply: {reply_line or '<empty>'}); mass email cancelled."
            )
            try:
                send_approval_status_reply(
                    gmail, record, "Cancelled (reply was not YES) — mass email was not sent."
                )
            except (HttpError, OSError) as exc:
                print(f"Warning: could not send cancellation confirmation reply: {exc}", file=sys.stderr)
    return resolved


def send_meeting_notification(gmail, event: dict,
                              items: list[tuple[str, dict, str, dict | None]]) -> str | None:
    """Email one combined message for all recordings matched to the same calendar event."""
    prepared = prepare_meeting_notification(event, items)
    if prepared is None:
        return None
    if prepared["delivery_mode"] == "test":
        send_video_link_email(
            gmail, prepared["recipients"], prepared["earliest_start"],
            prepared["videos"], note=prepared["note"],
        )
        print(f"Test email sent to {', '.join(prepared['recipients'])}.")
        return "test"
    send_video_link_email(gmail, prepared["recipients"], prepared["earliest_start"], prepared["videos"])
    print(f"Emailed {len(prepared['recipients'])} attendee(s).")
    return "live"


def queue_meeting_approval(gmail, uploaded: dict, event: dict,
                           items: list[tuple[str, dict, str, dict | None]]) -> str | None:
    """Send an approval draft to approver_email and persist the frozen draft for reply polling."""
    prepared = prepare_meeting_notification(event, items)
    if prepared is None:
        return None
    approver_email = SETTINGS["email_notifications"]["approver_email"].strip()
    draft_text = format_approval_draft(
        mass_subject=prepared["subject"],
        mass_body=prepared["body"],
        recipients=prepared["recipients"],
        live_attendees=prepared["live_attendees"],
        configured_excluded=prepared["configured_excluded"],
        calendar_excluded=prepared["calendar_excluded"],
        organizer_email=prepared["organizer_email"],
        playlist_name=prepared["playlist_name"],
        delivery_mode=prepared["delivery_mode"],
    )
    sent = send_approval_request_email(
        gmail, approver_email, f"[APPROVAL REQUIRED] {prepared['subject']}", draft_text
    )
    pending = uploaded.setdefault("pending_approvals", {})
    pending[sent["id"]] = {
        "thread_id": sent["threadId"],
        "request_message_id": sent["id"],
        "rfc_message_id": sent["rfc_message_id"],
        "approver_email": approver_email,
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "file_ids": [file_id for file_id, *_ in prepared["ordered"]],
        "playlist": prepared["playlist_name"],
        "delivery_mode": prepared["delivery_mode"],
        "recipients": prepared["recipients"],
        "live_attendees": prepared["live_attendees"],
        "excluded_emails": prepared["configured_excluded"],
        "subject": prepared["subject"],
        "body": prepared["body"],
    }
    for _, entry, *_ in prepared["ordered"]:
        entry["notified"] = "awaiting_approval"
        entry["approval_id"] = sent["id"]
    print(
        f"Approval draft sent to {approver_email} "
        f"({len(prepared['recipients'])} recipient(s), {len(prepared['configured_excluded'])} excluded)."
    )
    return "awaiting_approval"


def notify_pending_uploads(uploaded: dict) -> None:
    """Send combined per-meeting emails (or approval drafts) for pending uploads."""
    options = SETTINGS.get("email_notifications", {})
    if not options.get("enabled"):
        return
    if uploaded.get("pending_approvals"):
        try:
            check_pending_approvals(uploaded)
        except (HttpError, OSError, RuntimeError, SystemExit) as exc:
            print(f"Email approval check failed: {exc}", file=sys.stderr)
    pending = [(file_id, entry) for file_id, entry in list(uploaded["uploads"].items())
               if entry.get("notified") is False and entry.get("video_id")]
    if not pending:
        return
    try:
        gmail = gmail_service(interactive=False)
        cal = calendar_service(interactive=False)
        meet = meet_service(interactive=False)
        grouped: dict[tuple, tuple[dict, list[tuple[str, dict, str, dict | None]]]] = {}
        for file_id, entry in pending:
            start = entry.get("recording_start")
            if not start:
                found = find_recording_record(meet, file_id)
                if found:
                    start = found[1].get("startTime") or found[0].get("startTime")
            meeting_code = get_meeting_code(meet, file_id)
            if not meeting_code or not start:
                print("No Meet code or start time for this recording; no email sent.", file=sys.stderr)
                entry["notified"] = "skipped"
                save_uploaded(uploaded)
                continue
            event = find_calendar_event(cal, meeting_code, start, options.get("event_window_hours", 6))
            if event is None:
                print(f"No calendar event matched meeting {meeting_code}; no email sent.", file=sys.stderr)
                entry["notified"] = "skipped"
                save_uploaded(uploaded)
                continue
            key = calendar_event_key(event, meeting_code)
            if key not in grouped:
                grouped[key] = (event, [])
            grouped[key][1].append((file_id, entry, start, rule_for_upload_entry(entry)))
    except (HttpError, OSError, RuntimeError, SystemExit) as exc:
        print(f"Email notification failed: {exc}", file=sys.stderr)
        return

    require_approval = bool(options.get("require_approval", False))
    for event, items in grouped.values():
        try:
            if require_approval:
                result = queue_meeting_approval(gmail, uploaded, event, items)
            else:
                result = send_meeting_notification(gmail, event, items)
        except (HttpError, OSError, RuntimeError, SystemExit) as exc:
            print(f"Email notification failed: {exc}", file=sys.stderr)
        else:
            for _, entry, *_ in items:
                entry["notified"] = result or "skipped"
            save_uploaded(uploaded)


def check_email_approvals_cmd(args) -> None:
    require_settings()
    with upload_lock():
        uploaded = load_uploaded()
        resolved = check_pending_approvals(uploaded)
        if not resolved:
            remaining = len(uploaded.get("pending_approvals") or {})
            if remaining:
                print(f"{remaining} email approval(s) still awaiting reply.")
            else:
                print("No pending email approvals.")


def send_test_approval_draft_cmd(args) -> None:
    """Send a read-only test approval draft to approver_email without modifying uploaded.json."""
    require_settings()
    options = SETTINGS.get("email_notifications", {})
    approver_email = (args.approver or options.get("approver_email") or "").strip()
    if not approver_email or "@" not in approver_email:
        raise ValueError("Set email_notifications.approver_email in config.json or pass --approver.")
    uploaded = load_uploaded()
    candidates = [
        (fid, entry) for fid, entry in uploaded["uploads"].items()
        if entry.get("video_id") and (not args.file_id or fid == args.file_id)
    ]
    if not candidates:
        raise RuntimeError("No matching uploaded recording with a video_id found in uploaded.json.")
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    file_id, entry = max(
        candidates,
        key=lambda item: parse_api_time(item[1]["created_time"]) if item[1].get("created_time") else epoch,
    )
    gmail = gmail_service(interactive=False)
    cal = calendar_service(interactive=False)
    meet = meet_service(interactive=False)
    start = entry.get("recording_start")
    if not start:
        found = find_recording_record(meet, file_id)
        if found:
            start = found[1].get("startTime") or found[0].get("startTime")
    if not start:
        start = entry.get("created_time") or datetime.now(timezone.utc).isoformat()
    code = get_meeting_code(meet, file_id)
    event = code and find_calendar_event(cal, code, start, options.get("event_window_hours", 6))
    if event is None:
        raise RuntimeError(f"No matching Google Calendar event found for recording {file_id}.")
    rule = rule_for_upload_entry(entry)
    prepared = prepare_meeting_notification(event, [(file_id, entry, start, rule)])
    if prepared is None:
        raise RuntimeError("Calendar event has zero eligible recipients after exclusions.")
    draft_text = format_approval_draft(
        mass_subject=prepared["subject"],
        mass_body=prepared["body"],
        recipients=prepared["recipients"],
        live_attendees=prepared["live_attendees"],
        configured_excluded=prepared["configured_excluded"],
        calendar_excluded=prepared["calendar_excluded"],
        organizer_email=prepared["organizer_email"],
        playlist_name=prepared["playlist_name"],
        delivery_mode=prepared["delivery_mode"],
        banner="[TEST APPROVAL DRAFT — Replying to this test email will NOT email attendees.]",
    )
    sent = send_approval_request_email(
        gmail, approver_email, f"[TEST APPROVAL DRAFT] {prepared['subject']}", draft_text
    )
    thread = gmail.users().threads().get(userId="me", id=sent["threadId"], format="full").execute()
    print(f"Sent test approval draft to {approver_email} (message_id={sent['id']}, thread_id={sent['threadId']}).")
    print(f"Verified thread read access: {len(thread.get('messages', []))} message(s) in thread.")


def playlist_name_for_participants(participants: set[str]) -> str:
    rule = matching_routing_rule(participants)
    return rule["playlist_name"] if rule else "unsorted"


def choose_playlist(yt, participants: set[str]) -> tuple[str, str]:
    """Choose playlist based on key attendees. Returns (playlist_id, playlist_name)."""
    playlist_name = playlist_name_for_participants(participants)
    playlist_id = PLAYLIST_NAMES[playlist_name]
    if playlist_id is not None:
        return playlist_id, playlist_name

    unsorted_id = PLAYLIST_NAMES["unsorted"]
    if unsorted_id is None:
        req = yt.playlists().list(part="snippet", mine=True, maxResults=50)
        while req:
            resp = req.execute()
            for p in resp.get("items", []):
                if p["snippet"]["title"] == "unsorted":
                    unsorted_id = p["id"]
                    break
            if unsorted_id:
                break
            req = yt.playlists().list_next(req, resp)

        if not unsorted_id:
            resp = yt.playlists().insert(
                part="snippet,status",
                body={"snippet": {"title": "unsorted"}, "status": {"privacyStatus": "private"}},
            ).execute()
            unsorted_id = resp["id"]
        PLAYLIST_NAMES["unsorted"] = unsorted_id

    return unsorted_id, "unsorted"


def get_file_stream_from_drive(drive, file_id: str) -> tuple[io.BytesIO, dict]:
    """Download a Drive file into memory, returning its stream and metadata."""
    meta = drive.files().get(fileId=file_id, fields="name,createdTime,mimeType", supportsAllDrives=True).execute()
    if not meta.get("mimeType", "").startswith("video/"):
        raise ValueError(f"Drive file {file_id} is not a video.")

    stream = io.BytesIO()
    request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    downloader = MediaIoBaseDownload(stream, request, chunksize=32 * 1024 * 1024)
    done = False
    while not done:
        status, done = downloader.next_chunk()
        if status:
            print(f"\rDownloading: {int(status.progress() * 100)}%", end="", flush=True)
    print()
    stream.seek(0)
    return stream, meta


def upload_to_youtube_from_stream(yt, stream: io.BytesIO, title: str, description: str,
                                  privacy: str, tags: list[str], mimetype: str) -> str:
    body = {
        "snippet": {"title": title, "description": description, "tags": tags},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    stream.seek(0)
    media = MediaIoBaseUpload(stream, mimetype=mimetype, resumable=True, chunksize=32 * 1024 * 1024)
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"\rUploading: {int(status.progress() * 100)}%", end="", flush=True)
    print()
    return response["id"]


def add_to_playlist(yt, playlist_id: str, video_id: str) -> None:
    yt.playlistItems().insert(
        part="snippet",
        body={"snippet": {"playlistId": playlist_id,
                          "resourceId": {"kind": "youtube#video", "videoId": video_id}}},
    ).execute()


def track_uploaded_video(uploaded: dict, video: dict, video_id: str,
                         playlist_id: str | None, playlist_name: str | None,
                         title: str | None = None, recording_start: str | None = None,
                         routing_attendee: str | None = None, notify_pending: bool = False) -> None:
    """Persist the YouTube ID before attempting any playlist mutation."""
    created_time = video["createdTime"]
    previous = uploaded.get("last_uploaded_time")
    if not previous or parse_api_time(created_time) > parse_api_time(previous):
        uploaded["last_uploaded_time"] = created_time
    entry = {
        "name": video["name"],
        "created_time": created_time,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        "playlist": playlist_name,
        "playlist_id": playlist_id,
        "playlist_pending": playlist_id is not None,
        "video_id": video_id,
    }
    if title:
        entry["title"] = title
    if recording_start:
        entry["recording_start"] = recording_start
    if routing_attendee:
        entry["routing_attendee"] = routing_attendee
    if notify_pending:
        entry["notified"] = False
    uploaded["uploads"][video["id"]] = entry
    try:
        save_uploaded(uploaded)
    except OSError as exc:
        raise RuntimeError(
            f"YouTube video {video_id} was uploaded, but its tracking entry could not be saved; "
            "repair uploaded.json before retrying to avoid a duplicate."
        ) from exc


def complete_playlist(yt, uploaded: dict, file_id: str, check_existing: bool = False) -> None:
    entry = uploaded["uploads"][file_id]
    playlist_id = entry["playlist_id"]
    video_id = entry["video_id"]
    if check_existing:
        result = yt.playlistItems().list(part="contentDetails", playlistId=playlist_id,
                                         videoId=video_id, maxResults=1).execute()
        if result.get("items"):
            entry["playlist_pending"] = False
            save_uploaded(uploaded)
            return
    add_to_playlist(yt, playlist_id, video_id)
    entry["playlist_pending"] = False
    save_uploaded(uploaded)


def resume_pending_playlists(yt, uploaded: dict) -> int:
    pending = [file_id for file_id, entry in uploaded["uploads"].items()
               if entry.get("playlist_pending")]
    for file_id in pending:
        complete_playlist(yt, uploaded, file_id, check_existing=True)
        print(f"✓ Completed pending playlist for {uploaded['uploads'][file_id]['name']}")
    return len(pending)


def list_recordings(args) -> None:
    drive = drive_service()
    if args.folder_id:
        q = f"'{args.folder_id}' in parents and mimeType contains 'video/' and trashed = false"
    else:
        q = "name contains 'Recording' and mimeType contains 'video/' and trashed = false"
    for f in itertools.islice(recording_files(drive, q, order_by="createdTime desc"), args.limit):
        size_mb = int(f.get("size", 0)) / 1e6
        print(f"{f['id']}  {f['createdTime'][:16]}  {size_mb:8.1f} MB  {f['name']}")


def upload(args) -> None:
    with upload_lock():
        _upload(args)


def _upload(args) -> None:
    require_settings()
    drive, yt = drive_service(), youtube_service()
    uploaded = load_uploaded()
    stream, metadata = get_file_stream_from_drive(drive, args.file_id)
    parse_api_time(metadata["createdTime"])
    title = args.title or Path(metadata["name"]).stem
    with stream:
        video_id = upload_to_youtube_from_stream(
            yt, stream, title[:100], args.description, args.privacy, args.tag or [], metadata["mimeType"])
    print(f"Uploaded: https://youtu.be/{video_id} (requested privacy: {args.privacy})")
    video = {"id": args.file_id, **metadata}
    track_uploaded_video(uploaded, video, video_id, args.playlist, args.playlist)
    if args.playlist:
        complete_playlist(yt, uploaded, args.file_id)
        print(f"Added to playlist {args.playlist}")


def batch_recording_query(start: str | None, end: str | None) -> str:
    start_date = date.fromisoformat(start) if start else None
    end_date = date.fromisoformat(end) if end else None
    if start_date and end_date and end_date < start_date:
        raise ValueError("The end date must not be before the start date.")
    query = recording_query()
    if start_date:
        beginning = datetime.combine(start_date, time.min, tzinfo=DISPLAY_TIMEZONE).astimezone(timezone.utc)
        query += f" and createdTime >= '{beginning.isoformat().replace('+00:00', 'Z')}'"
    if end_date:
        end_exclusive = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=DISPLAY_TIMEZONE).astimezone(timezone.utc)
        query += f" and createdTime < '{end_exclusive.isoformat().replace('+00:00', 'Z')}'"
    return query


def batch_upload(args) -> None:
    if args.confirm:
        with upload_lock():
            _batch_upload(args)
    else:
        _batch_upload(args)


def _batch_upload(args) -> None:
    """Upload all recordings from a date range, assigning playlists by attendance."""
    require_settings()
    query = batch_recording_query(args.start_date, args.end_date)
    drive, meet = drive_service(), meet_service()
    uploaded = load_uploaded()
    yt = youtube_service() if args.confirm else None
    if yt:
        resume_pending_playlists(yt, uploaded)
    videos = sorted(recording_files(drive, query), key=lambda video: parse_api_time(video["createdTime"]))
    if not videos:
        print("No recordings found in date range.")
        return

    print(f"Found {len(videos)} recordings.")
    plan = []
    for v in videos:
        if v["id"] in uploaded["uploads"]:
            print(f"⊘ Already uploaded: {v['name']}")
            continue
        participants, recording_start = get_recording_context(meet, v["id"])
        plan.append((v, participants, recording_start, playlist_name_for_participants(participants)))

    if not plan:
        print("No new recordings to upload.")
        return

    print(f"\n{'Upload plan' if args.confirm else 'Dry-run'}: {len(plan)} video(s)")
    for video, participants, recording_start, playlist_name in plan:
        title = title_for_recording(video, participants, recording_start)
        print(f"  {title:50s} → {playlist_name:30s} ({len(participants):2d} attendees)")

    if not args.confirm:
        print("\nAdd --confirm to actually upload.")
        return

    print("\nUploading...")
    for video, participants, recording_start, _ in plan:
        print(f"\n{video['name']}")
        playlist_id, playlist_name = choose_playlist(yt, participants)
        stream, metadata = get_file_stream_from_drive(drive, video["id"])
        with stream:
            video_id = upload_to_youtube_from_stream(
                yt, stream, title_for_recording(video, participants, recording_start)[:100],
                args.description or "", args.privacy, [], metadata["mimeType"],
            )
        print(f"Uploaded: https://youtu.be/{video_id}")
        track_uploaded_video(uploaded, video, video_id, playlist_id, playlist_name)
        complete_playlist(yt, uploaded, video["id"])
        print(f"✓ {playlist_name}")
    print(f"\nUploaded {len(plan)} video(s). Saved to {UPLOADED_LOG.name}")


def attendance(args) -> None:
    meet = meet_service()
    records, req = [], meet.conferenceRecords().list(pageSize=50)
    while req and len(records) < args.limit:
        resp = req.execute()
        records += resp.get("conferenceRecords", [])
        req = meet.conferenceRecords().list_next(req, resp)
    records = records[: args.limit]
    if not records:
        sys.exit("No conference records returned (Meet only shares them with the organizer/co-hosts).")
    if args.record is None:
        for i, r in enumerate(records):
            print(f"[{i}] {to_local_time(r['startTime'])}  {r['name']}")
        print("\nRun again with --record <index> to see participants.")
        return
    if args.record < 0 or args.record >= len(records):
        raise SystemExit(f"Record index must be between 0 and {len(records) - 1}.")
    rec = records[args.record]
    print(f"Meeting started {to_local_time(rec['startTime'])}  ended {to_local_time(rec.get('endTime', ''))}")
    req = meet.conferenceRecords().participants().list(parent=rec["name"], pageSize=250)
    while req:
        resp = req.execute()
        for p in resp.get("participants", []):
            who = (p.get("signedinUser") or p.get("anonymousUser") or p.get("phoneUser") or {}).get("displayName", "?")
            print(f"{who:40s} {to_local_time(p.get('earliestStartTime', ''))} -> {to_local_time(p.get('latestEndTime', ''))}")
        req = meet.conferenceRecords().participants().list_next(req, resp)


def playlists(args) -> None:
    yt = youtube_service()
    if args.action == "list":
        req = yt.playlists().list(part="snippet,contentDetails", mine=True, maxResults=50)
        while req:
            resp = req.execute()
            for p in resp["items"]:
                print(f"{p['id']}  {p['contentDetails']['itemCount']:4d} videos  {p['snippet']['title']}")
            req = yt.playlists().list_next(req, resp)
    elif args.action == "create":
        resp = yt.playlists().insert(
            part="snippet,status",
            body={"snippet": {"title": args.title, "description": args.description},
                  "status": {"privacyStatus": args.privacy}},
        ).execute()
        print(f"Created playlist {resp['id']}: {args.title}")
    elif args.action == "items":
        req = yt.playlistItems().list(part="snippet", playlistId=args.playlist, maxResults=50)
        while req:
            resp = req.execute()
            for i in resp["items"]:
                s = i["snippet"]
                print(f"{i['id']}  {s['position']:3d}  {s['resourceId']['videoId']}  {s['title']}")
            req = yt.playlistItems().list_next(req, resp)
    elif args.action == "add":
        add_to_playlist(yt, args.playlist, args.video_id)
        print("Added.")
    elif args.action == "remove":
        yt.playlistItems().delete(id=args.item_id).execute()
        print("Removed.")


def routine(args) -> None:
    """Main routine: Task 1 (upload new videos) + Task 2 (archive attendance)."""
    print("=" * 70)
    print("ROUTINE: Upload new recordings + Archive attendance records")
    print("=" * 70)

    print("\n[Task 1] Checking for new recordings...")
    upload_error = None
    try:
        routine_upload(args)
    except (HttpError, OSError, ValueError, RuntimeError, SystemExit) as exc:
        print(f"Upload task failed: {exc}", file=sys.stderr)
        upload_error = exc
    print("\n[Task 2] Archiving attendance records to Google Drive...")
    drive, meet = drive_service(interactive=False), meet_service(interactive=False)
    archive_attendance_records(drive, meet)
    if upload_error is not None:
        raise upload_error

    print("\n" + "=" * 70)
    print("ROUTINE COMPLETE")
    print("=" * 70)


def routine_upload_dry_test(args) -> None:
    """Dry run: Check for unuploaded videos newer than the last upload (don't upload)."""
    require_settings()
    drive, meet = drive_service(interactive=False), meet_service(interactive=False)
    uploaded = load_uploaded()
    last_uploaded_time = routine_watermark(drive, uploaded)
    pending_count = sum(bool(entry.get("playlist_pending")) for entry in uploaded["uploads"].values())
    if pending_count:
        print(f"{pending_count} previously uploaded video(s) need playlist recovery.")
    approval_count = len(uploaded.get("pending_approvals") or {})
    if approval_count:
        print(f"{approval_count} email approval(s) awaiting reply.")
    videos = sorted(recording_files(drive, recording_query(last_uploaded_time)),
                    key=lambda video: parse_api_time(video["createdTime"]))
    if not videos:
        print("No new recordings found.")
        return

    # Filter by month if specified
    if args.month:
        filtered = []
        for v in videos:
            dt = parse_api_time(v["createdTime"]).astimezone(DISPLAY_TIMEZONE)
            if dt.month == args.month and dt.year == args.year:
                filtered.append(v)
        videos = filtered
        if not videos:
            print(f"No recordings found for {args.year}-{args.month:02d}.")
            return

    uploaded_ids = set(uploaded["uploads"])
    new_videos = [v for v in videos if v["id"] not in uploaded_ids]

    if not new_videos:
        print("All recent recordings already uploaded.")
        return

    print(f"\nFound {len(new_videos)} new recording(s) to upload:\n")

    email_enabled = bool(SETTINGS.get("email_notifications", {}).get("enabled"))
    cal = None
    email_groups: dict[tuple, tuple[dict, list[dict | None]]] = {}
    for video in new_videos:
        participants, recording_start = get_recording_context(meet, video["id"])
        rule = matching_routing_rule(participants)
        title = title_for_recording(video, participants, recording_start)
        playlist_name = rule["playlist_name"] if rule else "unsorted"
        print(f"  {title[:50]:50} → {playlist_name}")
        if email_enabled and recording_start:
            code = get_meeting_code(meet, video["id"])
            if code:
                cal = cal or calendar_service(interactive=False)
                event = find_calendar_event(
                    cal, code, recording_start,
                    SETTINGS["email_notifications"].get("event_window_hours", 6))
                if event:
                    key = calendar_event_key(event, code)
                    if key not in email_groups:
                        email_groups[key] = (event, [])
                    email_groups[key][1].append(rule)

    if email_enabled:
        options = SETTINGS["email_notifications"]
        suffix = (" (test mode: sent only to test recipients)"
                  if options.get("test_mode", True) else "")
        if options.get("require_approval"):
            suffix += f" (approval draft to {options['approver_email']})"
        for event, rules in email_groups.values():
            rule = highest_priority_rule(rules)
            count = len(event_attendee_emails(event, excluded_notification_emails(rule)))
            print(f"  email ({len(rules)} recording(s)): {count} attendee(s) from calendar{suffix}")

    print(f"\nDry run complete. {len(new_videos)} video(s) would be uploaded.")


def routine_upload(args) -> None:
    with upload_lock():
        _routine_upload(args)


def _routine_upload(args) -> None:
    """Task 1: Check for unuploaded videos newer than the last upload and upload them."""
    require_settings()
    if not UPLOADED_LOG.exists():
        raise RuntimeError(f"Upload history is missing: {UPLOADED_LOG}. Initialize it explicitly before uploading.")
    drive = drive_service(interactive=False)
    yt = youtube_service(interactive=False)
    meet = meet_service(interactive=False)
    uploaded = load_uploaded()
    resume_pending_playlists(yt, uploaded)
    before_migration = json.dumps(uploaded, sort_keys=True)
    last_uploaded_time = routine_watermark(drive, uploaded)
    if json.dumps(uploaded, sort_keys=True) != before_migration:
        save_uploaded(uploaded)

    videos = sorted(recording_files(drive, recording_query(last_uploaded_time)),
                    key=lambda video: parse_api_time(video["createdTime"]))
    uploaded_ids = set(uploaded["uploads"])
    new_videos = [v for v in videos if v["id"] not in uploaded_ids]
    email_enabled = bool(SETTINGS.get("email_notifications", {}).get("enabled"))

    if not videos:
        print("No new recordings found.")
    elif not new_videos:
        print("All recent recordings already uploaded.")
    else:
        print(f"Found {len(new_videos)} new recording(s) to upload.\n")
        for video in new_videos:
            print(f"Uploading: {video['name']}")
            participants, recording_start = get_recording_context(meet, video["id"])
            rule = matching_routing_rule(participants)
            playlist_id, playlist_name = choose_playlist(yt, participants)
            title = title_for_recording(video, participants, recording_start)[:100]
            stream, metadata = get_file_stream_from_drive(drive, video["id"])
            with stream:
                video_id = upload_to_youtube_from_stream(
                    yt, stream, title, "", args.privacy, [], metadata["mimeType"],
                )
            print(f"Uploaded: https://youtu.be/{video_id}")
            track_uploaded_video(
                uploaded, video, video_id, playlist_id, playlist_name,
                title=title, recording_start=recording_start,
                routing_attendee=rule["attendee"] if rule else None,
                notify_pending=email_enabled,
            )
            complete_playlist(yt, uploaded, video["id"])
            print(f"✓ {playlist_name}\n")

        print(f"Routine complete. {len(new_videos)} video(s) uploaded. Saved to {UPLOADED_LOG.name}")

    if email_enabled:
        notify_pending_uploads(uploaded)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("auth", help="Sign in via browser and store token.json").set_defaults(
        func=lambda a: (get_credentials(), print("Authenticated."))
    )

    sub.add_parser("routine", help="Upload new recordings and archive attendance (automated, no input needed)").set_defaults(
        func=lambda a: routine(a),
        privacy="unlisted"
    )

    r = sub.add_parser("recordings", help="List Meet recordings in Drive")
    r.add_argument("--folder-id", help="Only list videos in this Drive folder")
    r.add_argument("--limit", type=int, default=20)
    r.set_defaults(func=list_recordings)

    r = sub.add_parser("routine-upload", help="Check and upload new recordings (Task 1)")
    r.add_argument("--privacy", choices=["private", "unlisted", "public"], default="unlisted")
    r.set_defaults(func=routine_upload)

    r = sub.add_parser("routine-upload-dry", help="Dry run: check for new recordings without uploading")
    r.add_argument("--month", type=int, choices=range(1, 13), help="Filter to specific month (1-12)")
    r.add_argument("--year", type=int, default=datetime.now(DISPLAY_TIMEZONE).year)
    r.set_defaults(func=routine_upload_dry_test)

    r = sub.add_parser("archive-records", help="Archive conference records to Drive (Task 2 only)")
    r.set_defaults(func=lambda a: archive_attendance_records(
        drive_service(interactive=False), meet_service(interactive=False)))

    sub.add_parser("check-email-approvals", help="Check Gmail replies for pending email approvals").set_defaults(
        func=check_email_approvals_cmd
    )

    ta = sub.add_parser("test-email-approval", help="Send a read-only test approval draft to approver")
    ta.add_argument("--approver", help="Override approver_email for the test draft")
    ta.add_argument("--file-id", help="Use a specific tracked Drive file ID instead of the latest")
    ta.set_defaults(func=send_test_approval_draft_cmd)

    a = sub.add_parser("analyze-attendance", help="Analyze attendance archive and generate bar chart")
    a.add_argument("--upload", action="store_true", help="Upload chart to Google Drive")
    a.set_defaults(func=analyze_attendance_archive)

    u = sub.add_parser("upload", help="Upload a Drive video to YouTube")
    u.add_argument("file_id", help="Drive file ID")
    u.add_argument("--title", help="Default: Drive file name")
    u.add_argument("--description", default="")
    u.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private")
    u.add_argument("--tag", action="append")
    u.add_argument("--playlist", help="Playlist ID to add to")
    u.set_defaults(func=upload)

    b = sub.add_parser("batch-upload", help="Upload all recordings in a date range")
    b.add_argument("--start-date", help="YYYY-MM-DD")
    b.add_argument("--end-date", help="YYYY-MM-DD")
    b.add_argument("--privacy", choices=["private", "unlisted", "public"], default="unlisted")
    b.add_argument("--description", default="")
    b.add_argument("--confirm", action="store_true", help="Actually upload (default: dry-run)")
    b.set_defaults(func=batch_upload)

    a = sub.add_parser("attendance", help="List Meet conferences and participants")
    a.add_argument("--record", type=int, help="Show participants for this record index")
    a.add_argument("--limit", type=int, default=20)
    a.set_defaults(func=attendance)

    pl = sub.add_parser("playlist", help="Manage playlists")
    pl.add_argument("action", choices=["list", "create", "items", "add", "remove"])
    pl.add_argument("--title")
    pl.add_argument("--description", default="")
    pl.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private")
    pl.add_argument("--playlist", help="Playlist ID")
    pl.add_argument("--video-id", help="YouTube video ID")
    pl.add_argument("--item-id", help="Playlist item ID")
    pl.set_defaults(func=playlists)
    return p


def main() -> None:
    args = build_parser().parse_args()
    if args.cmd != "auth" and SETTINGS is None:
        sys.exit(f"Missing private configuration: {CONFIG_FILE}. See README.md.")
    if args.cmd == "playlist":
        need = {"create": ["title"], "items": ["playlist"], "add": ["playlist", "video_id"],
                "remove": ["item_id"]}.get(args.action, [])
        missing = [n for n in need if not getattr(args, n)]
        if missing:
            sys.exit(f"playlist {args.action} requires: " + ", ".join("--" + m.replace("_", "-") for m in missing))
    try:
        args.func(args)
    except HttpError as e:
        sys.exit(f"API error: {e}")
    except (ValueError, RuntimeError) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
