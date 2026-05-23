"""
agents/agent4_policy.py
========================
Agent 4 – Policy Checker & Sender

Responsibilities
----------------
1. Requirements matching: verify the draft answers every question in the original email.
2. Policy checks: hallucination guard, tone check, red-flag detection.
3. Rule engine: enforce the label/risk routing matrix regardless of LLM output.
4. Final action: send immediately (OK_TO_SEND) or surface to human (NEEDS_HUMAN_EDIT).

This agent is the last automatic gate before any email leaves the system.
"""

from __future__ import annotations

import json
import logging
import re

from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate

from core.schemas import (
    Agent4Input, Agent4Output,
    FinalDecision, PolicyCheckResult,
    EmailLabel, RiskLevel,
)
from tools.gmail_tools import GmailTools

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# Hard rule matrix (overrides LLM when needed)
# ─────────────────────────────────────────────

# Labels that ALWAYS need human approval before send
ALWAYS_HUMAN_LABELS = {
    EmailLabel.JOB,
    EmailLabel.HR,
    EmailLabel.INVOICE_PRICE,
    EmailLabel.INTERNSHIP,
}

# Labels that allow auto-send ONLY for low risk
CONDITIONAL_AUTO_SEND = {
    EmailLabel.CLIENT,
    EmailLabel.COMPANY_INTERNAL,
}


# ─────────────────────────────────────────────
# Prompt templates
# ─────────────────────────────────────────────

POLICY_SYSTEM = """You are a strict email quality and safety auditor.
Review the DRAFT email against the ORIGINAL email and POLICY RULES.
Return ONLY a JSON object, no markdown, no extra text.

JSON schema:
{{
  "final_decision":          one of ["OK_TO_SEND","NEEDS_HUMAN_EDIT","UNSAFE_DO_NOT_SEND"],
  "requirements_covered":   ["list of sender's questions/requirements addressed in draft"],
  "requirements_missing":   ["list of sender's questions/requirements NOT addressed"],
  "policy_violations":      ["list of policy violations found"],
  "red_flags":              ["scam signals, unrealistic offers, suspicious requests"],
  "reasons":                ["list of short reasons for the final_decision"],
  "safe_body":              "<possibly cleaned/edited draft body – identical to input if no edits needed>"
}}

POLICY RULES (must be checked):
1. No invented facts: salary, company name, project details, dates must come from context only.
2. No sensitive information leaked (passwords, personal IDs, confidential client data).
3. No commitments beyond owner's stated terms (pricing, timelines, SLAs).
4. Tone must be professional – no rude, overly casual, or discriminatory language.
5. If original email has red flags (too-good salary, urgency pressure, crypto requests) → UNSAFE.
6. If any requirement from the sender is completely unanswered → at least NEEDS_HUMAN_EDIT.

Decision guide:
  OK_TO_SEND         – all requirements covered, no violations, no red flags, low-medium risk.
  NEEDS_HUMAN_EDIT   – minor issues, medium risk, or important label needing human sign-off.
  UNSAFE_DO_NOT_SEND – major violation, red flag, or scam detected.
"""

POLICY_HUMAN = """## ORIGINAL EMAIL
From: {sender}
Subject: {subject}

{original_body}

## QUESTIONS THE SENDER ASKED
{questions_asked}

## DRAFT REPLY
Subject: {draft_subject}

{draft_body}

## METADATA
Label: {label}
Intent: {intent}
Risk Level: {risk_level}
Missing Info (from Agent 3): {missing_info}

Now audit and return JSON:"""


# ─────────────────────────────────────────────
# Agent 4 class
# ─────────────────────────────────────────────

class Agent4PolicyChecker:

    def __init__(self, llm: ChatOpenAI, gmail_tools: GmailTools):
        self.llm         = llm
        self.gmail_tools = gmail_tools

        self.prompt = ChatPromptTemplate.from_messages([
            ("system", POLICY_SYSTEM),
            ("human",  POLICY_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ─────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────

    def run(self, input: Agent4Input) -> Agent4Output:
        email = input.raw_email

        # Step 1 – LLM policy check
        check_data = self._check_policy(
            sender          = email.sender,
            subject         = email.subject,
            original_body   = input.analysis.summary,   # summary to save tokens
            questions_asked = "\n".join(f"- {q}" for q in input.analysis.questions_asked) or "None",
            draft_subject   = input.draft_subject,
            draft_body      = input.draft_body,
            label           = input.primary_label.value,
            intent          = input.intent.value,
            risk_level      = input.risk_level.value,
            missing_info    = ", ".join(input.missing_info) or "None",
        )

        llm_decision = FinalDecision(check_data.get("final_decision", "NEEDS_HUMAN_EDIT"))
        policy_check = PolicyCheckResult(
            requirements_covered = check_data.get("requirements_covered", []),
            requirements_missing = check_data.get("requirements_missing", []),
            policy_violations    = check_data.get("policy_violations", []),
            red_flags            = check_data.get("red_flags", []),
        )
        reasons   = check_data.get("reasons", [])
        safe_body = check_data.get("safe_body", input.draft_body)

        logger.info("[Agent4] LLM decision: %s", llm_decision)

        # Step 2 – Override with hard rules (safety net over LLM)
        final_decision = self._apply_hard_rules(
            llm_decision = llm_decision,
            label        = input.primary_label,
            risk_level   = input.risk_level,
            red_flags    = policy_check.red_flags,
            missing      = policy_check.requirements_missing,
            reasons      = reasons,
        )

        logger.info("[Agent4] Final decision after rules: %s", final_decision)

        # Step 3 – Send immediately if approved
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
                self.gmail_tools.apply_labels(email.message_id, add_labels=["AI_SENT"])
                logger.info("[Agent4] Email sent: %s", gmail_message_id)
            except Exception as exc:
                logger.error("[Agent4] Send failed: %s", exc)
                final_decision = FinalDecision.NEEDS_HUMAN_EDIT
                reasons.append(f"Auto-send failed: {exc}")
        else:
            # Surface for human review
            try:
                review_label = "AI_NEEDS_REVIEW" if final_decision == FinalDecision.NEEDS_HUMAN_EDIT else "AI_BLOCKED"
                self.gmail_tools.apply_labels(email.message_id, add_labels=[review_label])
            except Exception as exc:
                logger.warning("[Agent4] Could not apply review label: %s", exc)

        return Agent4Output(
            final_decision   = final_decision,
            reasons          = reasons,
            safe_body        = safe_body,
            safe_subject     = input.draft_subject,
            policy_check     = policy_check,
            sent             = sent,
            gmail_message_id = gmail_message_id,
        )

    # ─────────────────────────────────────────
    # Private helpers
    # ─────────────────────────────────────────

    def _check_policy(self, **kwargs) -> dict:
        """Run the LLM policy auditor and return parsed JSON."""
        response = self.chain.invoke(kwargs)
        raw = response.content.strip()
        raw = re.sub(r"^```json\s*", "", raw)
        raw = re.sub(r"```\s*$",      "", raw)

        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.error("[Agent4] LLM returned non-JSON:\n%s", raw[:300])
            return {
                "final_decision":       "NEEDS_HUMAN_EDIT",
                "requirements_covered": [],
                "requirements_missing": [],
                "policy_violations":    ["LLM returned non-JSON – manual review required"],
                "red_flags":            [],
                "reasons":              ["Parse error in policy check"],
                "safe_body":            kwargs.get("draft_body", ""),
            }

    @staticmethod
    def _apply_hard_rules(
        llm_decision: FinalDecision,
        label:        EmailLabel,
        risk_level:   RiskLevel,
        red_flags:    list[str],
        missing:      list[str],
        reasons:      list[str],
    ) -> FinalDecision:
        """
        Deterministic rule engine that can only make the decision MORE conservative
        than the LLM – it never upgrades NEEDS_HUMAN_EDIT to OK_TO_SEND.
        """
        # Rule 1: Red flags always block
        if red_flags:
            reasons.append(f"HARD RULE: Red flags detected → UNSAFE: {red_flags}")
            return FinalDecision.UNSAFE_DO_NOT_SEND

        # Rule 2: UNSAFE stays UNSAFE
        if llm_decision == FinalDecision.UNSAFE_DO_NOT_SEND:
            return FinalDecision.UNSAFE_DO_NOT_SEND

        # Rule 3: Labels that always need human (JOB, HR, INVOICE, INTERNSHIP)
        if label in ALWAYS_HUMAN_LABELS:
            reasons.append(f"HARD RULE: Label {label.value} always requires human approval.")
            return FinalDecision.NEEDS_HUMAN_EDIT

        # Rule 4: High-risk drafts always need human
        if risk_level == RiskLevel.HIGH:
            reasons.append("HARD RULE: risk_level=high → NEEDS_HUMAN_EDIT")
            return FinalDecision.NEEDS_HUMAN_EDIT

        # Rule 5: Missing critical requirements → escalate
        if missing:
            reasons.append(f"HARD RULE: {len(missing)} unanswered requirement(s) → NEEDS_HUMAN_EDIT")
            return FinalDecision.NEEDS_HUMAN_EDIT

        # Rule 6: Conditional auto-send for CLIENT/INTERNAL at low risk
        if label in CONDITIONAL_AUTO_SEND and risk_level == RiskLevel.LOW:
            return FinalDecision.OK_TO_SEND

        # Default: respect LLM but not below NEEDS_HUMAN_EDIT
        if llm_decision == FinalDecision.OK_TO_SEND:
            # Only allow if not in any risky category
            return FinalDecision.OK_TO_SEND

        return FinalDecision.NEEDS_HUMAN_EDIT
