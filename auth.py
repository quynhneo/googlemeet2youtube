from __future__ import annotations

import json
import tempfile
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from settings import DATA_DIR

CLIENT_SECRET = DATA_DIR / "client_secret.json"
TOKEN = DATA_DIR / "token.json"
UPLOADED_LOG = DATA_DIR / "uploaded.json"

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/meetings.space.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]


def token_lacks_scopes() -> bool:
    """True when the stored token records granted scopes that omit a required one."""
    try:
        granted = json.loads(TOKEN.read_text(encoding="utf-8")).get("scopes")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(granted, list) and not set(SCOPES) <= set(granted)


def get_credentials(interactive: bool = True) -> Credentials:
    creds = None
    if TOKEN.exists() and not token_lacks_scopes():
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as exc:
            if not interactive:
                raise SystemExit("Authentication refresh failed. Run 'python ytmanage.py auth' interactively.") from exc
            creds = None
    elif creds and creds.valid:
        return creds
    if not creds or not creds.valid:
        if not interactive:
            raise SystemExit("Authentication required. Run 'python ytmanage.py auth' interactively.")
        if not CLIENT_SECRET.exists():
            raise SystemExit(f"Missing {CLIENT_SECRET.name}. See README.md for setup.")
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
        creds = flow.run_local_server(port=0)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=TOKEN.parent,
                                         prefix=".token-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(creds.to_json())
        temporary_path.replace(TOKEN)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return creds


def drive_service(interactive: bool = True):
    return build("drive", "v3", credentials=get_credentials(interactive=interactive))


def youtube_service(interactive: bool = True):
    return build("youtube", "v3", credentials=get_credentials(interactive=interactive))


def meet_service(interactive: bool = True):
    return build("meet", "v2", credentials=get_credentials(interactive=interactive))


def calendar_service(interactive: bool = True):
    return build("calendar", "v3", credentials=get_credentials(interactive=interactive))


def gmail_service(interactive: bool = True):
    return build("gmail", "v1", credentials=get_credentials(interactive=interactive))
