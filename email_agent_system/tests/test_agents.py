"""
tests/test_agents.py
=====================
Unit tests for Agent 1–4 using mocked LLM and tool dependencies.
Run with: pytest tests/ -v
"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from core.schemas import (
    RawEmail, EmailAnalysis,
    SenderType, TopicType, UrgencyLevel,
    EmailLabel, RouteAction, DraftIntent, RiskLevel,
    Agent1Input, Agent2Input, Agent3Input, Agent4Input,
)
from agents.agent1_analyzer import Agent1Analyzer, normalize_email_body
from agents.agent2_router   import Agent2Router, compute_route_action
from agents.agent3_drafter  import Agent3Drafter
from agents.agent4_policy   import Agent4PolicyChecker, Agent4PolicyChecker as A4


# ─────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────

@pytest.fixture
def sample_email():
    return RawEmail(
        message_id  = "msg_001",
        thread_id   = "thread_001",
        sender      = "recruiter@techcorp.com",
        recipients  = ["me@example.com"],
        subject     = "Software Engineer role at TechCorp – £80k",
        body_html   = "<p>Hi, we have an exciting <b>Python</b> role. Interested?</p>",
        body_text   = "Hi, we have an exciting Python role. Interested?",
        date        = datetime(2024, 3, 15, 10, 0, 0),
        gmail_labels= ["INBOX"],
    )


@pytest.fixture
def sample_analysis():
    return EmailAnalysis(
        sender_type     = SenderType.RECRUITER,
        topic           = TopicType.JOB,
        urgency         = UrgencyLevel.NORMAL,
        summary         = "Recruiter from TechCorp offering Python SE role at £80k.",
        key_entities    = ["TechCorp", "Python", "£80k", "Software Engineer"],
        questions_asked = ["Are you interested in this role?"],
    )


def _mock_llm(response_json: dict):
    """Return a mock ChatOpenAI that always returns response_json serialized."""
    llm = MagicMock()
    chain_mock = MagicMock()
    chain_mock.invoke.return_value = MagicMock(content=json.dumps(response_json))
    llm.__or__ = MagicMock(return_value=chain_mock)   # supports `llm | prompt`
    return llm, chain_mock


# ─────────────────────────────────────────────
# normalize_email_body
# ─────────────────────────────────────────────

class TestNormalizeEmailBody:
    def test_html_to_markdown(self):
        html = "<h1>Hello</h1><p>World</p>"
        result = normalize_email_body(html)
        assert "Hello" in result
        assert "World" in result

    def test_falls_back_to_plain(self):
        result = normalize_email_body("", plain_body="Plain text email")
        assert result == "Plain text email"

    def test_empty_returns_placeholder(self):
        result = normalize_email_body("", plain_body=None)
        assert "No readable body" in result

    def test_strips_script_tags(self):
        html = "<script>alert('xss')</script><p>Safe content</p>"
        result = normalize_email_body(html)
        assert "alert" not in result
        assert "Safe content" in result


# ─────────────────────────────────────────────
# Agent 1
# ─────────────────────────────────────────────

class TestAgent1Analyzer:
    def test_run_returns_valid_output(self, sample_email):
        rag_store = MagicMock()
        rag_store.store_email.return_value = "mem_abc123"

        llm_response = {
            "sender_type":     "recruiter",
            "topic":           "job",
            "urgency":         "normal",
            "summary":         "Recruiter offering Python role.",
            "key_entities":    ["TechCorp", "Python"],
            "questions_asked": ["Interested?"],
        }

        with patch("agents.agent1_analyzer.ChatPromptTemplate") as mock_prompt:
            chain_mock = MagicMock()
            chain_mock.invoke.return_value = MagicMock(content=json.dumps(llm_response))
            mock_prompt.from_messages.return_value.__or__ = MagicMock(return_value=chain_mock)

            llm = MagicMock()
            agent = Agent1Analyzer(llm=llm, rag_store=rag_store)
            agent.chain = chain_mock   # inject directly

            out = agent.run(Agent1Input(raw_email=sample_email))

        assert out.memory_id == "mem_abc123"
        assert out.analysis.sender_type == SenderType.RECRUITER
        assert out.analysis.topic       == TopicType.JOB
        assert len(out.normalized_body) > 0
        rag_store.store_email.assert_called_once()

    def test_rag_write_called_with_correct_metadata(self, sample_email):
        rag_store = MagicMock()
        rag_store.store_email.return_value = "mem_xyz"

        llm_response = {
            "sender_type": "recruiter", "topic": "job", "urgency": "high",
            "summary": "Test", "key_entities": [], "questions_asked": [],
        }
        chain_mock = MagicMock()
        chain_mock.invoke.return_value = MagicMock(content=json.dumps(llm_response))

        agent = Agent1Analyzer(llm=MagicMock(), rag_store=rag_store)
        agent.chain = chain_mock
        agent.run(Agent1Input(raw_email=sample_email))

        call_kwargs = rag_store.store_email.call_args.kwargs
        assert call_kwargs["message_id"] == "msg_001"
        assert call_kwargs["thread_id"]  == "thread_001"
        assert call_kwargs["sender"]     == "recruiter@techcorp.com"


# ─────────────────────────────────────────────
# Agent 2 routing logic
# ─────────────────────────────────────────────

class TestAgent2RoutingMatrix:
    @pytest.mark.parametrize("label,conf,expected", [
        (EmailLabel.SPAM,       0.95, RouteAction.ARCHIVE_ONLY),
        (EmailLabel.NEWSLETTER, 0.90, RouteAction.NO_DRAFT),
        (EmailLabel.PROMO,      0.85, RouteAction.NO_DRAFT),
        (EmailLabel.UNCERTAIN,  0.90, RouteAction.HUMAN_REVIEW_ONLY),
        (EmailLabel.JOB,        0.50, RouteAction.HUMAN_REVIEW_ONLY),   # low confidence
        (EmailLabel.JOB,        0.92, RouteAction.SEND_TO_AGENT_3),
        (EmailLabel.HR,         0.88, RouteAction.SEND_TO_AGENT_3),
        (EmailLabel.CLIENT,     0.95, RouteAction.SEND_TO_AGENT_3),
    ])
    def test_route_action(self, label, conf, expected):
        assert compute_route_action(label, conf) == expected

    def test_low_confidence_forces_uncertain(self, sample_email, sample_analysis):
        gmail = MagicMock()
        gmail.apply_labels.return_value = {"labelIds": []}
        gmail.archive_message.return_value = {}

        llm_response = {
            "primary_label": "JOB",
            "confidence":    0.45,   # below 0.8 threshold
            "reason":        "Ambiguous email",
        }
        chain_mock = MagicMock()
        chain_mock.invoke.return_value = MagicMock(content=json.dumps(llm_response))

        agent = Agent2Router(llm=MagicMock(), gmail_tools=gmail)
        agent.chain = chain_mock

        out = agent.run(Agent2Input(
            raw_email=sample_email,
            analysis=sample_analysis,
            normalized_body="Test body",
        ))

        assert out.primary_label == EmailLabel.UNCERTAIN
        assert out.action        == RouteAction.HUMAN_REVIEW_ONLY


# ─────────────────────────────────────────────
# Agent 4 hard rules
# ─────────────────────────────────────────────

class TestAgent4HardRules:
    @pytest.mark.parametrize("label,risk,red_flags,missing,llm_decision,expected", [
        # Red flags always block
        (EmailLabel.CLIENT, RiskLevel.LOW, ["crypto request"], [], "OK_TO_SEND", "UNSAFE_DO_NOT_SEND"),
        # JOB always needs human even if LLM says OK
        (EmailLabel.JOB,    RiskLevel.LOW, [], [], "OK_TO_SEND", "NEEDS_HUMAN_EDIT"),
        # HR always needs human
        (EmailLabel.HR,     RiskLevel.LOW, [], [], "OK_TO_SEND", "NEEDS_HUMAN_EDIT"),
        # High risk escalates
        (EmailLabel.CLIENT, RiskLevel.HIGH, [], [], "OK_TO_SEND", "NEEDS_HUMAN_EDIT"),
        # Missing requirements escalate
        (EmailLabel.CLIENT, RiskLevel.LOW, [], ["salary"], "OK_TO_SEND", "NEEDS_HUMAN_EDIT"),
        # CLIENT low risk with clean draft can auto-send
        (EmailLabel.CLIENT, RiskLevel.LOW, [], [], "OK_TO_SEND", "OK_TO_SEND"),
    ])
    def test_hard_rules(self, label, risk, red_flags, missing, llm_decision, expected):
        from core.schemas import FinalDecision
        result = A4._apply_hard_rules(
            llm_decision = FinalDecision(llm_decision),
            label        = label,
            risk_level   = risk,
            red_flags    = red_flags,
            missing      = missing,
            reasons      = [],
        )
        assert result.value == expected


# ─────────────────────────────────────────────
# Integration: Agent 1 → 2 → 3 → 4 (mocked)
# ─────────────────────────────────────────────

class TestPipelineIntegration:
    def test_job_email_flow(self, sample_email, sample_analysis):
        """
        Full pipeline smoke test: JOB email should:
        - Get labeled JOB
        - Route to Agent 3
        - Produce a draft
        - Agent 4 should surface for HUMAN_EDIT (hard rule for JOB)
        """
        from core.schemas import FinalDecision

        rag_store = MagicMock()
        rag_store.store_email.return_value = "mem_test"
        rag_store.retrieve_all_context.return_value = ([], [], [])

        gmail = MagicMock()
        gmail.apply_labels.return_value   = {"labelIds": []}
        gmail.archive_message.return_value= {}
        gmail.create_draft.return_value   = {"id": "draft_test"}

        # Agent 1 chain
        a1_chain = MagicMock()
        a1_chain.invoke.return_value = MagicMock(content=json.dumps({
            "sender_type": "recruiter", "topic": "job", "urgency": "normal",
            "summary": "Job offer", "key_entities": ["TechCorp"], "questions_asked": [],
        }))

        # Agent 2 chain
        a2_chain = MagicMock()
        a2_chain.invoke.return_value = MagicMock(content=json.dumps({
            "primary_label": "JOB", "confidence": 0.95, "reason": "Clear job offer",
        }))

        # Agent 3 chain
        a3_chain = MagicMock()
        a3_chain.invoke.return_value = MagicMock(content=json.dumps({
            "subject": "Re: Job", "body": "Thank you for reaching out...",
            "intent": "respond", "risk_level": "low", "missing_info": [],
        }))

        # Agent 4 chain
        a4_chain = MagicMock()
        a4_chain.invoke.return_value = MagicMock(content=json.dumps({
            "final_decision": "OK_TO_SEND",
            "requirements_covered": [], "requirements_missing": [],
            "policy_violations": [], "red_flags": [],
            "reasons": ["All good"], "safe_body": "Thank you for reaching out...",
        }))

        llm = MagicMock()
        a1 = Agent1Analyzer(llm, rag_store);  a1.chain = a1_chain
        a2 = Agent2Router(llm, gmail);         a2.chain = a2_chain
        a3 = Agent3Drafter(llm, rag_store, gmail); a3.chain = a3_chain
        a4 = Agent4PolicyChecker(llm, gmail);  a4.chain = a4_chain

        # Run individually (pipeline graph needs LangGraph setup)
        from core.schemas import Agent1Input, Agent2Input, Agent3Input, Agent4Input

        out1 = a1.run(Agent1Input(raw_email=sample_email))
        out2 = a2.run(Agent2Input(raw_email=sample_email, analysis=out1.analysis, normalized_body=out1.normalized_body))
        out3 = a3.run(Agent3Input(raw_email=sample_email, analysis=out1.analysis, normalized_body=out1.normalized_body, primary_label=out2.primary_label))
        out4 = a4.run(Agent4Input(
            raw_email=sample_email, analysis=out1.analysis,
            primary_label=out2.primary_label, draft_subject=out3.draft_subject,
            draft_body=out3.draft_body, intent=out3.intent,
            risk_level=out3.risk_level, missing_info=out3.missing_info,
        ))

        assert out2.primary_label == EmailLabel.JOB
        assert out2.action        == RouteAction.SEND_TO_AGENT_3
        assert "Thank you" in out3.draft_body
        # Hard rule: JOB label → always NEEDS_HUMAN_EDIT
        assert out4.final_decision == FinalDecision.NEEDS_HUMAN_EDIT
        assert out4.sent is False
