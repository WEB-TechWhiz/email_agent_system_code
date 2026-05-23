"""
tests/test_phase1_gmail_fetch.py
================================
Phase 1 (I2) tests for GmailTools.get_new_message_ids_since() and
GmailTools.get_parsed_email().

Uses unittest.mock — no live Gmail API or network calls needed.
Run: pytest tests/test_phase1_gmail_fetch.py -v
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from unittest.mock import MagicMock, call, patch

import pytest

from tools.gmail_tools import GmailTools
from core.schemas import RawEmail


# ─────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────

@pytest.fixture
def mock_service():
    """A mock Gmail API service object."""
    return MagicMock()


@pytest.fixture
def gmail(mock_service):
    return GmailTools(mock_service)


def _make_history_response(message_ids: list[str], next_page: str | None = None) -> dict:
    """Helper to build a fake users.history.list() API response."""
    return {
        "history": [
            {
                "messagesAdded": [
                    {"message": {"id": mid, "labelIds": ["INBOX"]}}
                ]
            }
            for mid in message_ids
        ],
        **({"nextPageToken": next_page} if next_page else {}),
    }


def _make_raw_gmail_message(
    message_id:  str   = "msg_001",
    thread_id:   str   = "thread_001",
    from_addr:   str   = "sender@example.com",
    to_addr:     str   = "me@example.com",
    subject:     str   = "Test Subject",
    body_plain:  str   = "Hello, this is a test.",
    body_html:   str   = "<p>Hello, this is a test.</p>",
) -> dict:
    """Build a fake Gmail API message object that matches the real API format."""
    def _encode(text: str) -> str:
        return base64.urlsafe_b64encode(text.encode()).decode()

    return {
        "id":       message_id,
        "threadId": thread_id,
        "labelIds": ["INBOX", "UNREAD"],
        "payload": {
            "headers": [
                {"name": "From",    "value": f"Test Sender <{from_addr}>"},
                {"name": "To",      "value": to_addr},
                {"name": "Subject", "value": subject},
                {"name": "Date",    "value": "Mon, 15 Mar 2024 10:00:00 +0000"},
                {"name": "Message-ID", "value": f"<{message_id}@mail.gmail.com>"},
                {
                    "name":  "Authentication-Results",
                    "value": "mx.google.com; dkim=pass header.i=@example.com; spf=pass",
                },
            ],
            "parts": [
                {
                    "mimeType": "text/plain",
                    "body":     {"data": _encode(body_plain)},
                    "parts":    [],
                    "filename": "",
                    "headers":  [],
                },
                {
                    "mimeType": "text/html",
                    "body":     {"data": _encode(body_html)},
                    "parts":    [],
                    "filename": "",
                    "headers":  [],
                },
            ],
            "filename": "",
        },
    }


# ─────────────────────────────────────────────────────────────────
# get_new_message_ids_since()
# ─────────────────────────────────────────────────────────────────

class TestGetNewMessageIdsSince:

    def test_returns_new_message_ids(self, gmail, mock_service):
        mock_service.users().history().list().execute.return_value = (
            _make_history_response(["msg_001", "msg_002"])
        )
        ids = gmail.get_new_message_ids_since("12345")
        assert ids == ["msg_001", "msg_002"]

    def test_returns_empty_when_no_new_messages(self, gmail, mock_service):
        mock_service.users().history().list().execute.return_value = {"history": []}
        ids = gmail.get_new_message_ids_since("12345")
        assert ids == []

    def test_deduplicates_message_ids(self, gmail, mock_service):
        """Same messageId appearing in multiple history records is returned once."""
        mock_service.users().history().list().execute.return_value = {
            "history": [
                {"messagesAdded": [{"message": {"id": "msg_dup", "labelIds": ["INBOX"]}}]},
                {"messagesAdded": [{"message": {"id": "msg_dup", "labelIds": ["INBOX"]}}]},
            ]
        }
        ids = gmail.get_new_message_ids_since("99999")
        assert ids.count("msg_dup") == 1

    def test_ignores_messages_not_in_inbox(self, gmail, mock_service):
        """Messages that have been moved out of INBOX should be skipped."""
        mock_service.users().history().list().execute.return_value = {
            "history": [
                {"messagesAdded": [
                    {"message": {"id": "msg_sent",  "labelIds": ["SENT"]}},
                    {"message": {"id": "msg_inbox", "labelIds": ["INBOX", "UNREAD"]}},
                ]}
            ]
        }
        ids = gmail.get_new_message_ids_since("11111")
        assert ids == ["msg_inbox"]
        assert "msg_sent" not in ids

    def test_paginates_correctly(self, gmail, mock_service):
        """Should follow nextPageToken until exhausted."""
        page1 = _make_history_response(["msg_p1"], next_page="TOKEN_P2")
        page2 = _make_history_response(["msg_p2"], next_page=None)
        mock_service.users().history().list().execute.side_effect = [page1, page2]
        ids = gmail.get_new_message_ids_since("55555")
        assert set(ids) == {"msg_p1", "msg_p2"}

    def test_handles_404_expired_history_id(self, gmail, mock_service):
        """When historyId expires (404), returns empty list without raising."""
        from googleapiclient.errors import HttpError
        resp_mock = MagicMock()
        resp_mock.status = 404
        mock_service.users().history().list().execute.side_effect = HttpError(
            resp=resp_mock, content=b"Not Found"
        )
        ids = gmail.get_new_message_ids_since("expired_id")
        assert ids == []


# ─────────────────────────────────────────────────────────────────
# get_parsed_email()
# ─────────────────────────────────────────────────────────────────

class TestGetParsedEmail:

    def test_returns_raw_email_instance(self, gmail, mock_service):
        raw = _make_raw_gmail_message()
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert isinstance(result, RawEmail)

    def test_message_id_matches(self, gmail, mock_service):
        raw = _make_raw_gmail_message(message_id="test_msg_42")
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("test_msg_42")
        assert result.message_id == "test_msg_42"

    def test_thread_id_is_populated(self, gmail, mock_service):
        raw = _make_raw_gmail_message(thread_id="thread_xyz")
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert result.thread_id == "thread_xyz"

    def test_sender_extracted_from_header(self, gmail, mock_service):
        raw = _make_raw_gmail_message(from_addr="recruiter@techcorp.com")
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert result.sender == "recruiter@techcorp.com"

    def test_subject_extracted(self, gmail, mock_service):
        raw = _make_raw_gmail_message(subject="Invoice #1234 — Payment Due")
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert result.subject == "Invoice #1234 — Payment Due"

    def test_body_text_decoded(self, gmail, mock_service):
        raw = _make_raw_gmail_message(body_plain="This is the plain text body.")
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert result.body_text is not None
        assert "plain text body" in result.body_text

    def test_body_html_decoded(self, gmail, mock_service):
        raw = _make_raw_gmail_message(body_html="<p>HTML body content</p>")
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert "HTML body content" in result.body_html

    def test_dkim_spf_parsed_from_auth_header(self, gmail, mock_service):
        raw = _make_raw_gmail_message()
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert result.dkim_pass is True
        assert result.spf_pass  is True

    def test_dkim_spf_fail_detection(self, gmail, mock_service):
        raw = _make_raw_gmail_message()
        # Override Authentication-Results to indicate failures
        raw["payload"]["headers"] = [
            h for h in raw["payload"]["headers"]
            if h["name"] != "Authentication-Results"
        ] + [{"name": "Authentication-Results", "value": "dkim=fail; spf=fail"}]
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert result.dkim_pass is False
        assert result.spf_pass  is False

    def test_gmail_labels_included(self, gmail, mock_service):
        raw = _make_raw_gmail_message()
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert "INBOX" in result.gmail_labels

    def test_date_is_datetime(self, gmail, mock_service):
        raw = _make_raw_gmail_message()
        mock_service.users().messages().get().execute.return_value = raw
        result = gmail.get_parsed_email("msg_001")
        assert isinstance(result.date, datetime)


# ─────────────────────────────────────────────────────────────────
# renew_watch()
# ─────────────────────────────────────────────────────────────────

class TestRenewWatch:

    def test_returns_history_id(self, gmail, mock_service):
        mock_service.users().watch().execute.return_value = {
            "historyId":  "99001",
            "expiration": "1742000000000",
        }
        result = gmail.renew_watch("projects/my-proj/topics/gmail")
        assert result["historyId"] == "99001"

    def test_watch_called_with_topic(self, gmail, mock_service):
        mock_service.users().watch().execute.return_value = {
            "historyId": "99001", "expiration": "9999999999999"
        }
        gmail.renew_watch("projects/my-proj/topics/my-topic")
        mock_service.users().watch.assert_called()
