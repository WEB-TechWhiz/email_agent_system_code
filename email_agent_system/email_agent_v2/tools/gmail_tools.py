"""
tools/gmail_tools.py  ·  v2 (hardened)
=======================================

Adds three new methods over v1:

  get_new_message_ids_since(history_id)
      Uses the Gmail History API to return only the messageIds added to INBOX
      since the given historyId. This is what _process_new_messages() calls
      rather than polling the full inbox.

  get_parsed_email(message_id)
      Fetches the raw Gmail message, extracts headers + body, and returns a
      fully populated RawEmail Pydantic object ready to enter the pipeline.

  renew_watch(topic_name)
      Re-registers the Gmail push notification subscription (watch() expires
      after 7 days). Returns (new_history_id, expiration_ms).

Phase 1 — I2
"""

from __future__ import annotations

import base64
import logging
import re
import time
from datetime import datetime
from email.mime.text import MIMEText
from typing import Any, Optional

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from tenacity import retry, stop_after_attempt, wait_exponential

from core.schemas import RawEmail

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
    import os
    creds = None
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
# Gmail Tools
# ─────────────────────────────────────────────

class GmailTools:
    """Gmail API operations used by all agents."""

    def __init__(self, service):
        self.service = service
        self._label_cache: dict[str, str] = {}

    # ── Read ──────────────────────────────────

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
        keep = {"From", "To", "Cc", "Subject", "Date", "Message-ID",
                "Reply-To", "In-Reply-To", "DKIM-Signature", "Received-SPF"}
        return {h["name"]: h["value"] for h in raw_headers if h["name"] in keep}

    # ── NEW: History-based fetch (I2 — Phase 1) ───────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def get_new_message_ids_since(
        self, history_id: str, user_id: str = "me"
    ) -> list[str]:
        """
        Return the list of Gmail messageIds added to INBOX since `history_id`.

        Uses users.history.list(startHistoryId=..., historyTypes=["messageAdded"])
        to fetch only new messages — not the full inbox.  This is the correct
        approach for webhook-driven incremental processing.

        Returns an empty list if there are no new messages or if the historyId
        has expired (Google keeps history for ~7 days).
        """
        msg_ids: list[str] = []
        page_token = None

        try:
            while True:
                kwargs: dict[str, Any] = {
                    "userId":         user_id,
                    "startHistoryId": history_id,
                    "historyTypes":   ["messageAdded"],
                    "labelId":        "INBOX",
                }
                if page_token:
                    kwargs["pageToken"] = page_token

                response = self.service.users().history().list(**kwargs).execute()
                history_items = response.get("history", [])

                for item in history_items:
                    for added in item.get("messagesAdded", []):
                        mid = added.get("message", {}).get("id")
                        labels = added.get("message", {}).get("labelIds", [])
                        # Only process messages that are still in INBOX
                        if mid and "INBOX" in labels:
                            msg_ids.append(mid)

                page_token = response.get("nextPageToken")
                if not page_token:
                    break

        except HttpError as exc:
            if exc.resp.status == 404:
                # historyId has expired — caller should do a full resync
                logger.warning(
                    "[GmailTools] historyId %s expired (404). Returning empty list.", history_id
                )
            else:
                raise

        # Deduplicate (same ID can appear in multiple history items)
        seen: set[str] = set()
        unique: list[str] = []
        for mid in msg_ids:
            if mid not in seen:
                seen.add(mid)
                unique.append(mid)

        logger.info(
            "[GmailTools] get_new_message_ids_since(%s) → %d new message(s)",
            history_id, len(unique),
        )
        return unique

    # ── NEW: Parse email into RawEmail schema (I2 — Phase 1) ─────

    def get_parsed_email(self, message_id: str, user_id: str = "me") -> RawEmail:
        """
        Fetch a Gmail message by ID and return a fully constructed RawEmail.

        Extracts all fields needed by the pipeline including:
        - sender, recipients, subject, date
        - body_html / body_text
        - DKIM / SPF pass/fail (from Authentication-Results header)
        - reply_to, in_reply_to (for thread detection)
        - attachments (list of filenames)
        - gmail_labels
        """
        raw_msg = self.get_message(message_id, user_id=user_id)
        headers = self.get_headers(raw_msg)
        html_body, plain_body = self.extract_body(raw_msg)

        # ── Parse authentication results ──────────────────────────
        dkim_pass, spf_pass = self._parse_auth_results(raw_msg)

        # ── Parse date ────────────────────────────────────────────
        date_str = headers.get("Date", "")
        try:
            from email.utils import parsedate_to_datetime
            parsed_date = parsedate_to_datetime(date_str)
        except Exception:
            parsed_date = datetime.utcnow()

        # ── Sender / recipients ───────────────────────────────────
        sender    = self._extract_email_address(headers.get("From", ""))
        to_raw    = headers.get("To", "")
        cc_raw    = headers.get("Cc", "")
        recipients = [
            self._extract_email_address(a)
            for a in (to_raw + "," + cc_raw).split(",")
            if a.strip()
        ]

        # ── Reply headers ─────────────────────────────────────────
        reply_to    = self._extract_email_address(headers.get("Reply-To", "")) or None
        in_reply_to = headers.get("In-Reply-To", "").strip() or None

        # ── Attachments ───────────────────────────────────────────
        attachments = self._extract_attachment_names(raw_msg)

        return RawEmail(
            message_id    = message_id,
            thread_id     = raw_msg.get("threadId", ""),
            sender        = sender,
            recipients    = recipients,
            subject       = headers.get("Subject", "(No Subject)"),
            body_html     = html_body,
            body_text     = plain_body or None,
            date          = parsed_date,
            gmail_labels  = raw_msg.get("labelIds", []),
            attachments   = attachments,
            reply_to      = reply_to,
            in_reply_to   = in_reply_to,
            dkim_pass     = dkim_pass,
            spf_pass      = spf_pass,
        )

    # ── NEW: Watch renewal (I2 — Phase 1) ─────────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def renew_watch(self, topic_name: str, user_id: str = "me") -> dict[str, Any]:
        """
        Re-register Gmail push notifications to a Cloud Pub/Sub topic.

        Gmail watch() subscriptions expire after exactly 7 days, so this
        must be called every ≤6 days to avoid missing webhook events.
        Returns the watch response containing historyId and expiration.

        topic_name format: 'projects/<project>/topics/<topic>'
        """
        body = {
            "labelIds": ["INBOX"],
            "topicName": topic_name,
        }
        result = self.service.users().watch(userId=user_id, body=body).execute()
        exp_ms = int(result.get("expiration", 0))
        exp_dt = datetime.utcfromtimestamp(exp_ms / 1000).isoformat() if exp_ms else "unknown"
        logger.info(
            "[GmailTools] Watch renewed: historyId=%s expiration=%s",
            result.get("historyId"), exp_dt,
        )
        return result

    # ── Legacy watch setup ────────────────────────────────────────

    def setup_watch(self, topic_name: str, user_id: str = "me") -> dict:
        """
        Register a Gmail push notification to a Cloud Pub/Sub topic.
        topic_name format: 'projects/<project>/topics/<topic>'
        Alias for renew_watch() — use renew_watch() for explicit renewals.
        """
        return self.renew_watch(topic_name, user_id=user_id)

    # ── Labels ────────────────────────────────────────────────────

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

    # ── Drafts ────────────────────────────────────────────────────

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

    # ── Private helpers ───────────────────────────────────────────

    @staticmethod
    def _extract_email_address(raw: str) -> str:
        """Extract 'user@domain.com' from 'Display Name <user@domain.com>'."""
        if not raw:
            return ""
        match = re.search(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", raw)
        return match.group(0) if match else raw.strip()

    @staticmethod
    def _parse_auth_results(message: dict) -> tuple[bool, bool]:
        """
        Attempt to determine DKIM and SPF pass/fail from Gmail message headers.
        Gmail encodes authentication results in the 'Authentication-Results'
        or 'ARC-Authentication-Results' header.
        """
        headers = {
            h["name"]: h["value"]
            for h in message.get("payload", {}).get("headers", [])
        }
        auth_str = (
            headers.get("Authentication-Results", "")
            + " "
            + headers.get("ARC-Authentication-Results", "")
        ).lower()

        dkim_pass = "dkim=pass" in auth_str
        spf_pass  = "spf=pass"  in auth_str

        # If no auth header present at all, default to True (not penalise legitimate
        # simple senders that don't publish DKIM/SPF — the ThreatScanner will flag
        # genuine threats through the scam keyword path instead).
        if not auth_str.strip():
            dkim_pass = True
            spf_pass  = True

        return dkim_pass, spf_pass

    @staticmethod
    def _extract_attachment_names(message: dict) -> list[str]:
        """Traverse the MIME tree and collect attachment filenames."""
        names: list[str] = []

        def _walk(part: dict) -> None:
            disposition = part.get("headers", [])
            mime   = part.get("mimeType", "")
            body   = part.get("body", {})
            fname  = part.get("filename", "")
            if fname:
                names.append(fname)
            for sub in part.get("parts", []):
                _walk(sub)

        payload = message.get("payload", {})
        _walk(payload)
        return names
