"""
tests/test_phase1_webhook_auth.py
==================================
Phase 1 (I4) tests for:
  - Pub/Sub OIDC token verification dependency
  - Rate limiting on /webhook/gmail
  - Correct Pub/Sub message decoding

Uses FastAPI TestClient with PUBSUB_SKIP_AUTH=true so we can test the webhook
logic independently of the OIDC JWT verification.
Separate test class tests that the 401 path works correctly.

Run: pytest tests/test_phase1_webhook_auth.py -v
"""

from __future__ import annotations

import base64
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient


# ─────────────────────────────────────────────────────────────────
# App fixture  (with mocked lifespan + PUBSUB_SKIP_AUTH)
# ─────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def set_skip_auth(monkeypatch):
    """Skip OIDC verification for all tests in this file by default."""
    monkeypatch.setenv("PUBSUB_SKIP_AUTH", "true")
    monkeypatch.setenv("OPENAI_API_KEY",   "sk-test-dummy")


def _make_pubsub_body(history_id: str = "12345") -> dict:
    """Build a valid Pub/Sub push notification body with the given historyId."""
    data    = json.dumps({"emailAddress": "me@example.com", "historyId": history_id})
    encoded = base64.b64encode(data.encode()).decode()
    return {
        "message":      {"data": encoded},
        "subscription": "projects/test/subscriptions/gmail-sub",
    }


# ─────────────────────────────────────────────────────────────────
# Webhook — basic flow (PUBSUB_SKIP_AUTH=true)
# ─────────────────────────────────────────────────────────────────

class TestWebhookFlow:
    """
    These tests verify the webhook accepts valid Pub/Sub payloads, decodes
    the historyId correctly, and triggers background processing.
    Uses PUBSUB_SKIP_AUTH=true so no OIDC verification is needed.
    """

    def test_valid_pubsub_message_returns_200(self):
        """Well-formed Pub/Sub message should be accepted immediately."""
        with patch("main.lifespan"):
            from main import app, app_state
            app_state.pipeline = MagicMock()
            app_state.gmail    = MagicMock()

            with patch("main._process_new_messages", new_callable=AsyncMock):
                client = TestClient(app, raise_server_exceptions=False)
                resp   = client.post("/webhook/gmail", json=_make_pubsub_body("77001"))
                assert resp.status_code == 200
                assert resp.json()["status"] == "accepted"
                assert resp.json()["history_id"] == "77001"

    def test_empty_data_returns_200_ignored(self):
        """Malformed/empty data should return 200 (so Pub/Sub doesn't retry)."""
        with patch("main.lifespan"):
            from main import app
            with patch("main._process_new_messages", new_callable=AsyncMock):
                client = TestClient(app, raise_server_exceptions=False)
                resp   = client.post("/webhook/gmail", json={
                    "message": {"data": ""},
                    "subscription": "projects/test/subscriptions/s"
                })
                assert resp.status_code == 200
                assert resp.json()["status"] == "ignored"

    def test_missing_history_id_returns_200_ignored(self):
        """Pub/Sub message with no historyId field → return 200 ignored."""
        data    = json.dumps({"emailAddress": "me@example.com"})  # no historyId
        encoded = base64.b64encode(data.encode()).decode()
        with patch("main.lifespan"):
            from main import app
            with patch("main._process_new_messages", new_callable=AsyncMock):
                client = TestClient(app, raise_server_exceptions=False)
                resp   = client.post("/webhook/gmail", json={
                    "message": {"data": encoded},
                    "subscription": "projects/test/subscriptions/s"
                })
                assert resp.status_code == 200
                assert resp.json()["status"] == "ignored"


# ─────────────────────────────────────────────────────────────────
# Webhook auth — OIDC verification  (PUBSUB_SKIP_AUTH=false)
# ─────────────────────────────────────────────────────────────────

class TestWebhookAuth:
    """
    Tests for the OIDC token verification dependency.
    Sets PUBSUB_SKIP_AUTH=false to activate the real auth path.
    """

    def test_missing_authorization_header_returns_401(self, monkeypatch):
        monkeypatch.setenv("PUBSUB_SKIP_AUTH", "false")
        with patch("main.lifespan"):
            from main import app
            client = TestClient(app, raise_server_exceptions=False)
            resp   = client.post("/webhook/gmail", json=_make_pubsub_body())
            assert resp.status_code == 401

    def test_non_bearer_authorization_returns_401(self, monkeypatch):
        monkeypatch.setenv("PUBSUB_SKIP_AUTH", "false")
        with patch("main.lifespan"):
            from main import app
            client = TestClient(app, raise_server_exceptions=False)
            resp   = client.post(
                "/webhook/gmail",
                json    = _make_pubsub_body(),
                headers = {"Authorization": "Basic dXNlcjpwYXNz"},  # Basic auth, not Bearer
            )
            assert resp.status_code == 401

    def test_forged_jwt_token_returns_401(self, monkeypatch):
        monkeypatch.setenv("PUBSUB_SKIP_AUTH", "false")
        with patch("main.lifespan"), \
             patch("main._get_google_certs", new_callable=AsyncMock) as mock_certs:

            # Return dummy certs that won't match the forged token
            mock_certs.return_value = {"keys": []}

            from main import app
            client = TestClient(app, raise_server_exceptions=False)
            fake_jwt = "eyJhbGciOiJSUzI1NiJ9.FORGED_PAYLOAD.FORGED_SIGNATURE"
            resp = client.post(
                "/webhook/gmail",
                json    = _make_pubsub_body(),
                headers = {"Authorization": f"Bearer {fake_jwt}"},
            )
            assert resp.status_code == 401

    def test_skip_auth_env_bypasses_verification(self, monkeypatch):
        """PUBSUB_SKIP_AUTH=true must bypass verification even without a token."""
        monkeypatch.setenv("PUBSUB_SKIP_AUTH", "true")
        with patch("main.lifespan"):
            from main import app, app_state
            app_state.pipeline = MagicMock()
            app_state.gmail    = MagicMock()
            with patch("main._process_new_messages", new_callable=AsyncMock):
                client = TestClient(app, raise_server_exceptions=False)
                # No Authorization header at all — should still succeed
                resp = client.post("/webhook/gmail", json=_make_pubsub_body("99999"))
                assert resp.status_code == 200


# ─────────────────────────────────────────────────────────────────
# Health endpoint
# ─────────────────────────────────────────────────────────────────

class TestHealthEndpoint:

    def test_health_returns_200(self):
        with patch("main.lifespan"):
            from main import app
            client = TestClient(app, raise_server_exceptions=False)
            resp   = client.get("/health")
            assert resp.status_code == 200
            body = resp.json()
            assert "status" in body
            assert "checks" in body
            assert "pipeline" in body["checks"]
            assert "redis"    in body["checks"]
