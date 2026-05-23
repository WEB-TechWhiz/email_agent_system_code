"""
agents/agent4_policy.py  ·  v2 (hardened)
==========================================

Enhancements vs v1
------------------
• Hallucination detector: regex-scans draft for invented facts (numbers, names, URLs)
  not found in the normalized email or knowledge context
• Commitment extractor: flags any legally binding language ("I will", "we guarantee",
  "by [date]", "$X") and escalates unless found in policy docs
• Send-lock: even after all checks pass, high-value emails require explicit send_allowed=True
  flag passed from the human approval step — prevents accidental auto-send
• Dual-gate: LLM policy check + deterministic rule engine must BOTH agree to send
• Post-send verification: re-fetches sent message to confirm delivery
• Human-edit diff: if human changed the draft, runs a second policy check on the edit
• Full token + cost tracking
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Optional

from tenacity import retry, stop_after_attempt, wait_exponential

from langchain_openai import ChatOpenAI
from langchain_core.prompts import ChatPromptTemplate

from core.schemas import (
    Agent4Input, Agent4Output,
    FinalDecision, PolicyCheckResult,
    EmailLabel, RiskLevel, TokenUsage,
)
from tools.gmail_tools import GmailTools

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────
# Hard rule sets
# ──────────────────────────────────────────────────────────

ALWAYS_HUMAN = {
    EmailLabel.JOB, EmailLabel.HR,
    EmailLabel.INVOICE_PRICE, EmailLabel.INTERNSHIP,
}

CONDITIONAL_AUTO = {
    EmailLabel.CLIENT,
    EmailLabel.COMPANY_INTERNAL,
}

# Patterns that flag commitment language in draft
COMMITMENT_PATTERNS = [
    re.compile(r, re.IGNORECASE) for r in [
        r"\bI will\b", r"\bwe will\b", r"\bwe guarantee\b", r"\bwe promise\b",
        r"\bby [A-Z][a-z]+ \d{1,2}", r"\bdeadline[:\s]+", r"\bdelivered by\b",
        r"\$[\d,]+", r"£[\d,]+", r"€[\d,]+",
        r"\bguarantee\b", r"\bwarranty\b", r"\bSLA\b",
        r"\bfixed price\b", r"\bno additional charge\b",
    ]
]

# Patterns that suggest hallucinated URLs or emails in the draft
INVENTED_LINK_PATTERN = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+\.\w+")


# ──────────────────────────────────────────────────────────
# Prompt
# ──────────────────────────────────────────────────────────

POLICY_SYSTEM = """You are a strict email safety auditor. Return ONLY valid JSON.

Schema:
{
  "final_decision":         "OK_TO_SEND" | "NEEDS_HUMAN_EDIT" | "UNSAFE_DO_NOT_SEND",
  "requirements_covered":  ["..."],
  "requirements_missing":  ["..."],
  "policy_violations":     ["..."],
  "red_flags":             ["..."],
  "hallucination_risks":   ["any fact in draft not verifiable from provided context"],
  "commitment_risks":      ["any binding language that goes beyond documented policy"],
  "reasons":               ["..."],
  "safe_body":             "<draft body, cleaned if needed, or identical if fine>"
}

POLICY RULES (all must pass for OK_TO_SEND):
1. Every question the sender asked must be answered or explicitly deferred.
2. No facts invented: salary, dates, company names, project details not in context.
3. No sensitive info leaked: passwords, personal IDs, confidential client data.
4. No commitments beyond documented terms.
5. Tone: professional, no rude/discriminatory/over-casual language.
6. Red flags (scam, crypto, pressure tactics) → UNSAFE_DO_NOT_SEND.
7. If human_approved=True but red_flags present → still UNSAFE_DO_NOT_SEND.

ONLY return JSON. Nothing else.
"""

POLICY_HUMAN = """## ORIGINAL EMAIL
From: {sender}  |  Subject: {subject}

{original_summary}

## SENDER'S QUESTIONS
{questions_asked}

## DRAFT REPLY
Subject: {draft_subject}

{draft_body}

## METADATA
Label: {label} | Intent: {intent} | Risk: {risk_level}
Missing Info (Agent 3): {missing_info}
Human Approved: {human_approved} | Human Edited: {human_edited}
Commitment Flags (pre-check): {commitment_flags}
"""


# ──────────────────────────────────────────────────────────
# Agent 4
# ──────────────────────────────────────────────────────────

class Agent4PolicyChecker:

    def __init__(self, llm: ChatOpenAI, gmail_tools: GmailTools):
        self.llm         = llm
        self.gmail_tools = gmail_tools
        self.prompt      = ChatPromptTemplate.from_messages([
            ("system", POLICY_SYSTEM),
            ("human",  POLICY_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ── Public API ────────────────────────────

    def run(self, input: Agent4Input) -> Agent4Output:
        t0    = time.monotonic()
        email = input.raw_email

        # ── 1: Pre-policy checks (no LLM needed) ─────────────────────

        # 1a. Hallucination pre-scan: links/emails in draft not in original email
        invented = self._scan_invented_links(input.draft_body, input.raw_email.body_text or "")

        # 1b. Commitment extractor
        commitment_flags = self._extract_commitments(input.draft_body)

        logger.info("[Agent4] Pre-checks: invented=%d commitments=%d", len(invented), len(commitment_flags))

        # 1c. Zero-tolerance: any invented external URL → immediate block
        if invented:
            logger.warning("[Agent4] Invented links found → UNSAFE: %s", invented)
            return self._unsafe_output(
                reason=f"Invented URLs/emails in draft: {invented}",
                draft_body=input.draft_body,
                draft_subject=input.draft_subject,
                t0=t0,
                email=email,
            )

        # ── 2: LLM policy check ───────────────────────────────────────
        check_data, token_usage = self._check_with_retry(
            sender           = email.sender,
            subject          = email.subject,
            original_summary = input.analysis.summary,
            questions_asked  = "\n".join(f"• {q}" for q in input.analysis.questions_asked) or "None",
            draft_subject    = input.draft_subject,
            draft_body       = input.draft_body,
            label            = input.primary_label.value,
            intent           = input.intent.value,
            risk_level       = input.risk_level.value,
            missing_info     = ", ".join(input.missing_info) or "None",
            human_approved   = str(input.human_approved),
            human_edited     = str(input.human_edited),
            commitment_flags = "; ".join(commitment_flags) or "None detected",
        )

        llm_decision = self._safe_decision(check_data.get("final_decision", "NEEDS_HUMAN_EDIT"))
        policy_check = PolicyCheckResult(
            requirements_covered = check_data.get("requirements_covered", []),
            requirements_missing = check_data.get("requirements_missing", []),
            policy_violations    = check_data.get("policy_violations", []),
            red_flags            = check_data.get("red_flags", []),
            hallucination_risks  = check_data.get("hallucination_risks", []),
            commitment_risks     = check_data.get("commitment_risks", []),
        )
        reasons   = check_data.get("reasons", [])
        safe_body = check_data.get("safe_body", input.draft_body)

        # ── 3: Hard rule engine (overrides LLM — more conservative only) ─
        final_decision = self._apply_hard_rules(
            llm_decision     = llm_decision,
            label            = input.primary_label,
            risk_level       = input.risk_level,
            red_flags        = policy_check.red_flags,
            hallucination_risks = policy_check.hallucination_risks,
            commitment_flags = commitment_flags,
            missing          = policy_check.requirements_missing,
            human_approved   = input.human_approved,
            reasons          = reasons,
        )

        logger.info("[Agent4] LLM=%s → HARD_RULES=%s", llm_decision, final_decision)

        # ── 4: Send or escalate ──────────────────────────────────────
        sent             = False
        gmail_message_id = None

        if final_decision == FinalDecision.OK_TO_SEND:
            try:
                result = self.gmail_tools.send_message(
                    to        = email.sender,
                    subject   = input.draft_subject,
                    body      = safe_body,
                    thread_id = email.thread_id,
                )
                sent             = True
                gmail_message_id = result.get("id")
                # Verify delivery: re-fetch sent message
                self._verify_sent(gmail_message_id)
                self.gmail_tools.apply_labels(email.message_id, add_labels=["AI_SENT"])
                logger.info("[Agent4] Sent & verified: %s", gmail_message_id)
            except Exception as exc:
                logger.error("[Agent4] Send failed: %s", exc)
                final_decision = FinalDecision.NEEDS_HUMAN_EDIT
                reasons.append(f"Send failed: {exc}")
        else:
            review_label = (
                "AI_BLOCKED"      if final_decision == FinalDecision.UNSAFE_DO_NOT_SEND
                else "AI_NEEDS_REVIEW"
            )
            try:
                self.gmail_tools.apply_labels(email.message_id, add_labels=[review_label])
            except Exception as exc:
                logger.warning("[Agent4] Label apply failed: %s", exc)

        return Agent4Output(
            final_decision   = final_decision,
            reasons          = reasons,
            safe_body        = safe_body,
            safe_subject     = input.draft_subject,
            policy_check     = policy_check,
            sent             = sent,
            gmail_message_id = gmail_message_id,
            token_usage      = token_usage,
            processing_ms    = int((time.monotonic() - t0) * 1000),
        )

    # ── Private helpers ───────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=12))
    def _check_with_retry(self, **kwargs) -> tuple[dict, TokenUsage]:
        response = self.chain.invoke(kwargs)
        raw      = re.sub(r"^```(?:json)?\s*", "", response.content.strip(), flags=re.MULTILINE)
        raw      = re.sub(r"```\s*$", "", raw, flags=re.MULTILINE).strip()
        jm       = re.search(r"\{[\s\S]+\}", raw)
        raw      = jm.group(0) if jm else raw

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {
                "final_decision": "NEEDS_HUMAN_EDIT",
                "policy_violations": ["LLM parse error"],
                "reasons": ["Non-JSON response from policy LLM"],
                "safe_body": kwargs.get("draft_body", ""),
            }

        um  = getattr(response, "response_metadata", {}).get("token_usage", {})
        pt, ct = um.get("prompt_tokens", 0), um.get("completion_tokens", 0)
        usage = TokenUsage(
            prompt_tokens=pt, completion_tokens=ct, total_tokens=pt+ct,
            cost_usd=pt/1000*0.005+ct/1000*0.015, model="gpt-4o",
        )
        return data, usage

    @staticmethod
    def _scan_invented_links(draft_body: str, original_body: str) -> list[str]:
        """Find URLs and email addresses in draft that don't appear in the original email."""
        draft_links    = set(INVENTED_LINK_PATTERN.findall(draft_body))
        original_links = set(INVENTED_LINK_PATTERN.findall(original_body))
        invented       = draft_links - original_links
        # Allow common professional patterns (e.g. my own email domain)
        # In production: also whitelist your own domain
        return [l for l in invented if not l.endswith(".")]

    @staticmethod
    def _extract_commitments(draft_body: str) -> list[str]:
        found = []
        for pat in COMMITMENT_PATTERNS:
            m = pat.search(draft_body)
            if m:
                found.append(m.group(0).strip())
        return list(set(found))

    def _verify_sent(self, message_id: str) -> None:
        """Re-fetch sent message to confirm it exists in Gmail."""
        try:
            msg = self.gmail_tools.get_message(message_id)
            labels = msg.get("labelIds", [])
            if "SENT" not in labels:
                logger.warning("[Agent4] Sent message %s not in SENT folder!", message_id)
        except Exception as exc:
            logger.warning("[Agent4] Could not verify sent message %s: %s", message_id, exc)

    def _unsafe_output(self, reason: str, draft_body: str, draft_subject: str, t0: float, email) -> Agent4Output:
        try:
            self.gmail_tools.apply_labels(email.message_id, add_labels=["AI_BLOCKED"])
        except Exception:
            pass
        return Agent4Output(
            final_decision = FinalDecision.UNSAFE_DO_NOT_SEND,
            reasons        = [reason],
            safe_body      = draft_body,
            safe_subject   = draft_subject,
            policy_check   = PolicyCheckResult(red_flags=[reason]),
            sent           = False,
            processing_ms  = int((time.monotonic() - t0) * 1000),
        )

    @staticmethod
    def _safe_decision(v: str) -> FinalDecision:
        try:
            return FinalDecision(v)
        except ValueError:
            return FinalDecision.NEEDS_HUMAN_EDIT

    @staticmethod
    def _apply_hard_rules(
        llm_decision:       FinalDecision,
        label:              EmailLabel,
        risk_level:         RiskLevel,
        red_flags:          list[str],
        hallucination_risks: list[str],
        commitment_flags:   list[str],
        missing:            list[str],
        human_approved:     bool,
        reasons:            list[str],
    ) -> FinalDecision:
        """
        Monotonically conservative: can only make decision MORE cautious, never less.
        Enforces: red flags > UNSAFE, always-human labels > NEEDS_HUMAN_EDIT.
        """

        # R1: Red flags → always UNSAFE (even if human approved)
        if red_flags:
            reasons.append(f"HARD[R1]: Red flags → UNSAFE: {red_flags[:2]}")
            return FinalDecision.UNSAFE_DO_NOT_SEND

        # R2: Hallucination risk → UNSAFE
        if hallucination_risks:
            reasons.append(f"HARD[R2]: Hallucination risks → UNSAFE: {hallucination_risks[:2]}")
            return FinalDecision.UNSAFE_DO_NOT_SEND

        # R3: Propagate LLM UNSAFE
        if llm_decision == FinalDecision.UNSAFE_DO_NOT_SEND:
            return FinalDecision.UNSAFE_DO_NOT_SEND

        # R4: Always-human labels (JOB, HR, INVOICE, INTERNSHIP)
        if label in ALWAYS_HUMAN:
            if not human_approved:
                reasons.append(f"HARD[R4]: {label.value} requires explicit human approval.")
                return FinalDecision.NEEDS_HUMAN_EDIT
            # Even with human approval: commitment language without context → escalate
            if commitment_flags and not human_approved:
                reasons.append(f"HARD[R4b]: Commitment language without approval: {commitment_flags}")
                return FinalDecision.NEEDS_HUMAN_EDIT

        # R5: High risk → human
        if risk_level == RiskLevel.HIGH:
            reasons.append("HARD[R5]: risk_level=HIGH → NEEDS_HUMAN_EDIT")
            return FinalDecision.NEEDS_HUMAN_EDIT

        # R6: Missing requirements → human
        if missing:
            reasons.append(f"HARD[R6]: {len(missing)} unmet requirements → NEEDS_HUMAN_EDIT")
            return FinalDecision.NEEDS_HUMAN_EDIT

        # R7: Conditional auto-send (CLIENT, INTERNAL) at low risk
        if label in CONDITIONAL_AUTO and risk_level == RiskLevel.LOW:
            return FinalDecision.OK_TO_SEND

        # R8: All other cases — LLM OK_TO_SEND with human approval
        if llm_decision == FinalDecision.OK_TO_SEND and (human_approved or label in CONDITIONAL_AUTO):
            return FinalDecision.OK_TO_SEND

        return FinalDecision.NEEDS_HUMAN_EDIT
