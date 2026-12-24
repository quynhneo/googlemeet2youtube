import csv
import io
import json
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")

from google.auth.exceptions import RefreshError

import auth
import settings
import ytmanage


class PageRequest:
    def __init__(self, pages, index=0):
        self.pages = pages
        self.index = index

    def execute(self):
        return self.pages[self.index]


def paginated_resource(pages_by_parent):
    resource = MagicMock()
    resource.list.side_effect = lambda **kwargs: PageRequest(pages_by_parent[kwargs.get("parent")])
    resource.list_next.side_effect = lambda request, response: (
        PageRequest(request.pages, request.index + 1) if response.get("nextPageToken") else None
    )
    return resource


def video(file_id, created_time):
    return {"id": file_id, "name": f"Recording {file_id}.mp4", "createdTime": created_time}


class ConfiguredTest(unittest.TestCase):
    def setUp(self):
        settings = patch.multiple(
            ytmanage,
            SETTINGS={},
            DISPLAY_TIMEZONE=ZoneInfo("America/New_York"),
            ROUTING_RULES=[
                {"attendee": "Example Host A", "playlist_name": "Playlist A", "playlist_id": "id-a"},
                {"attendee": "Example Host B", "playlist_name": "Playlist B", "playlist_id": "id-b"},
            ],
            EXCLUDED_PARTICIPANTS={"Example Bot"},
        )
        settings.start()
        self.addCleanup(settings.stop)


class UploadWorkflowTest(ConfiguredTest):
    def test_routine_requires_explicit_upload_history(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "drive_service") as drive:
            with self.assertRaisesRegex(RuntimeError, "Upload history is missing"):
                ytmanage.routine_upload(SimpleNamespace(privacy="private"))
        drive.assert_not_called()

    def test_concurrent_uploads_are_blocked_and_lock_is_released(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"):
            lock = Path(directory) / "uploaded.json.lock"
            with self.assertRaisesRegex(OSError, "failure"):
                with ytmanage.upload_lock():
                    self.assertTrue(lock.exists())
                    with self.assertRaisesRegex(RuntimeError, "Another upload"):
                        with ytmanage.upload_lock():
                            self.fail("Concurrent upload acquired the lock")
                    raise OSError("failure")
            self.assertFalse(lock.exists())

    def test_batch_dry_run_skips_tracked_ids_and_reads_all_pages_without_youtube(self):
        tracked = video("tracked", "2024-11-05T00:00:00Z")
        new = video("new", "2024-11-06T00:00:00Z")
        files = paginated_resource({None: [
            {"files": [tracked], "nextPageToken": "next"},
            {"files": [new]},
        ]})
        drive = MagicMock()
        drive.files.return_value = files
        args = SimpleNamespace(start_date=None, end_date=None, confirm=False,
                               privacy="unlisted", description="")
        with patch.object(ytmanage, "drive_service", return_value=drive), \
             patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "youtube_service") as youtube, \
             patch.object(ytmanage, "load_uploaded", return_value={"uploads": {"tracked": {}}}), \
             patch.object(ytmanage, "get_recording_context", return_value=(set(), None)) as participants, \
             patch.object(ytmanage, "save_uploaded") as save, \
             redirect_stdout(io.StringIO()) as output:
            ytmanage.batch_upload(args)
        youtube.assert_not_called()
        save.assert_not_called()
        participants.assert_called_once()
        self.assertEqual(participants.call_args.args[1], "new")
        self.assertIn("Already uploaded", output.getvalue())
        self.assertIn("1 video(s)", output.getvalue())
        self.assertIn("nextPageToken", files.list.call_args.kwargs["fields"])

    def test_batch_recovers_failed_playlist_without_reuploading(self):
        item = video("file", "2024-11-05T00:00:00Z")
        args = SimpleNamespace(start_date=None, end_date=None, confirm=True,
                               privacy="unlisted", description="")
        yt = MagicMock()
        yt.playlistItems.return_value.list.return_value.execute.return_value = {"items": []}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "drive_service"), patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "youtube_service", return_value=yt), \
             patch.object(ytmanage, "recording_files", return_value=[item]), \
             patch.object(ytmanage, "get_recording_context", return_value=(set(), None)), \
             patch.object(ytmanage, "choose_playlist", return_value=("playlist", "unsorted")), \
             patch.object(ytmanage, "get_file_stream_from_drive",
                          side_effect=lambda *_: (io.BytesIO(b"x"), {"mimeType": "video/mp4"})), \
             patch.object(ytmanage, "upload_to_youtube_from_stream", return_value="youtube-id") as upload, \
             patch.object(ytmanage, "add_to_playlist", side_effect=[OSError("temporary failure"), None]) as add, \
             redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(OSError, "temporary failure"):
                ytmanage.batch_upload(args)
            saved = ytmanage.load_uploaded()
            self.assertEqual(saved["uploads"]["file"]["video_id"], "youtube-id")
            self.assertTrue(saved["uploads"]["file"]["playlist_pending"])
            ytmanage.batch_upload(args)
            self.assertFalse(ytmanage.load_uploaded()["uploads"]["file"]["playlist_pending"])
        self.assertEqual(upload.call_count, 1)
        self.assertEqual(add.call_count, 2)

    def test_playlist_recovery_does_not_duplicate_an_existing_item(self):
        state = {"uploads": {"file": {"name": "Recording", "video_id": "video",
                                      "playlist_id": "playlist", "playlist_pending": True}}}
        yt = MagicMock()
        yt.playlistItems.return_value.list.return_value.execute.return_value = {"items": [{"id": "item"}]}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "add_to_playlist") as add, redirect_stdout(io.StringIO()):
            ytmanage.resume_pending_playlists(yt, state)
            self.assertFalse(ytmanage.load_uploaded()["uploads"]["file"]["playlist_pending"])
        add.assert_not_called()

    def test_routine_stops_on_failure_and_preserves_oldest_first_watermark(self):
        older = video("older", "2024-11-05T00:00:00Z")
        newer = video("newer", "2024-11-06T00:00:00Z")
        args = SimpleNamespace(privacy="unlisted")
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "drive_service"), patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "youtube_service"), \
             patch.object(ytmanage, "recording_files", return_value=[newer, older]), \
             patch.object(ytmanage, "get_recording_context", return_value=(set(), None)), \
             patch.object(ytmanage, "choose_playlist", return_value=("playlist", "unsorted")), \
             patch.object(ytmanage, "get_file_stream_from_drive",
                          side_effect=lambda *_: (io.BytesIO(b"x"), {"mimeType": "video/mp4"})), \
             patch.object(ytmanage, "upload_to_youtube_from_stream",
                          side_effect=["old-id", OSError("upload failed"), "new-id"]) as upload, \
             patch.object(ytmanage, "add_to_playlist"), redirect_stdout(io.StringIO()):
            ytmanage.save_uploaded({"uploads": {}})
            with self.assertRaisesRegex(OSError, "upload failed"):
                ytmanage.routine_upload(args)
            saved = ytmanage.load_uploaded()
            self.assertEqual(saved["last_uploaded_time"], older["createdTime"])
            self.assertEqual(set(saved["uploads"]), {"older"})
            ytmanage.routine_upload(args)
            saved = ytmanage.load_uploaded()
            self.assertEqual(saved["last_uploaded_time"], newer["createdTime"])
            self.assertEqual(set(saved["uploads"]), {"older", "newer"})
            self.assertEqual(upload.call_count, 3)

    def test_legacy_watermark_and_read_only_routine_dry_run(self):
        older = video("older", "2024-11-05T00:00:00Z")
        newer = video("newer", "2024-11-06T00:00:00Z")
        candidate = video("candidate", "2024-11-07T00:00:00Z")
        drive = MagicMock()
        drive.files.return_value.get.side_effect = lambda fileId, **_: SimpleNamespace(
            execute=lambda: {"createdTime": {"older": older, "newer": newer}[fileId]["createdTime"]}
        )
        args = SimpleNamespace(month=None, year=2026)
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "uploaded.json"
            original = json.dumps(["older", "newer"])
            log.write_text(original)
            with patch.object(ytmanage, "UPLOADED_LOG", log), \
                 patch.object(ytmanage, "drive_service", return_value=drive), \
                 patch.object(ytmanage, "meet_service"), \
                 patch.object(ytmanage, "youtube_service") as youtube, \
                 patch.object(ytmanage, "recording_files", return_value=[candidate]) as listings, \
                 patch.object(ytmanage, "get_recording_context", return_value=(set(), None)), \
                 redirect_stdout(io.StringIO()):
                ytmanage.routine_upload_dry_test(args)
            self.assertEqual(log.read_text(), original)
        youtube.assert_not_called()
        self.assertIn(newer["createdTime"], listings.call_args.args[1])

    def test_manual_upload_is_recorded_for_future_routines(self):
        args = SimpleNamespace(file_id="file", title=None, description="", privacy="private",
                               tag=None, playlist=None)
        metadata = {"name": "Recording.mp4", "createdTime": "2024-11-05T00:00:00Z", "mimeType": "video/mp4"}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "drive_service"), patch.object(ytmanage, "youtube_service"), \
             patch.object(ytmanage, "get_file_stream_from_drive", return_value=(io.BytesIO(b"x"), metadata)), \
             patch.object(ytmanage, "upload_to_youtube_from_stream", return_value="youtube-id"), \
             redirect_stdout(io.StringIO()):
            ytmanage.upload(args)
            entry = ytmanage.load_uploaded()["uploads"]["file"]
        self.assertEqual(entry["video_id"], "youtube-id")
        self.assertEqual(entry["created_time"], metadata["createdTime"])
        self.assertFalse(entry["playlist_pending"])

    def test_youtube_upload_uses_the_drive_video_mime_type(self):
        yt = MagicMock()
        yt.videos.return_value.insert.return_value.next_chunk.return_value = (None, {"id": "video"})
        with redirect_stdout(io.StringIO()):
            ytmanage.upload_to_youtube_from_stream(
                yt, io.BytesIO(b"video"), "title", "", "private", [], "video/webm"
            )
        media = yt.videos.return_value.insert.call_args.kwargs["media_body"]
        self.assertEqual(media.mimetype(), "video/webm")
        self.assertEqual(media.getbytes(0, 5), b"video")

    def test_full_routine_still_archives_when_upload_fails(self):
        with patch.object(ytmanage, "routine_upload", side_effect=RuntimeError("upload failed")), \
             patch.object(ytmanage, "drive_service"), patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "archive_attendance_records") as archive, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "upload failed"):
                ytmanage.routine(SimpleNamespace())
        archive.assert_called_once()

    def test_date_range_uses_eastern_midnights_across_daylight_saving(self):
        query = ytmanage.batch_recording_query("2026-03-08", "2026-03-08")
        self.assertIn("createdTime >= '2026-03-08T05:00:00Z'", query)
        self.assertIn("createdTime < '2026-03-09T04:00:00Z'", query)
        with self.assertRaises(ValueError):
            ytmanage.batch_recording_query("2026-03-09", "2026-03-08")

    def test_title_uses_recording_start_not_later_drive_creation(self):
        item = video("file", "2024-11-06T05:10:00Z")
        title = ytmanage.title_for_recording(item, {"Example Host A", "Example Host B"},
                                             "2024-11-06T04:30:00Z")
        self.assertEqual(title, "2024 11 05 | Example Host A")

    def test_title_uses_optional_title_name_while_matching_meet_attendee(self):
        item = video("file", "2024-11-06T05:10:00Z")
        rules = [
            {"attendee": "meetLoginName", "title_name": "Formal Display Name",
             "playlist_name": "Playlist A", "playlist_id": "id-a"},
        ]
        with patch.object(ytmanage, "ROUTING_RULES", rules):
            self.assertEqual(
                ytmanage.title_for_recording(item, {"meetLoginName"}, "2024-11-06T04:30:00Z"),
                "2024 11 05 | Formal Display Name",
            )
            self.assertEqual(ytmanage.playlist_name_for_participants({"meetLoginName"}), "Playlist A")
            self.assertEqual(
                ytmanage.title_for_recording(item, {"Formal Display Name"}, "2024-11-06T04:30:00Z"),
                "2024 11 05 | Meeting",
            )


class EmailNotificationTest(ConfiguredTest):
    EVENT = {
        "id": "event-1",
        "organizer": {"email": "Host@example.com"},
        "start": {"dateTime": "2024-11-05T20:30:00-05:00"},
        "conferenceData": {"conferenceId": "abc-defg-hij"},
        "attendees": [
            {"email": "host@example.com", "organizer": True, "self": True},
            {"email": "Guest@example.com", "responseStatus": "accepted"},
            {"email": "guest@example.com"},
            {"email": "declined@example.com", "responseStatus": "declined"},
            {"email": "room@resource.calendar.google.com", "resource": True},
        ],
    }

    def settings(self, **options):
        return patch.object(ytmanage, "SETTINGS", {"email_notifications": {
            "enabled": True, "test_mode": True, "test_recipients": ["test@example.com"], **options}})

    def test_attendees_include_declined_and_exclude_organizer_rooms_and_configured_exclusions(self):
        self.assertEqual(ytmanage.event_attendee_emails(self.EVENT),
                         ["declined@example.com", "guest@example.com"])
        self.assertEqual(ytmanage.event_attendee_emails(self.EVENT, {"GUEST@example.com"}),
                         ["declined@example.com"])

    def test_event_search_uses_window_and_matches_meeting_code(self):
        other = {**self.EVENT, "conferenceData": {"conferenceId": "other"}}
        events = MagicMock()
        events.list.return_value = PageRequest([{"items": [other, self.EVENT]}])
        events.list_next.return_value = None
        cal = MagicMock()
        cal.events.return_value = events
        found = ytmanage.find_calendar_event(cal, "abc-defg-hij", "2024-11-06T01:30:00Z", 6)
        self.assertIs(found, self.EVENT)
        kwargs = events.list.call_args.kwargs
        self.assertEqual(kwargs["timeMin"], "2024-11-05T19:30:00+00:00")
        self.assertEqual(kwargs["timeMax"], "2024-11-06T07:30:00+00:00")
        self.assertIsNone(ytmanage.find_calendar_event(cal, "missing", "2024-11-06T01:30:00Z", 6))

    def notify(self, uploaded=None, event=EVENT, **options):
        if uploaded is None:
            uploaded = {"uploads": {"f": {
                "video_id": "vid", "title": "Title", "recording_start": "2024-11-06T01:30:00Z",
                "notified": False,
            }}}
        with tempfile.TemporaryDirectory() as directory, self.settings(**options), \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "gmail_service"), patch.object(ytmanage, "calendar_service"), \
             patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "get_meeting_code", return_value="abc-defg-hij"), \
             patch.object(ytmanage, "find_calendar_event", return_value=event), \
             patch.object(ytmanage, "send_video_link_email") as send, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            ytmanage.notify_pending_uploads(uploaded)
        return uploaded, send

    def test_test_mode_sends_only_to_test_recipients(self):
        uploaded, send = self.notify()
        self.assertEqual(uploaded["uploads"]["f"]["notified"], "test")
        recipients, start, videos = send.call_args.args[1:4]
        note = send.call_args.kwargs["note"]
        self.assertEqual(start, "2024-11-06T01:30:00Z")
        self.assertEqual(recipients, ["test@example.com"])
        self.assertEqual(videos, [("Title", "https://youtu.be/vid")])
        self.assertIn("guest@example.com", note)

    def test_live_mode_sends_to_all_attendees(self):
        uploaded, send = self.notify(test_mode=False)
        self.assertEqual(uploaded["uploads"]["f"]["notified"], "live")
        self.assertEqual(send.call_args.args[1], ["declined@example.com", "guest@example.com"])

    def test_no_calendar_event_sends_nothing(self):
        uploaded, send = self.notify(event=None)
        send.assert_not_called()
        self.assertEqual(uploaded["uploads"]["f"]["notified"], "skipped")

    def test_email_failure_is_recorded_and_notified_videos_are_not_resent(self):
        uploaded = {"uploads": {"f": {
            "video_id": "vid", "title": "T", "recording_start": "2024-11-06T01:30:00Z", "notified": False,
        }}}
        with tempfile.TemporaryDirectory() as directory, self.settings(), \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "gmail_service"), patch.object(ytmanage, "calendar_service"), \
             patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "get_meeting_code", return_value="abc-defg-hij"), \
             patch.object(ytmanage, "find_calendar_event", return_value=self.EVENT), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with patch.object(ytmanage, "send_video_link_email", side_effect=RuntimeError("boom")):
                ytmanage.notify_pending_uploads(uploaded)
            self.assertIs(uploaded["uploads"]["f"]["notified"], False)
            with patch.object(ytmanage, "send_video_link_email") as send:
                ytmanage.notify_pending_uploads(uploaded)
                ytmanage.notify_pending_uploads(uploaded)
            send.assert_called_once()
            self.assertEqual(uploaded["uploads"]["f"]["notified"], "test")

    def test_disabled_notifications_do_nothing(self):
        uploaded = {"uploads": {"f": {"video_id": "vid", "notified": False}}}
        with self.settings(enabled=False), patch.object(ytmanage, "send_video_link_email") as send:
            ytmanage.notify_pending_uploads(uploaded)
        send.assert_not_called()
        self.assertIs(uploaded["uploads"]["f"]["notified"], False)

    def test_email_message_hides_recipients_with_bcc_and_encodes_unicode(self):
        gmail = MagicMock()
        ytmanage.send_video_link_email(gmail, ["a@example.com", "b@example.com"], "2024-11-06T01:30:00Z",
                                       "Title ✓", "https://youtu.be/x")
        raw = gmail.users().messages().send.call_args.kwargs["body"]["raw"]
        import base64
        from email import message_from_bytes, policy
        message = message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
        self.assertEqual(message["Bcc"], "a@example.com, b@example.com")
        self.assertIsNone(message["To"])
        self.assertIsNone(message["Cc"])
        self.assertEqual(message["Subject"], "Meeting recording 2024/11/05")
        self.assertIn("Please watch the recording of the meeting on 2024/11/05.", message.get_content())
        self.assertIn("https://youtu.be/x", message.get_content())

    def test_multiple_recordings_from_same_meeting_send_one_combined_bcc_email(self):
        event = {
            **self.EVENT,
            "attendees": [
                {"email": "host@example.com", "organizer": True, "self": True},
                {"email": "host-a@example.com"},
                {"email": "host-b@example.com"},
                {"email": "global-excluded@example.com"},
                {"email": "guest@example.com"},
            ],
        }
        rules = [
            {"attendee": "Example Host A", "playlist_name": "Playlist A", "playlist_id": "id-a",
             "exclude_emails": ["host-b@example.com"]},
            {"attendee": "Example Host B", "playlist_name": "Playlist B", "playlist_id": "id-b",
             "exclude_emails": ["HOST-A@example.com"]},
        ]
        uploaded = {"uploads": {
            "legacy": {"video_id": "old-vid", "title": "Old Meeting"},
            "part2": {
                "video_id": "vid-2", "title": "2024 11 05 | Example Host B",
                "recording_start": "2024-11-06T02:15:00Z", "created_time": "2024-11-06T03:25:00Z",
                "playlist": "Playlist B", "routing_attendee": "Example Host B", "notified": False,
            },
            "part1": {
                "video_id": "vid-1", "title": "2024 11 05 | Example Host B",
                "recording_start": "2024-11-06T01:17:00Z", "created_time": "2024-11-06T03:07:00Z",
                "playlist": "Playlist B", "routing_attendee": "Example Host B", "notified": False,
            },
        }}
        gmail = MagicMock()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "ROUTING_RULES", rules), \
             self.settings(test_mode=False, excluded_recipients=["Global-Excluded@example.com"],
                           part_label="Phần {part}"), \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "gmail_service", return_value=gmail), \
             patch.object(ytmanage, "calendar_service"), patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "get_meeting_code", return_value="abc-defg-hij"), \
             patch.object(ytmanage, "find_calendar_event", return_value=event), \
             redirect_stdout(io.StringIO()):
            ytmanage.notify_pending_uploads(uploaded)
        gmail.users.return_value.messages.return_value.send.assert_called_once()
        raw = gmail.users.return_value.messages.return_value.send.call_args.kwargs["body"]["raw"]
        import base64
        from email import message_from_bytes, policy
        message = message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
        self.assertEqual(message["Bcc"], "guest@example.com, host-b@example.com")
        self.assertIsNone(message["To"])
        self.assertIsNone(message["Cc"])
        body = message.get_content()
        self.assertIn("Phần 1 — 2024 11 05 | Example Host B\nhttps://youtu.be/vid-1\n\n"
                      "Phần 2 — 2024 11 05 | Example Host B\nhttps://youtu.be/vid-2", body)
        self.assertEqual(uploaded["uploads"]["part1"]["notified"], "live")
        self.assertEqual(uploaded["uploads"]["part2"]["notified"], "live")
        self.assertNotIn("notified", uploaded["uploads"]["legacy"])

    def test_per_rule_and_global_recipient_exclusions_by_playlist(self):
        rules = [
            {"attendee": "Example Host A", "playlist_name": "Playlist A", "playlist_id": "id-a",
             "exclude_emails": ["host-b@example.com"]},
            {"attendee": "Example Host B", "playlist_name": "Playlist B", "playlist_id": "id-b",
             "exclude_emails": ["host-a@example.com"]},
        ]
        event_a = {
            "id": "evt-a", "organizer": {"email": "org@example.com"},
            "attendees": [{"email": "host-a@example.com"}, {"email": "host-b@example.com"},
                          {"email": "always-skip@example.com"}, {"email": "member@example.com"}],
        }
        event_b = {**event_a, "id": "evt-b"}
        event_u = {**event_a, "id": "evt-u"}
        uploaded = {"uploads": {
            "fa": {"video_id": "va", "title": "A", "recording_start": "2024-11-05T01:00:00Z",
                   "routing_attendee": "Example Host A", "playlist": "Playlist A", "notified": False},
            "fb": {"video_id": "vb", "title": "B", "recording_start": "2024-11-06T01:00:00Z",
                   "routing_attendee": "Example Host B", "playlist": "Playlist B", "notified": False},
            "fu": {"video_id": "vu", "title": "U", "recording_start": "2024-11-07T01:00:00Z",
                   "playlist": "unsorted", "notified": False},
        }}
        events_by_start = {
            "2024-11-05T01:00:00Z": event_a,
            "2024-11-06T01:00:00Z": event_b,
            "2024-11-07T01:00:00Z": event_u,
        }
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ytmanage, "ROUTING_RULES", rules), \
             self.settings(test_mode=False, excluded_recipients=["always-skip@example.com"]), \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "gmail_service"), patch.object(ytmanage, "calendar_service"), \
             patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "get_meeting_code", return_value="abc-defg-hij"), \
             patch.object(ytmanage, "find_calendar_event",
                          side_effect=lambda _cal, _code, start, _win: events_by_start[start]), \
             patch.object(ytmanage, "send_video_link_email") as send, \
             redirect_stdout(io.StringIO()):
            ytmanage.notify_pending_uploads(uploaded)
        self.assertEqual(send.call_count, 3)
        recipients_by_start = {call.args[2]: call.args[1] for call in send.call_args_list}
        self.assertEqual(recipients_by_start["2024-11-05T01:00:00Z"],
                         ["host-a@example.com", "member@example.com"])
        self.assertEqual(recipients_by_start["2024-11-06T01:00:00Z"],
                         ["host-b@example.com", "member@example.com"])
        self.assertEqual(recipients_by_start["2024-11-07T01:00:00Z"],
                         ["host-a@example.com", "host-b@example.com", "member@example.com"])

    def test_routine_upload_waits_for_whole_batch_before_sending_combined_email(self):
        first = video("first", "2024-11-06T03:07:00Z")
        second = video("second", "2024-11-06T03:25:00Z")
        args = SimpleNamespace(privacy="unlisted")
        with tempfile.TemporaryDirectory() as directory, \
             self.settings(test_mode=False), \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "drive_service"), patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "youtube_service"), patch.object(ytmanage, "gmail_service"), \
             patch.object(ytmanage, "calendar_service"), \
             patch.object(ytmanage, "recording_files", return_value=[first, second]), \
             patch.object(ytmanage, "get_recording_context",
                          side_effect=[({"Example Host A"}, "2024-11-06T01:17:00Z"),
                                       ({"Example Host A"}, "2024-11-06T02:10:00Z"),
                                       ({"Example Host A"}, "2024-11-06T02:10:00Z")]), \
             patch.object(ytmanage, "choose_playlist", return_value=("id-a", "Playlist A")), \
             patch.object(ytmanage, "get_file_stream_from_drive",
                          side_effect=lambda *_: (io.BytesIO(b"x"), {"mimeType": "video/mp4"})), \
             patch.object(ytmanage, "upload_to_youtube_from_stream",
                          side_effect=["yt-1", OSError("interrupted"), "yt-2"]), \
             patch.object(ytmanage, "add_to_playlist"), \
             patch.object(ytmanage, "get_meeting_code", return_value="abc-defg-hij"), \
             patch.object(ytmanage, "find_calendar_event", return_value=self.EVENT), \
             patch.object(ytmanage, "send_video_link_email") as send, \
             redirect_stdout(io.StringIO()):
            ytmanage.save_uploaded({"uploads": {}})
            with self.assertRaisesRegex(OSError, "interrupted"):
                ytmanage.routine_upload(args)
            send.assert_not_called()
            self.assertIs(ytmanage.load_uploaded()["uploads"]["first"]["notified"], False)
            ytmanage.routine_upload(args)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[3], [
                ("2024 11 05 | Example Host A", "https://youtu.be/yt-1"),
                ("2024 11 05 | Example Host A", "https://youtu.be/yt-2"),
            ])
            saved = ytmanage.load_uploaded()["uploads"]
            self.assertEqual(saved["first"]["notified"], "live")
            self.assertEqual(saved["second"]["notified"], "live")

    def test_subject_and_body_templates_come_from_settings(self):
        with self.settings(subject="Day {day}-{month}-{year} ✓", body="Hello {day}/{month}/{year}",
                           part_label="Phần {part}"):
            self.assertEqual(ytmanage.email_subject("2024-11-06T01:30:00Z"), "Day 05-11-2024 ✓")
            self.assertEqual(ytmanage.email_intro("2024-11-06T01:30:00Z"), "Hello 05/11/2024")
            self.assertEqual(ytmanage.email_part_label(2), "Phần 2")

    @staticmethod
    def encode_b64(text: str) -> str:
        import base64
        return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")

    @staticmethod
    def decode_raw_message(raw: str):
        import base64
        from email import message_from_bytes, policy
        return message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)

    def queue_sample_approval(self, directory: str):
        event = {
            **self.EVENT,
            "attendees": [
                {"email": "host@example.com", "organizer": True, "self": True},
                {"email": "other-host@example.com"},
                {"email": "member-a@example.com"},
                {"email": "member-b@example.com"},
            ],
        }
        rules = [
            {"attendee": "hostLogin", "title_name": "Formal Host",
             "playlist_name": "Playlist A", "playlist_id": "id-a",
             "exclude_emails": ["other-host@example.com"]},
        ]
        uploaded = {"uploads": {
            "part1": {
                "video_id": "vid-1", "title": "2024 11 05 | Formal Host",
                "recording_start": "2024-11-06T01:17:00Z", "created_time": "2024-11-06T03:07:00Z",
                "playlist": "Playlist A", "routing_attendee": "hostLogin", "notified": False,
            },
            "part2": {
                "video_id": "vid-2", "title": "2024 11 05 | Formal Host",
                "recording_start": "2024-11-06T02:15:00Z", "created_time": "2024-11-06T03:25:00Z",
                "playlist": "Playlist A", "routing_attendee": "hostLogin", "notified": False,
            },
        }}
        gmail = MagicMock()
        gmail.users.return_value.messages.return_value.send.return_value.execute.return_value = {
            "id": "req-msg-1", "threadId": "thread-1",
        }
        with patch.object(ytmanage, "ROUTING_RULES", rules), \
             self.settings(test_mode=False, require_approval=True, approver_email="owner@example.com",
                           excluded_recipients=["off-calendar-skip@example.com"],
                           part_label="Phần {part}"), \
             patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
             patch.object(ytmanage, "gmail_service", return_value=gmail), \
             patch.object(ytmanage, "calendar_service"), patch.object(ytmanage, "meet_service"), \
             patch.object(ytmanage, "get_meeting_code", return_value="abc-defg-hij"), \
             patch.object(ytmanage, "find_calendar_event", return_value=event), \
             redirect_stdout(io.StringIO()):
            ytmanage.notify_pending_uploads(uploaded)
        return uploaded, gmail

    def test_approval_draft_includes_excluded_emails_recipients_and_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            uploaded, gmail = self.queue_sample_approval(directory)
            send = gmail.users.return_value.messages.return_value.send
            send.assert_called_once()
            draft_msg = self.decode_raw_message(send.call_args.kwargs["body"]["raw"])
            self.assertEqual(draft_msg["To"], "owner@example.com")
            self.assertIsNone(draft_msg["Bcc"])
            self.assertEqual(draft_msg["Subject"], "[APPROVAL REQUIRED] Meeting recording 2024/11/05")
            self.assertEqual(draft_msg["X-GoogleMeet2YouTube"], "approval-request")
            content = draft_msg.get_content()
            self.assertIn(
                "Reply YES on the first line to send this email, or NO to cancel (expires after 7 days).",
                content,
            )
            self.assertIn("Playlist: Playlist A", content)
            self.assertIn("Excluded emails (2 configured; 1 removed from calendar invite):", content)
            self.assertIn("- off-calendar-skip@example.com (configured exclusion)", content)
            self.assertIn("- other-host@example.com (on calendar invite — excluded)", content)
            self.assertIn("Organizer excluded automatically: host@example.com", content)
            self.assertIn("Recipients to be Bcc'd (2):\n- member-a@example.com\n- member-b@example.com", content)
            self.assertIn("Phần 1 — 2024 11 05 | Formal Host\nhttps://youtu.be/vid-1", content)
            self.assertIn("Phần 2 — 2024 11 05 | Formal Host\nhttps://youtu.be/vid-2", content)
            self.assertEqual(uploaded["uploads"]["part1"]["notified"], "awaiting_approval")
            self.assertEqual(uploaded["uploads"]["part2"]["notified"], "awaiting_approval")
            self.assertIn("req-msg-1", uploaded["pending_approvals"])

    def test_yes_reply_sends_frozen_bcc_email_and_clears_pending_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            uploaded, _ = self.queue_sample_approval(directory)
            reply_text = (
                "  Yes!  \n\nSent from my iPhone\n\n"
                "On Wed, Dec 22, 2026 at 5:15 PM Sender <sender@example.com>\n"
                "wrote:\n> NO\n"
            )
            gmail = MagicMock()
            gmail.users.return_value.threads.return_value.get.return_value.execute.return_value = {
                "id": "thread-1",
                "messages": [
                    {"id": "req-msg-1", "payload": {"headers": [{"name": "From", "value": "sender@example.com"}]}},
                    {
                        "id": "reply-1",
                        "payload": {
                            "mimeType": "multipart/alternative",
                            "headers": [{"name": "From", "value": "Project Owner <OWNER@example.com>"}],
                            "parts": [
                                {"mimeType": "text/plain", "body": {"data": self.encode_b64(reply_text)}},
                                {"mimeType": "text/html", "body": {"data": self.encode_b64("<div>Yes!</div>")}},
                            ],
                        },
                    },
                ],
            }
            with patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
                 redirect_stdout(io.StringIO()):
                resolved = ytmanage.check_pending_approvals(uploaded, gmail=gmail)
                again = ytmanage.check_pending_approvals(uploaded, gmail=gmail)
            self.assertEqual(resolved, 1)
            self.assertEqual(again, 0)
            sends = gmail.users.return_value.messages.return_value.send.call_args_list
            self.assertEqual(len(sends), 2)
            mass_msg = self.decode_raw_message(sends[0].kwargs["body"]["raw"])
            self.assertEqual(mass_msg["Bcc"], "member-a@example.com, member-b@example.com")
            self.assertIsNone(mass_msg["To"])
            self.assertIsNone(mass_msg["Cc"])
            self.assertIn("Phần 1 — 2024 11 05 | Formal Host", mass_msg.get_content())
            status_msg = self.decode_raw_message(sends[1].kwargs["body"]["raw"])
            self.assertEqual(status_msg["To"], "owner@example.com")
            self.assertEqual(status_msg["X-GoogleMeet2YouTube"], "approval-status")
            self.assertEqual(sends[1].kwargs["body"]["threadId"], "thread-1")
            self.assertEqual(uploaded["uploads"]["part1"]["notified"], "live")
            self.assertEqual(uploaded["uploads"]["part2"]["notified"], "live")
            self.assertNotIn("pending_approvals", uploaded)

    def test_non_yes_replies_cancel_without_sending_mass_email(self):
        replies = [
            ("text/plain", "no\n\nOn Wed, Dec 22... wrote:\n> YES"),
            ("text/plain", "not"),
            ("text/plain", "Don't send yet"),
            ("text/plain", "\nVào Th 4, 22 thg 12, 2026 <s@example.com>\nđã viết:\n> YES"),
            ("text/html", "<div>No</div><div class='gmail_quote'>YES</div>"),
        ]
        for mime_type, body_text in replies:
            with self.subTest(body_text=body_text), tempfile.TemporaryDirectory() as directory:
                uploaded, _ = self.queue_sample_approval(directory)
                gmail = MagicMock()
                gmail.users.return_value.threads.return_value.get.return_value.execute.return_value = {
                    "id": "thread-1",
                    "messages": [
                        {"id": "req-msg-1", "payload": {"headers": []}},
                        {
                            "id": "reply-no",
                            "payload": {
                                "mimeType": mime_type,
                                "headers": [{"name": "From", "value": "owner@example.com"}],
                                "body": {"data": self.encode_b64(body_text)},
                            },
                        },
                    ],
                }
                with patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
                     redirect_stdout(io.StringIO()):
                    resolved = ytmanage.check_pending_approvals(uploaded, gmail=gmail)
                self.assertEqual(resolved, 1)
                sends = gmail.users.return_value.messages.return_value.send.call_args_list
                self.assertEqual(len(sends), 1)
                only_msg = self.decode_raw_message(sends[0].kwargs["body"]["raw"])
                self.assertEqual(only_msg["X-GoogleMeet2YouTube"], "approval-status")
                self.assertIsNone(only_msg["Bcc"])
                self.assertEqual(uploaded["uploads"]["part1"]["notified"], "rejected")
                self.assertEqual(uploaded["uploads"]["part2"]["notified"], "rejected")
                self.assertNotIn("pending_approvals", uploaded)

    def test_approval_ignores_drafts_auto_replies_own_messages_and_other_senders(self):
        with tempfile.TemporaryDirectory() as directory:
            uploaded, _ = self.queue_sample_approval(directory)
            gmail = MagicMock()
            gmail.users.return_value.threads.return_value.get.return_value.execute.return_value = {
                "id": "thread-1",
                "messages": [
                    {"id": "req-msg-1", "payload": {"headers": [{"name": "From", "value": "owner@example.com"}]}},
                    {
                        "id": "unsent-draft",
                        "labelIds": ["DRAFT"],
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [{"name": "From", "value": "owner@example.com"}],
                            "body": {"data": self.encode_b64("YES")},
                        },
                    },
                    {
                        "id": "vacation-ooo",
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "owner@example.com"},
                                {"name": "Auto-Submitted", "value": "auto-replied"},
                            ],
                            "body": {"data": self.encode_b64("I am out of office")},
                        },
                    },
                    {
                        "id": "wrong-sender",
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [{"name": "From", "value": "someone-else@example.com"}],
                            "body": {"data": self.encode_b64("YES")},
                        },
                    },
                    {
                        "id": "system-note",
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "owner@example.com"},
                                {"name": "X-GoogleMeet2YouTube", "value": "approval-status"},
                            ],
                            "body": {"data": self.encode_b64("YES")},
                        },
                    },
                ],
            }
            with patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
                 redirect_stdout(io.StringIO()):
                resolved = ytmanage.check_pending_approvals(uploaded, gmail=gmail)
            self.assertEqual(resolved, 0)
            gmail.users.return_value.messages.return_value.send.assert_not_called()
            self.assertEqual(uploaded["uploads"]["part1"]["notified"], "awaiting_approval")
            self.assertIn("req-msg-1", uploaded["pending_approvals"])

    def test_latest_approver_reply_wins_when_multiple_replies_exist(self):
        with tempfile.TemporaryDirectory() as directory:
            uploaded, _ = self.queue_sample_approval(directory)
            gmail = MagicMock()
            gmail.users.return_value.threads.return_value.get.return_value.execute.return_value = {
                "id": "thread-1",
                "messages": [
                    {"id": "req-msg-1", "payload": {"headers": []}},
                    {"id": "r1", "payload": {"mimeType": "text/plain",
                                             "headers": [{"name": "From", "value": "owner@example.com"}],
                                             "body": {"data": self.encode_b64("Yes")}}},
                    {"id": "r2", "payload": {"mimeType": "text/plain",
                                             "headers": [{"name": "From", "value": "owner@example.com"}],
                                             "body": {"data": self.encode_b64("No, wait!")}}},
                ],
            }
            with patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(ytmanage.check_pending_approvals(uploaded, gmail=gmail), 1)
            sends = gmail.users.return_value.messages.return_value.send.call_args_list
            self.assertEqual(len(sends), 1)
            self.assertIsNone(self.decode_raw_message(sends[0].kwargs["body"]["raw"])["Bcc"])
            self.assertEqual(uploaded["uploads"]["part1"]["notified"], "rejected")

    def test_deleted_or_errored_thread_does_not_block_other_pending_approvals(self):
        from googleapiclient.errors import HttpError
        with tempfile.TemporaryDirectory() as directory:
            uploaded, _ = self.queue_sample_approval(directory)
            second_approval = {
                **uploaded["pending_approvals"]["req-msg-1"],
                "thread_id": "thread-2",
                "request_message_id": "req-msg-2",
                "file_ids": ["other_file"],
            }
            uploaded["uploads"]["other_file"] = {"video_id": "vid-other", "notified": "awaiting_approval"}
            uploaded["pending_approvals"]["req-msg-2"] = second_approval
            not_found = HttpError(SimpleNamespace(status=404, reason="Not Found"), b"deleted")
            ok_thread = {
                "id": "thread-2",
                "messages": [
                    {"id": "req-msg-2", "payload": {"headers": []}},
                    {"id": "reply-yes", "payload": {"mimeType": "text/plain",
                                                    "headers": [{"name": "From", "value": "owner@example.com"}],
                                                    "body": {"data": self.encode_b64("yes")}}},
                ],
            }
            gmail = MagicMock()
            gmail.users.return_value.threads.return_value.get.return_value.execute.side_effect = [
                not_found, ok_thread,
            ]
            with patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                resolved = ytmanage.check_pending_approvals(uploaded, gmail=gmail)
            self.assertEqual(resolved, 2)
            self.assertEqual(uploaded["uploads"]["part1"]["notified"], "rejected")
            self.assertEqual(uploaded["uploads"]["other_file"]["notified"], "live")
            self.assertNotIn("pending_approvals", uploaded)

    def test_three_line_wrapped_attribution_and_outlook_divider_ignore_quoted_yes(self):
        for body_text in (
            "\nOn Wed, Dec 22, 2026 at 5:18 PM Very Long Organization Name\n"
            "<very.long.sender.address@example.com>\nwrote:\n> YES",
            "\n________________________________\nFrom: Sender <s@example.com>\n\nYES",
        ):
            self.assertEqual(ytmanage.parse_approval_reply(body_text)[0], "rejected")

    def test_approval_expires_after_one_week_without_sending_mass_email(self):
        from datetime import datetime, timedelta, timezone
        with tempfile.TemporaryDirectory() as directory:
            uploaded, _ = self.queue_sample_approval(directory)
            requested_at = datetime(2026, 12, 22, 7, 0, 0, tzinfo=timezone.utc)
            uploaded["pending_approvals"]["req-msg-1"]["requested_at"] = requested_at.isoformat()
            gmail = MagicMock()
            gmail.users.return_value.threads.return_value.get.return_value.execute.return_value = {
                "id": "thread-1",
                "messages": [{"id": "req-msg-1", "payload": {"headers": []}}],
            }
            with patch.object(ytmanage, "UPLOADED_LOG", Path(directory) / "uploaded.json"), \
                 self.settings(require_approval=True, approver_email="owner@example.com",
                               approval_expiry_hours=168), \
                 redirect_stdout(io.StringIO()):
                # 1 second before 7 days: still waiting, not expired
                just_before = requested_at + timedelta(hours=168) - timedelta(seconds=1)
                self.assertEqual(ytmanage.check_pending_approvals(uploaded, gmail=gmail, now=just_before), 0)
                self.assertIn("req-msg-1", uploaded["pending_approvals"])
                self.assertEqual(uploaded["uploads"]["part1"]["notified"], "awaiting_approval")

                # Exactly at 7 days (168 hours): expires without sending mass email
                gmail.reset_mock()
                at_one_week = requested_at + timedelta(hours=168)
                self.assertEqual(ytmanage.check_pending_approvals(uploaded, gmail=gmail, now=at_one_week), 1)

            gmail.users.return_value.threads.return_value.get.assert_not_called()
            sends = gmail.users.return_value.messages.return_value.send.call_args_list
            self.assertEqual(len(sends), 1)
            expiry_notice = self.decode_raw_message(sends[0].kwargs["body"]["raw"])
            self.assertIsNone(expiry_notice["Bcc"])
            self.assertEqual(expiry_notice["To"], "owner@example.com")
            self.assertIn("expired after 7 days", expiry_notice.get_content())
            self.assertEqual(uploaded["uploads"]["part1"]["notified"], "expired")
            self.assertEqual(uploaded["uploads"]["part2"]["notified"], "expired")
            self.assertNotIn("pending_approvals", uploaded)

    def test_settings_validate_email_notifications(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            base = {"timezone": "UTC", "archive_folder": "records", "routing_rules": [],
                    "excluded_participants": []}
            with patch.object(settings, "CONFIG_FILE", config):
                for bad in ({"subject": "{unknown}"}, {"body": 5}, {"part_label": "{unknown}"},
                            {"part_label": 5}, {"enabled": "yes"}, {"event_window_hours": 0},
                            {"approval_expiry_hours": 0}, {"approval_expiry_hours": True},
                            {"approval_expiry_hours": "168"},
                            {"test_recipients": ["nope"]}, {"excluded_recipients": ["nope"]},
                            {"require_approval": "yes"}, {"require_approval": True},
                            {"require_approval": True, "approver_email": "nope"},
                            {"require_approval": True, "approver_email": "bad space@example.com"},
                            {"enabled": True}):
                    config.write_text(json.dumps({**base, "email_notifications": bad}))
                    with self.assertRaises(ValueError):
                        settings.load_settings()
                for bad_rule in (
                    [{"attendee": "Host", "playlist_name": "Talks", "playlist_id": "id-1",
                      "exclude_emails": ["invalid"]}],
                    [{"attendee": "Host", "title_name": "", "playlist_name": "Talks", "playlist_id": "id-1"}],
                    [{"attendee": "Host", "title_name": "   ", "playlist_name": "Talks", "playlist_id": "id-1"}],
                    [{"attendee": "Host", "title_name": 42, "playlist_name": "Talks", "playlist_id": "id-1"}],
                ):
                    config.write_text(json.dumps({**base, "routing_rules": bad_rule}))
                    with self.assertRaises(ValueError):
                        settings.load_settings()
                good_rule = [{"attendee": "hostLogin", "title_name": "Host Display",
                              "playlist_name": "Talks", "playlist_id": "id-1",
                              "exclude_emails": ["skip@example.com"]}]
                good = {"enabled": True, "test_recipients": ["a@example.com"],
                        "excluded_recipients": ["global@example.com"], "part_label": "Part {part}",
                        "require_approval": True, "approver_email": "owner@example.com",
                        "approval_expiry_hours": 168, "event_window_hours": 6}
                config.write_text(json.dumps({**base, "routing_rules": good_rule, "email_notifications": good}))
                loaded = settings.load_settings()
                self.assertEqual(loaded["email_notifications"], good)
                self.assertEqual(loaded["routing_rules"], good_rule)


class MeetArchiveTest(ConfiguredTest):
    def test_analysis_uses_configured_minimum_attendees(self):
        meetings = {("2024-01-02", "10:00", "record/one"): {"Alex", "Sam"}}
        with patch.object(ytmanage, "MINIMUM_ATTENDEES", 2):
            attendees, dates = ytmanage.attendance_by_date(meetings)
        self.assertEqual(dates, {"2024-01-02"})
        self.assertEqual(set(attendees), {"Alex", "Sam"})

    def test_duplicate_archive_folders_are_not_selected_arbitrarily(self):
        files = paginated_resource({None: [
            {"files": [{"id": "first"}], "nextPageToken": "next"},
            {"files": [{"id": "second"}]},
        ]})
        drive = MagicMock()
        drive.files.return_value = files
        with self.assertRaisesRegex(RuntimeError, "Multiple Drive folders"):
            ytmanage.attendance_folder(drive, create=True)
        files.create.assert_not_called()

    def test_recording_is_matched_by_drive_id_across_meet_pages(self):
        records = paginated_resource({None: [
            {"conferenceRecords": [{"name": "unrelated"}], "nextPageToken": "next"},
            {"conferenceRecords": [{"name": "matching"}]},
        ]})
        recordings = paginated_resource({
            "unrelated": [{"recordings": [{"driveDestination": {"file": "other"}}]}],
            "matching": [
                {"recordings": [], "nextPageToken": "next"},
                {"recordings": [{"driveDestination": {"file": "target"},
                                 "startTime": "2024-11-06T04:30:00Z"}]},
            ],
        })
        participants = paginated_resource({"matching": [
            {"participants": [{"signedinUser": {"displayName": "Zoë Müller"}}], "nextPageToken": "next"},
            {"participants": [{"anonymousUser": {"displayName": "Example Host A"}},
                              {"signedinUser": {"displayName": "Example Bot"}}]},
        ]})
        records.recordings.return_value = recordings
        records.participants.return_value = participants
        meet = MagicMock()
        meet.conferenceRecords.return_value = records
        self.assertEqual(ytmanage.get_recording_context(meet, "target"),
                         ({"Zoë Müller", "Example Host A"}, "2024-11-06T04:30:00Z"))
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(ytmanage.get_recording_context(meet, "missing"), (set(), None))
        self.assertIn("using unsorted", error.getvalue())

    def test_archive_preserves_raw_records_sessions_and_utf8_csv(self):
        record = {"name": "conferenceRecords/one", "startTime": "2026-03-08T06:00:00Z",
                  "endTime": "2026-03-08T07:05:00Z", "space": "spaces/example"}
        empty_record = {"name": "conferenceRecords/two", "startTime": "2026-03-09T00:00:00Z"}
        participant = {"name": "conferenceRecords/one/participants/p",
                       "signedinUser": {"displayName": "Zoë Müller", "user": "users/example"},
                       "earliestStartTime": "2026-03-08T06:00:00Z",
                       "latestEndTime": "2026-03-08T07:05:00Z"}
        sessions = [
            {"name": "sessions/1", "startTime": "2026-03-08T06:00:00Z", "endTime": "2026-03-08T06:20:00Z"},
            {"name": "sessions/2", "startTime": "2026-03-08T06:10:00Z", "endTime": "2026-03-08T06:30:00Z"},
            {"name": "sessions/3", "startTime": "2026-03-08T07:00:00Z", "endTime": "2026-03-08T07:05:00Z"},
        ]
        records = paginated_resource({None: [
            {"conferenceRecords": [record], "nextPageToken": "next"},
            {"conferenceRecords": [empty_record]},
        ]})
        participants = paginated_resource({
            record["name"]: [{"participants": [participant]}],
            empty_record["name"]: [{"participants": []}],
        })
        participant_sessions = paginated_resource({participant["name"]: [
            {"participantSessions": sessions[:2], "nextPageToken": "next"},
            {"participantSessions": sessions[2:]},
        ]})
        participants.participantSessions.return_value = participant_sessions
        records.participants.return_value = participants
        meet = MagicMock()
        meet.conferenceRecords.return_value = records
        drive = MagicMock()
        with patch.object(ytmanage, "attendance_folder", return_value="folder"), \
             redirect_stdout(io.StringIO()):
            ytmanage.archive_attendance_records(drive, meet)
        calls = drive.files.return_value.create.call_args_list
        self.assertEqual(len(calls), 2)
        raw_media = calls[0].kwargs["media_body"]
        raw = json.loads(raw_media.getbytes(0, raw_media.size()))
        self.assertEqual(raw["conferenceRecords"][0]["conferenceRecord"], record)
        self.assertEqual(raw["conferenceRecords"][0]["participants"][0]["participant"], participant)
        self.assertEqual(raw["conferenceRecords"][0]["participants"][0]["sessions"], sessions)
        self.assertEqual(raw["conferenceRecords"][1]["conferenceRecord"], empty_record)
        csv_media = calls[1].kwargs["media_body"]
        csv_bytes = csv_media.getbytes(0, csv_media.size())
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["Participant Name"], "Zoë Müller")
        self.assertEqual(rows[0]["Duration (min)"], "35")
        self.assertEqual(rows[0]["Conference Record"], record["name"])
        self.assertEqual(rows[1]["Participant Name"], "N/A")

    def test_incomplete_or_zero_length_sessions_are_not_misreported(self):
        self.assertEqual(ytmanage.participant_duration_minutes([]), "")
        self.assertEqual(ytmanage.participant_duration_minutes([{"startTime": "2024-11-01T05:00:00Z"}]), "")
        self.assertEqual(ytmanage.participant_duration_minutes([
            {"startTime": "2024-11-01T05:00:00Z", "endTime": "2024-11-01T05:00:00Z"}
        ]), "0")

    def test_analysis_aggregates_unique_names_across_paginated_snapshots(self):
        first = (
            "Meeting Date (EST),Start Time,Participant Name\n"
            "2024-11-05,20:00,Alice\n,,Bob\n,,Bob\n,,Sample\n"
            "2024-11-08,09:00,Alone\n,,Another\n"
            "2024-11-08,09:30,Third\n,,Fourth\n"
        ).encode("utf-8-sig")
        second = (
            "Meeting Date (EST),Start Time,Participant Name,Conference Record\n"
            "2024-11-05,20:00,Alice,conferenceRecords/one\n,,Dan,\n"
            "2024-11-09,20:00,Eve,conferenceRecords/two\n,,Frank,\n,,George,\n,,Helen,\n"
        ).encode("utf-8")
        files = paginated_resource({None: [
            {"files": [{"id": "one", "name": "attendance_one.csv"}], "nextPageToken": "next"},
            {"files": [{"id": "two", "name": "attendance_two.csv"}]},
        ]})
        files.get_media.side_effect = lambda fileId, **_: {"one": first, "two": second}[fileId]
        drive = MagicMock()
        drive.files.return_value = files

        class FakeDownloader:
            def __init__(self, target, request):
                self.target, self.data = target, request

            def next_chunk(self):
                self.target.write(self.data)
                return None, True

        with patch.object(ytmanage, "drive_service", return_value=drive), \
             patch.object(ytmanage, "attendance_folder", return_value="folder"), \
             patch.object(ytmanage, "MediaIoBaseDownload", FakeDownloader), \
             patch.object(ytmanage, "attendance_chart") as chart, \
             patch.object(ytmanage.plt, "close"), redirect_stdout(io.StringIO()):
            ytmanage.analyze_attendance_archive(SimpleNamespace(upload=False))
        groups, start, end, total = chart.call_args.args
        self.assertEqual((start, end, total), ("2024-11-05", "2024-11-09", 2))
        self.assertEqual(set(groups[1]), {"Alice", "Bob", "Sample", "Dan", "Eve", "Frank", "George", "Helen"})
        self.assertIn("nextPageToken", files.list.call_args.kwargs["fields"])

    def test_malformed_attendance_rows_fail_explicitly(self):
        with self.assertRaisesRegex(ValueError, "before the first meeting date"):
            ytmanage.collect_attendance_meetings(
                b"Meeting Date (EST),Start Time,Participant Name\n,,Alice\n", "bad.csv", {}
            )

    def test_ambiguous_legacy_meeting_is_not_assigned_to_the_wrong_record(self):
        meetings = {
            ("2024-11-05", "20:00", ""): {"Alice"},
            ("2024-11-05", "20:00", "record/one"): {"Bob"},
            ("2024-11-05", "20:00", "record/two"): {"Carol"},
        }
        with self.assertRaisesRegex(ValueError, "matches multiple conference records"):
            ytmanage.attendance_by_date(meetings)


class AuthenticationTest(unittest.TestCase):
    def test_revoked_credentials_never_open_browser_in_unattended_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / "token.json"
            secret = Path(directory) / "client_secret.json"
            token.write_text("{}")
            secret.write_text("{}")
            expired = MagicMock(expired=True, valid=False, refresh_token="refresh")
            expired.refresh.side_effect = RefreshError("revoked")
            renewed = MagicMock(valid=True)
            renewed.to_json.return_value = "{}"
            flow = MagicMock()
            flow.run_local_server.return_value = renewed
            with patch.object(auth, "TOKEN", token), patch.object(auth, "CLIENT_SECRET", secret), \
                 patch.object(auth.Credentials, "from_authorized_user_file", return_value=expired), \
                 patch.object(auth.InstalledAppFlow, "from_client_secrets_file", return_value=flow):
                with self.assertRaisesRegex(SystemExit, "Authentication refresh failed"):
                    auth.get_credentials(interactive=False)
                flow.run_local_server.assert_not_called()
                self.assertIs(auth.get_credentials(interactive=True), renewed)
                flow.run_local_server.assert_called_once()
                self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)

    def test_token_missing_a_required_scope_forces_reauthorization(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / "token.json"
            token.write_text(json.dumps({"scopes": auth.SCOPES[:-1]}))
            with patch.object(auth, "TOKEN", token):
                self.assertTrue(auth.token_lacks_scopes())
                with self.assertRaisesRegex(SystemExit, "Authentication required"):
                    auth.get_credentials(interactive=False)
                token.write_text(json.dumps({"scopes": auth.SCOPES}))
                self.assertFalse(auth.token_lacks_scopes())

    def test_settings_validate_required_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            example = {
                "timezone": "UTC", "archive_folder": "records",
                "routing_rules": [{"attendee": "Host", "playlist_name": "Talks",
                                   "playlist_id": "REPLACE_WITH_PLAYLIST_ID"}],
                "excluded_participants": [],
            }
            config.write_text(json.dumps(example))
            with patch.object(settings, "CONFIG_FILE", config):
                with self.assertRaisesRegex(ValueError, "Replace the example"):
                    settings.load_settings()
                example["routing_rules"][0]["playlist_id"] = "sample-id"
                example["routing_rules"].append(
                    {"attendee": "Another Host", "playlist_name": "Talks", "playlist_id": "sample-id"}
                )
                config.write_text(json.dumps(example))
                self.assertEqual(settings.load_settings(), example)
                example["routing_rules"][1]["playlist_id"] = "different-id"
                config.write_text(json.dumps(example))
                with self.assertRaisesRegex(ValueError, "consistent IDs"):
                    settings.load_settings()


if __name__ == "__main__":
    unittest.main()
