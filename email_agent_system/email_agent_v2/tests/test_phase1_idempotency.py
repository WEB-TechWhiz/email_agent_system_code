"""
tests/test_phase1_idempotency.py
================================
Phase 1 (I3) tests for Redis-backed IdempotencyStore and ReputationEngine.

Uses fakeredis so no live Redis instance is needed in CI.
Run: pytest tests/test_phase1_idempotency.py -v
"""

from __future__ import annotations

import time
from datetime import datetime
from unittest.mock import MagicMock

import pytest
import fakeredis

from guards.threat_scanner import IdempotencyStore, ReputationEngine
from core.schemas import RawEmail


# ─────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_redis():
    """In-process fake Redis — no network required."""
    server = fakeredis.FakeServer()
    return fakeredis.FakeRedis(server=server)


@pytest.fixture
def sample_email():
    return RawEmail(
        message_id  = "test_msg_001",
        thread_id   = "thread_001",
        sender      = "sender@example.com",
        recipients  = ["me@example.com"],
        subject     = "Test email",
        body_html   = "",
        body_text   = "Test body",
        date        = datetime(2024, 3, 15, 10, 0, 0),
        gmail_labels= ["INBOX"],
    )


# ─────────────────────────────────────────────────────────────────
# IdempotencyStore — in-memory fallback (no Redis)
# ─────────────────────────────────────────────────────────────────

class TestIdempotencyStoreInMemory:

    def test_new_message_is_not_duplicate(self):
        store = IdempotencyStore()
        assert store.is_duplicate("msg_001") is False

    def test_started_message_is_duplicate(self):
        store = IdempotencyStore()
        store.mark_started("msg_001")
        assert store.is_duplicate("msg_001") is True

    def test_completed_message_is_duplicate(self):
        store = IdempotencyStore()
        store.mark_started("msg_002")
        store.mark_completed("msg_002", "post_send")
        assert store.is_duplicate("msg_002") is True

    def test_different_messages_independent(self):
        store = IdempotencyStore()
        store.mark_started("msg_A")
        assert store.is_duplicate("msg_A") is True
        assert store.is_duplicate("msg_B") is False

    def test_content_hash_same_email(self, sample_email):
        store = IdempotencyStore()
        h1 = store.content_hash(sample_email)
        h2 = store.content_hash(sample_email)
        assert h1 == h2

    def test_content_hash_different_emails(self, sample_email):
        store   = IdempotencyStore()
        email2  = sample_email.model_copy(update={"subject": "Different subject"})
        assert store.content_hash(sample_email) != store.content_hash(email2)


# ─────────────────────────────────────────────────────────────────
# IdempotencyStore — Redis-backed (fake Redis)
# ─────────────────────────────────────────────────────────────────

class TestIdempotencyStoreRedis:

    def test_new_message_not_duplicate(self, fake_redis):
        store = IdempotencyStore(redis_client=fake_redis)
        assert store.is_duplicate("redis_msg_001") is False

    def test_mark_started_makes_duplicate(self, fake_redis):
        store = IdempotencyStore(redis_client=fake_redis)
        store.mark_started("redis_msg_001")
        assert store.is_duplicate("redis_msg_001") is True

    def test_persists_across_store_instances(self, fake_redis):
        """Key property: duplicate detection survives process 'restart'."""
        store1 = IdempotencyStore(redis_client=fake_redis)
        store1.mark_started("redis_msg_002")

        # Simulate restart: new IdempotencyStore instance, same Redis
        store2 = IdempotencyStore(redis_client=fake_redis)
        assert store2.is_duplicate("redis_msg_002") is True, (
            "Duplicate check must survive process restart (Redis must persist the key)"
        )

    def test_mark_completed_remains_duplicate(self, fake_redis):
        store = IdempotencyStore(redis_client=fake_redis)
        store.mark_started("redis_msg_003")
        store.mark_completed("redis_msg_003", "post_send")

        store2 = IdempotencyStore(redis_client=fake_redis)
        assert store2.is_duplicate("redis_msg_003") is True

    def test_key_format(self, fake_redis):
        """Verify Redis key uses the expected prefix."""
        store = IdempotencyStore(redis_client=fake_redis)
        store.mark_started("my_msg_007")
        keys = [k.decode() for k in fake_redis.keys("*")]
        assert any("email_agent:idem:my_msg_007" in k for k in keys)

    def test_ttl_is_set(self, fake_redis):
        """Key must have a TTL so it auto-expires."""
        store = IdempotencyStore(redis_client=fake_redis, ttl_hours=48)
        store.mark_started("ttl_test_msg")
        ttl = fake_redis.ttl("email_agent:idem:ttl_test_msg")
        assert ttl > 0, "Redis key must have a positive TTL"
        assert ttl <= 48 * 3600

    def test_set_nx_prevents_overwrite(self, fake_redis):
        """Two calls to mark_started should not overwrite the original record."""
        store = IdempotencyStore(redis_client=fake_redis)
        rec1 = store.mark_started("atomic_msg")
        # Second call should be a no-op in Redis (NX flag)
        rec2 = store.mark_started("atomic_msg")
        # The record in Redis should still be from the first call
        raw = fake_redis.get("email_agent:idem:atomic_msg")
        from core.schemas import IdempotencyRecord
        stored = IdempotencyRecord.model_validate_json(raw)
        assert stored.started_at == rec1.started_at


# ─────────────────────────────────────────────────────────────────
# ReputationEngine — in-memory fallback
# ─────────────────────────────────────────────────────────────────

class TestReputationEngineInMemory:

    def test_new_sender_defaults(self, sample_email):
        engine = ReputationEngine()
        rep    = engine.get_or_create(sample_email)
        assert rep.known             is False
        assert rep.interaction_count == 0
        assert 0.0 < rep.trust_score < 1.0

    def test_same_sender_returns_same_rep(self, sample_email):
        engine = ReputationEngine()
        rep1   = engine.get_or_create(sample_email)
        rep2   = engine.get_or_create(sample_email)
        assert rep1 is rep2   # same object from cache

    def test_record_interaction_increments_count(self, sample_email):
        engine = ReputationEngine()
        rep    = engine.get_or_create(sample_email)
        engine.record_interaction(sample_email.sender, "CLIENT", sent=True)
        assert rep.interaction_count == 1
        assert rep.known is True

    def test_spam_lowers_trust(self, sample_email):
        engine = ReputationEngine()
        rep    = engine.get_or_create(sample_email)
        original_score = rep.trust_score
        engine.record_interaction(sample_email.sender, "SPAM", sent=False)
        assert rep.trust_score < original_score
        assert rep.flagged is True

    def test_legit_reply_raises_trust(self, sample_email):
        engine = ReputationEngine()
        rep    = engine.get_or_create(sample_email)
        original_score = rep.trust_score
        engine.record_interaction(sample_email.sender, "CLIENT", sent=True)
        assert rep.trust_score > original_score


# ─────────────────────────────────────────────────────────────────
# ReputationEngine — Redis-backed
# ─────────────────────────────────────────────────────────────────

class TestReputationEngineRedis:

    def test_persists_across_instances(self, fake_redis, sample_email):
        """Reputation survives process restart (Redis persistence)."""
        engine1 = ReputationEngine(redis_client=fake_redis)
        rep1    = engine1.get_or_create(sample_email)
        engine1.record_interaction(sample_email.sender, "CLIENT", sent=True)

        # Simulate restart
        engine2 = ReputationEngine(redis_client=fake_redis)
        rep2    = engine2.get_or_create(sample_email)
        assert rep2.interaction_count == 1
        assert rep2.known is True
        assert rep2.trust_score > 0.5

    def test_redis_key_format(self, fake_redis, sample_email):
        engine = ReputationEngine(redis_client=fake_redis)
        engine.get_or_create(sample_email)
        engine.record_interaction(sample_email.sender, "JOB", sent=True)
        keys = [k.decode() for k in fake_redis.keys("*")]
        sender = sample_email.sender.lower()
        assert any(f"email_agent:reputation:{sender}" in k for k in keys)

    def test_no_ttl_on_reputation(self, fake_redis, sample_email):
        """Reputation keys must NOT expire — they are permanent records."""
        engine = ReputationEngine(redis_client=fake_redis)
        engine.get_or_create(sample_email)
        engine.record_interaction(sample_email.sender, "CLIENT", sent=True)
        sender = sample_email.sender.lower()
        ttl    = fake_redis.ttl(f"email_agent:reputation:{sender}")
        # fakeredis returns -1 for no TTL, -2 for missing key
        assert ttl == -1, "Reputation keys must have no TTL"
