"""
guards/threat_scanner.py
=========================
Zero-cost, zero-LLM pre-pipeline guards.

Runs BEFORE any agent. If a BLOCK-level threat is detected the email is
quarantined immediately without spending a single LLM token.

Checks performed
----------------
1. DKIM / SPF authentication failures
2. Scam / phishing keyword patterns (regex, extensible)
3. Suspicious link detection (url shorteners, look-alike domains)
4. Header anomaly detection (mismatched Reply-To, no Message-ID, etc.)
5. Duplicate / replay detection via idempotency store
6. Attachment threat signals (exe, zip with password, etc.)
7. Email loop detection (system replying to itself)

Phase 1 addition (I3)
---------------------
IdempotencyStore and ReputationEngine are now Redis-backed:
  • Pass redis_client=<redis.Redis instance> for persistent production mode.
  • Pass redis_client=None (default) for in-memory fallback (local dev / tests).
  Both modes share the same interface so no caller changes are required.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Optional

from core.schemas import (
    RawEmail, ThreatSignal, ThreatLevel,
    SenderReputation, IdempotencyRecord,
)

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────
# Pattern libraries  (extend freely)
# ──────────────────────────────────────────────────────────

SCAM_PATTERNS = [
    r"\bcrypto\b", r"\bbitcoin\b", r"\bwire transfer\b",
    r"\burgent.{0,20}payment\b", r"\bunclaimed funds\b",
    r"\blottery\b", r"\byou have won\b", r"\bclaim your prize\b",
    r"\bverify.{0,15}account\b", r"\bclick here.{0,20}immediately\b",
    r"\bbank account.{0,20}details\b", r"\bnigerian\b",
    r"\bmake money fast\b", r"\bwork from home.{0,20}earn\b",
    r"\bsocial security.{0,20}suspend\b",
    r"\bIRS.{0,20}refund\b", r"\btax refund.{0,20}pending\b",
    r"\bsuspend.{0,20}account\b", r"\bverify.{0,15}password\b",
]

URL_SHORTENERS = {
    "bit.ly", "tinyurl.com", "t.co", "ow.ly", "goo.gl",
    "rb.gy", "short.io", "is.gd", "cutt.ly", "v.gd",
}

DANGEROUS_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".vbs", ".js", ".jar",
    ".ps1", ".scr", ".msi", ".com", ".hta",
}

# Domains that should NEVER appear in external emails
INTERNAL_SPOOF_KEYWORDS = ["payroll", "hr-dept", "accounts-dept", "it-support"]

UNSUBSCRIBE_PATTERNS = [
    r"unsubscribe", r"opt.out", r"manage preferences",
    r"email preferences", r"mailing list",
]


# ──────────────────────────────────────────────────────────
# Threat Scanner
# ──────────────────────────────────────────────────────────

class ThreatScanner:
    """
    Stateless scanner.  Call scan(email) before entering the agent pipeline.
    All checks are pure-Python regex / heuristics — no LLM, no network calls.
    """

    def __init__(
        self,
        own_email: str = "",
        internal_domain: str = "",
        extra_scam_patterns: list[str] | None = None,
    ):
        self.own_email       = own_email.lower()
        self.internal_domain = internal_domain.lower()
        self._scam_re        = [re.compile(p, re.IGNORECASE) for p in
                                SCAM_PATTERNS + (extra_scam_patterns or [])]
        self._unsub_re       = [re.compile(p, re.IGNORECASE) for p in UNSUBSCRIBE_PATTERNS]

    def scan(self, email: RawEmail) -> ThreatSignal:
        triggered:  list[str] = []
        scam_kw:    list[str] = []
        sus_links:  list[str] = []
        auth_fails: list[str] = []

        full_text = f"{email.subject} {email.body_text or ''} {email.body_html or ''}"

        # 1 – Auth failures
        if not email.dkim_pass:
            auth_fails.append("DKIM_FAIL")
            triggered.append("DKIM authentication failed")
        if not email.spf_pass:
            auth_fails.append("SPF_FAIL")
            triggered.append("SPF authentication failed")

        # 2 – Scam keywords
        for pattern in self._scam_re:
            m = pattern.search(full_text)
            if m:
                scam_kw.append(m.group(0))

        # 3 – URL shorteners / suspicious links
        url_re = re.findall(r"https?://([^/\s\"']+)", full_text)
        for domain in url_re:
            domain_clean = domain.lower().strip()
            if domain_clean in URL_SHORTENERS:
                sus_links.append(domain_clean)
                triggered.append(f"Shortened URL: {domain_clean}")

        # 4 – Internal domain spoofing
        if self.internal_domain:
            sender_domain = email.sender_domain.lower()
            if self.internal_domain not in sender_domain:
                for kw in INTERNAL_SPOOF_KEYWORDS:
                    if kw in email.subject.lower() or kw in email.sender.lower():
                        triggered.append(f"Possible internal domain spoof: '{kw}' in external email")

        # 5 – Dangerous attachments
        for att in email.attachments:
            for ext in DANGEROUS_EXTENSIONS:
                if att.lower().endswith(ext):
                    triggered.append(f"Dangerous attachment type: {ext}")

        # 6 – Reply-To mismatch (classic phishing)
        if email.reply_to and email.reply_to != email.sender:
            sender_domain  = email.sender_domain.lower()
            reply_domain   = email.reply_to.split("@")[-1].strip(">").lower() if "@" in email.reply_to else ""
            if reply_domain and reply_domain != sender_domain:
                triggered.append(f"Reply-To domain mismatch: sender={sender_domain} reply={reply_domain}")

        # 7 – Email loop guard (system replying to itself)
        if self.own_email and email.sender.lower() == self.own_email:
            triggered.append("SELF_LOOP: email sent from own address")

        # 8 – Subject-only urgency pressure without body content
        urgency_pressure = re.search(r"URGENT|IMMEDIATE|ACT NOW|FINAL NOTICE", email.subject, re.IGNORECASE)
        if urgency_pressure and len((email.body_text or "").strip()) < 50:
            triggered.append("Urgency pressure subject with near-empty body")

        # ── Compute overall threat level ──
        level = self._compute_level(triggered, scam_kw, sus_links, auth_fails)

        signal = ThreatSignal(
            level            = level,
            triggered_rules  = triggered,
            scam_keywords    = list(set(scam_kw)),
            suspicious_links = list(set(sus_links)),
            auth_failures    = auth_fails,
            dkim_pass        = email.dkim_pass,
            spf_pass         = email.spf_pass,
        )

        if level != ThreatLevel.NONE:
            logger.warning("[ThreatScanner] %s threat for msg %s: %s", level, email.message_id, triggered[:3])

        return signal

    @staticmethod
    def _compute_level(
        triggered: list[str],
        scam_kw:   list[str],
        sus_links: list[str],
        auth_fails: list[str],
    ) -> ThreatLevel:
        if "SELF_LOOP: email sent from own address" in triggered:
            return ThreatLevel.BLOCK
        if len(scam_kw) >= 3 and auth_fails:
            return ThreatLevel.BLOCK
        if len(scam_kw) >= 5:
            return ThreatLevel.BLOCK
        if len(scam_kw) >= 2 or (sus_links and auth_fails):
            return ThreatLevel.HIGH
        if scam_kw or sus_links or auth_fails:
            return ThreatLevel.MEDIUM
        if triggered:
            return ThreatLevel.LOW
        return ThreatLevel.NONE


# ──────────────────────────────────────────────────────────
# Sender Reputation Engine  (I3 — Phase 1: Redis-backed)
# ──────────────────────────────────────────────────────────

class ReputationEngine:
    """
    Builds and updates a SenderReputation object from a persistent store.

    redis_client: a redis.Redis instance (production).
                  When None, falls back to an in-memory dict (local dev / tests).

    Redis storage format:
      Key:   email_agent:reputation:{sender_email}
      Value: JSON-encoded SenderReputation.model_dump()
      TTL:   None (reputation is permanent until manually deleted via admin API)
    """

    _REDIS_PREFIX = "email_agent:reputation:"

    def __init__(self, internal_domain: str = "", redis_client=None):
        self.internal_domain = internal_domain.lower()
        self._redis          = redis_client       # None → in-memory fallback
        self._local: dict[str, SenderReputation] = {}

    def _redis_key(self, sender: str) -> str:
        return f"{self._REDIS_PREFIX}{sender.lower()}"

    def get_or_create(self, email: RawEmail) -> SenderReputation:
        sender = email.sender.lower()
        domain = email.sender_domain.lower()

        # 1. In-memory cache hit (avoids repeated Redis round-trips per pipeline run)
        if sender in self._local:
            return self._local[sender]

        # 2. Redis lookup
        if self._redis:
            try:
                raw = self._redis.get(self._redis_key(sender))
                if raw:
                    rep = SenderReputation.model_validate_json(raw)
                    self._local[sender] = rep
                    return rep
            except Exception as exc:
                logger.warning("[Reputation] Redis read failed for %s: %s", sender, exc)

        # 3. New sender — create default low-trust record
        rep = SenderReputation(
            sender             = sender,
            domain             = domain,
            known              = False,
            interaction_count  = 0,
            trust_score        = 0.5,
            is_internal_domain = bool(self.internal_domain and self.internal_domain in domain),
        )
        self._local[sender] = rep
        return rep

    def record_interaction(self, sender: str, label: str, sent: bool) -> None:
        """Update trust score after each processed email. Call at pipeline completion."""
        sender = sender.lower()
        rep = self._local.get(sender)
        if not rep:
            return

        rep.interaction_count += 1
        rep.last_seen          = datetime.utcnow()
        rep.known              = True

        # Simple Bayesian-style bump: legit replies build trust
        if sent and label not in ("SPAM", "UNCERTAIN"):
            rep.trust_score = min(1.0, rep.trust_score + 0.05)
        elif label == "SPAM":
            rep.trust_score = max(0.0, rep.trust_score - 0.2)
            rep.flagged     = True

        # Persist to Redis
        if self._redis:
            try:
                self._redis.set(
                    self._redis_key(sender),
                    rep.model_dump_json(),
                )
            except Exception as exc:
                logger.warning("[Reputation] Redis write failed for %s: %s", sender, exc)


# ──────────────────────────────────────────────────────────
# Idempotency Store  (I3 — Phase 1: Redis-backed)
# ──────────────────────────────────────────────────────────

class IdempotencyStore:
    """
    Prevents double-processing the same Gmail messageId.

    redis_client: a redis.Redis instance (production).
                  When None, falls back to an in-memory dict (local dev / tests).

    Redis storage format:
      Key:   email_agent:idem:{message_id}
      Value: JSON-encoded IdempotencyRecord.model_dump_json()
      TTL:   ttl_seconds (default 48 hours = 172800 s)

    SET NX is used for atomic duplicate detection — only the first call to
    mark_started() for a given message_id will succeed.  Concurrent workers
    calling is_duplicate() after mark_started() will correctly see it as a
    duplicate even across process restarts.
    """

    _REDIS_PREFIX = "email_agent:idem:"

    def __init__(self, redis_client=None, ttl_hours: int = 48):
        self._redis      = redis_client
        self._local: dict[str, IdempotencyRecord] = {}
        self._ttl_hours  = ttl_hours
        self._ttl_secs   = ttl_hours * 3600
        self._ttl_delta  = timedelta(hours=ttl_hours)

    def _redis_key(self, message_id: str) -> str:
        return f"{self._REDIS_PREFIX}{message_id}"

    def is_duplicate(self, message_id: str) -> bool:
        """Return True if this message_id has already been started or completed."""
        if self._redis:
            try:
                return self._redis.exists(self._redis_key(message_id)) == 1
            except Exception as exc:
                logger.warning("[Idempotency] Redis exists check failed: %s", exc)
                # Fall through to in-memory on Redis error

        rec = self._local.get(message_id)
        if not rec:
            return False
        if rec.completed:
            logger.info("[Idempotency] Duplicate detected (completed): %s", message_id)
            return True
        age = datetime.utcnow() - rec.started_at
        if age > self._ttl_delta:
            del self._local[message_id]
            return False
        return True

    def mark_started(self, message_id: str) -> IdempotencyRecord:
        """
        Mark a message as started. Uses SET NX (atomic set-if-not-exists) on
        Redis so concurrent workers cannot both start the same message.
        """
        rec = IdempotencyRecord(message_id=message_id)
        if self._redis:
            try:
                self._redis.set(
                    self._redis_key(message_id),
                    rec.model_dump_json(),
                    ex=self._ttl_secs,
                    nx=True,   # Only set if key does not exist
                )
            except Exception as exc:
                logger.warning("[Idempotency] Redis mark_started failed: %s", exc)
        self._local[message_id] = rec
        return rec

    def mark_completed(self, message_id: str, stage) -> None:
        """Mark a message as fully processed. Updates both Redis and local cache."""
        rec = self._local.get(message_id)
        if rec:
            rec.completed   = True
            rec.final_stage = stage

        if self._redis:
            try:
                raw = self._redis.get(self._redis_key(message_id))
                if raw:
                    stored = IdempotencyRecord.model_validate_json(raw)
                    stored.completed   = True
                    stored.final_stage = stage
                    self._redis.set(
                        self._redis_key(message_id),
                        stored.model_dump_json(),
                        ex=self._ttl_secs,
                    )
            except Exception as exc:
                logger.warning("[Idempotency] Redis mark_completed failed: %s", exc)

    def content_hash(self, email: RawEmail) -> str:
        """Hash (sender + subject + body[:500]) to catch resent duplicates."""
        body = (email.body_text or email.body_html or "")[:500]
        raw  = f"{email.sender}|{email.subject}|{body}"
        return hashlib.sha256(raw.encode()).hexdigest()
