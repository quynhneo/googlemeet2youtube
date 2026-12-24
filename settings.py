"""Load private settings from outside the source checkout."""
import json
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get(
    "GOOGLEMEET2YOUTUBE_HOME", Path.home() / ".config" / "googlemeet2youtube"
)).expanduser()
CONFIG_FILE = DATA_DIR / "config.json"


def load_settings():
    if not CONFIG_FILE.is_file():
        return None
    settings = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    if not isinstance(settings, dict):
        raise ValueError(f"{CONFIG_FILE} must contain a JSON object.")
    if not all(isinstance(settings.get(key), str) and settings[key]
               for key in ("timezone", "archive_folder")):
        raise ValueError("Configuration requires nonempty timezone and archive_folder strings.")
    rules = settings.get("routing_rules")
    if not isinstance(rules, list) or any(
        not isinstance(rule, dict) or any(
            not isinstance(rule.get(key), str) or not rule[key]
            for key in ("attendee", "playlist_name", "playlist_id")
        ) for rule in rules
    ):
        raise ValueError("routing_rules must be a list of attendee, playlist_name, and playlist_id objects.")
    for rule in rules:
        if "title_name" in rule and (
            not isinstance(rule["title_name"], str) or not rule["title_name"].strip()
        ):
            raise ValueError("routing_rules title_name must be a nonempty string.")
        rule_excluded = rule.get("exclude_emails", [])
        if not isinstance(rule_excluded, list) or any(
            not isinstance(address, str) or "@" not in address for address in rule_excluded
        ):
            raise ValueError("routing_rules exclude_emails must be a list of email addresses.")
    excluded = settings.get("excluded_participants")
    if not isinstance(excluded, list) or any(not isinstance(name, str) for name in excluded):
        raise ValueError("excluded_participants must be a list of names.")
    minimum = settings.get("minimum_attendees", 4)
    if not isinstance(minimum, int) or isinstance(minimum, bool) or minimum < 1:
        raise ValueError("minimum_attendees must be a positive integer.")
    notifications = settings.get("email_notifications", {})
    if not isinstance(notifications, dict):
        raise ValueError("email_notifications must be an object.")
    for key in ("enabled", "test_mode", "require_approval"):
        if not isinstance(notifications.get(key, False), bool):
            raise ValueError(f"email_notifications.{key} must be true or false.")
    approver = notifications.get("approver_email", "")
    if not isinstance(approver, str) or (
        approver and ("@" not in approver.strip() or " " in approver.strip())
    ):
        raise ValueError("email_notifications.approver_email must be an email address.")
    if notifications.get("require_approval") and not approver.strip():
        raise ValueError("email_notifications.approver_email is required while require_approval is on.")
    for key in ("test_recipients", "excluded_recipients"):
        addresses = notifications.get(key, [])
        if not isinstance(addresses, list) or any(
            not isinstance(address, str) or "@" not in address for address in addresses
        ):
            raise ValueError(f"email_notifications.{key} must be a list of email addresses.")
    recipients = notifications.get("test_recipients", [])
    for key in ("subject", "body"):
        template = notifications.get(key, "")
        if not isinstance(template, str):
            raise ValueError(f"email_notifications.{key} must be a string.")
        try:
            template.format(day="01", month="01", year="2000")
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(
                f"email_notifications.{key} may only use the {{day}}, {{month}} and {{year}} placeholders."
            ) from exc
    part_label = notifications.get("part_label", "")
    if not isinstance(part_label, str):
        raise ValueError("email_notifications.part_label must be a string.")
    try:
        part_label.format(part=1)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError("email_notifications.part_label may only use the {part} placeholder.") from exc
    window = notifications.get("event_window_hours", 6)
    if not isinstance(window, int) or isinstance(window, bool) or not 1 <= window <= 24:
        raise ValueError("email_notifications.event_window_hours must be an integer from 1 to 24.")
    expiry = notifications.get("approval_expiry_hours", 168)
    if not isinstance(expiry, int) or isinstance(expiry, bool) or expiry < 1:
        raise ValueError("email_notifications.approval_expiry_hours must be a positive integer.")
    if notifications.get("test_mode", True) and notifications.get("enabled") and not recipients:
        raise ValueError("email_notifications.test_recipients is required while test_mode is on.")
    playlist_ids = {}
    for rule in rules:
        name, playlist_id = rule["playlist_name"], rule["playlist_id"]
        if name == "unsorted" or (name in playlist_ids and playlist_ids[name] != playlist_id):
            raise ValueError("Routing playlists must have consistent IDs and cannot be named 'unsorted'.")
        playlist_ids[name] = playlist_id
    if any(rule["playlist_id"].startswith("REPLACE_") for rule in rules):
        raise ValueError("Replace the example playlist ID before running the application.")
    return settings
