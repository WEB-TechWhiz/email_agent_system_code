"""
tools/gmail_tools.py
====================
Thin, well-typed wrappers around the Gmail REST API.
Handles auth, rate-limit retries, and label management.
"""

from __future__ import annotations

import base64
import json
import time
import logging
from email.mime.text import MIMEText
from typing import Any, Optional

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from tenacity import retry, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.labels",
    "https://www.googleapis.com/auth/gmail.send",
]

# ─────────────────────────────────────────────
# Auth
# ─────────────────────────────────────────────

def get_gmail_service(token_path: str = "token.json", credentials_path: str = "credentials.json"):
    """Authenticate and return a Gmail API service object."""
    creds = None
    import os
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w") as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


# ─────────────────────────────────────────────
# Email Fetching
# ─────────────────────────────────────────────

class GmailTools:
    """Gmail API operations used by all agents."""

    def __init__(self, service):
        self.service = service
        self._label_cache: dict[str, str] = {}

    # ── read ──────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def get_message(self, message_id: str, user_id: str = "me") -> dict[str, Any]:
        """Fetch a full message payload by ID."""
        return (
            self.service.users()
            .messages()
            .get(userId=user_id, id=message_id, format="full")
            .execute()
        )

    def extract_body(self, message: dict) -> tuple[str, str]:
        """Return (html_body, plain_body) from a Gmail message payload."""
        html_body, plain_body = "", ""
        payload = message.get("payload", {})

        def _walk(part):
            nonlocal html_body, plain_body
            mime = part.get("mimeType", "")
            data = part.get("body", {}).get("data", "")
            if data:
                decoded = base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
                if mime == "text/html":
                    html_body = decoded
                elif mime == "text/plain":
                    plain_body = decoded
            for sub in part.get("parts", []):
                _walk(sub)

        _walk(payload)
        return html_body, plain_body

    def get_headers(self, message: dict) -> dict[str, str]:
        """Extract common headers as a flat dict."""
        raw_headers = message.get("payload", {}).get("headers", [])
        keep = {"From", "To", "Cc", "Subject", "Date", "Message-ID"}
        return {h["name"]: h["value"] for h in raw_headers if h["name"] in keep}

    # ── labels ────────────────────────────────

    def get_or_create_label(self, name: str, user_id: str = "me") -> str:
        """Return label ID, creating the label if it does not exist."""
        if name in self._label_cache:
            return self._label_cache[name]

        existing = self.service.users().labels().list(userId=user_id).execute()
        for lbl in existing.get("labels", []):
            self._label_cache[lbl["name"]] = lbl["id"]

        if name not in self._label_cache:
            body = {
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            }
            created = self.service.users().labels().create(userId=user_id, body=body).execute()
            self._label_cache[name] = created["id"]
            logger.info("Created Gmail label: %s -> %s", name, created["id"])

        return self._label_cache[name]

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def apply_labels(
        self,
        message_id: str,
        add_labels: list[str],
        remove_labels: list[str] | None = None,
        user_id: str = "me",
    ) -> dict:
        """Add/remove labels on a message. Labels are name strings, not IDs."""
        add_ids    = [self.get_or_create_label(l) for l in (add_labels or [])]
        remove_ids = [self.get_or_create_label(l) for l in (remove_labels or [])]

        body = {
            "addLabelIds":    add_ids,
            "removeLabelIds": remove_ids,
        }
        result = (
            self.service.users()
            .messages()
            .modify(userId=user_id, id=message_id, body=body)
            .execute()
        )
        logger.info("Labels applied to %s: +%s -%s", message_id, add_labels, remove_labels)
        return result

    def archive_message(self, message_id: str, user_id: str = "me") -> dict:
        """Remove INBOX label (archive without deleting)."""
        return self.apply_labels(message_id, add_labels=[], remove_labels=["INBOX"])

    # ── drafts ────────────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def create_draft(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: Optional[str] = None,
        user_id: str = "me",
    ) -> dict:
        """Save an email as a Gmail draft. Returns the draft object."""
        mime = MIMEText(body, "plain")
        mime["to"]      = to
        mime["subject"] = subject

        raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
        draft_body: dict[str, Any] = {"message": {"raw": raw}}
        if thread_id:
            draft_body["message"]["threadId"] = thread_id

        result = self.service.users().drafts().create(userId=user_id, body=draft_body).execute()
        logger.info("Draft created: %s", result.get("id"))
        return result

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def send_draft(self, draft_id: str, user_id: str = "me") -> dict:
        """Send a previously created draft by its ID."""
        result = (
            self.service.users()
            .drafts()
            .send(userId=user_id, body={"id": draft_id})
            .execute()
        )
        logger.info("Draft %s sent -> messageId=%s", draft_id, result.get("id"))
        return result

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def send_message(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: Optional[str] = None,
        user_id: str = "me",
    ) -> dict:
        """Send an email immediately (no draft step)."""
        mime = MIMEText(body, "plain")
        mime["to"]      = to
        mime["subject"] = subject
        raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
        msg: dict[str, Any] = {"raw": raw}
        if thread_id:
            msg["threadId"] = thread_id

        result = self.service.users().messages().send(userId=user_id, body=msg).execute()
        logger.info("Message sent: %s", result.get("id"))
        return result

    # ── watch (webhook setup) ─────────────────

    def setup_watch(self, topic_name: str, user_id: str = "me") -> dict:
        """
        Register a Gmail push notification to a Cloud Pub/Sub topic.
        topic_name format: 'projects/<project>/topics/<topic>'
        """
        body = {
            "labelIds": ["INBOX"],
            "topicName": topic_name,
        }
        return self.service.users().watch(userId=user_id, body=body).execute()
