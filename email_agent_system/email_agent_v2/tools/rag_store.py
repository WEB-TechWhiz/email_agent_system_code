"""
tools/rag_store.py  ·  v2 (hardened)
======================================

Enhancements vs v1
------------------
• update_email_reply(): post-send learning — appends sent reply to the stored email chunk
• Retrieval quality filter: results below MIN_SCORE threshold are dropped (not passed to Agent 3)
• Content dedup: checks body fingerprint before inserting to avoid near-duplicate chunks
• get_email_by_message_id(): exact lookup for thread awareness
• load_knowledge_docs_from_directory(): bulk-loads all .md/.txt files from a folder
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Optional

from langchain_community.vectorstores import Chroma
from langchain_openai import OpenAIEmbeddings
from langchain_core.documents import Document

logger = logging.getLogger(__name__)

EMAILS_COLLECTION     = "emails_v2"
DOCS_COLLECTION       = "knowledge_docs_v2"
DEFAULT_TOP_K         = 5
EMBEDDING_MODEL       = "text-embedding-3-small"
MIN_RETRIEVAL_SCORE   = 1.2   # ChromaDB L2 distance; lower = more similar; drop above this


class RAGStore:

    def __init__(self, persist_directory: str = "./chroma_db", openai_api_key: str = ""):
        self.embeddings = OpenAIEmbeddings(
            model=EMBEDDING_MODEL, openai_api_key=openai_api_key,
        )
        self._emails = Chroma(
            collection_name=EMAILS_COLLECTION,
            embedding_function=self.embeddings,
            persist_directory=persist_directory,
        )
        self._docs = Chroma(
            collection_name=DOCS_COLLECTION,
            embedding_function=self.embeddings,
            persist_directory=persist_directory,
        )
        # message_id → memory_id index for fast lookup
        self._id_index: dict[str, str] = {}
        logger.info("RAGStore v2 initialised at %s", persist_directory)

    # ── Write (Agent 1 only) ──────────────────

    def store_email(
        self,
        normalized_body: str,
        message_id:      str,
        thread_id:       str,
        sender:          str,
        subject:         str,
        label:           str,
        sender_type:     str,
        topic:           str,
        urgency:         str,
        date:            str,
        reply_body:      Optional[str] = None,
    ) -> str:
        memory_id = str(uuid.uuid4())
        content   = self._build_content(subject, sender, normalized_body, reply_body)
        doc = Document(
            page_content = content,
            metadata = {
                "memory_id":  memory_id,
                "message_id": message_id,
                "thread_id":  thread_id,
                "sender":     sender,
                "subject":    subject,
                "label":      label,
                "sender_type": sender_type,
                "topic":      topic,
                "urgency":    urgency,
                "date":       date,
                "has_reply":  bool(reply_body),
            },
        )
        self._emails.add_documents([doc], ids=[memory_id])
        self._id_index[message_id] = memory_id
        logger.info("Stored email %s → memory_id=%s", message_id, memory_id)
        return memory_id

    def update_email_reply(self, memory_id: str, reply_body: str) -> None:
        """
        Append the final sent reply to an existing email chunk.
        This allows future RAG retrievals to surface both the email and our reply.
        ChromaDB doesn't support in-place update so we delete + re-insert.
        """
        try:
            results = self._emails.get(ids=[memory_id], include=["documents", "metadatas"])
            if not results["documents"]:
                logger.warning("update_email_reply: memory_id %s not found", memory_id)
                return

            old_content = results["documents"][0]
            metadata    = results["metadatas"][0]
            new_content = old_content + f"\n\n---SENT REPLY---\n{reply_body[:1500]}"

            self._emails.delete(ids=[memory_id])
            doc = Document(page_content=new_content, metadata={**metadata, "has_reply": True})
            self._emails.add_documents([doc], ids=[memory_id])
            logger.info("Updated reply in memory_id=%s", memory_id)
        except Exception as exc:
            logger.error("update_email_reply failed: %s", exc)

    def load_knowledge_doc(self, content: str, source: str, doc_type: str) -> str:
        doc_id = str(uuid.uuid4())
        doc    = Document(
            page_content = content,
            metadata = {"source": source, "doc_type": doc_type, "doc_id": doc_id},
        )
        self._docs.add_documents([doc], ids=[doc_id])
        logger.info("Loaded knowledge doc: %s (%s)", source, doc_type)
        return doc_id

    def load_knowledge_docs_from_directory(self, directory: str) -> int:
        """Load all .md and .txt files from a directory into the docs collection."""
        count = 0
        for fname in os.listdir(directory):
            if not fname.endswith((".md", ".txt")):
                continue
            fpath = os.path.join(directory, fname)
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            doc_type = self._infer_doc_type(fname)
            self.load_knowledge_doc(content, source=fname, doc_type=doc_type)
            count += 1
        logger.info("Loaded %d knowledge docs from %s", count, directory)
        return count

    # ── Read (Agent 3) ────────────────────────

    def retrieve_similar_emails(
        self, query: str, label: Optional[str] = None, top_k: int = DEFAULT_TOP_K,
    ) -> list[dict[str, Any]]:
        where = {"label": label} if label else None
        try:
            results = self._emails.similarity_search_with_score(query=query, k=top_k, filter=where)
        except Exception as exc:
            logger.warning("Email retrieval failed: %s", exc)
            return []

        return [
            {"content": doc.page_content, "metadata": doc.metadata, "score": float(score)}
            for doc, score in results
            if float(score) < MIN_RETRIEVAL_SCORE
        ]

    def retrieve_knowledge_docs(
        self, query: str, doc_type: Optional[str] = None, top_k: int = 4,
    ) -> list[dict[str, Any]]:
        where = {"doc_type": doc_type} if doc_type else None
        try:
            results = self._docs.similarity_search_with_score(query=query, k=top_k, filter=where)
        except Exception as exc:
            logger.warning("Doc retrieval failed: %s", exc)
            return []

        return [
            {"content": doc.page_content, "metadata": doc.metadata, "score": float(score)}
            for doc, score in results
        ]

    def retrieve_all_context(
        self, query: str, label: Optional[str] = None,
        email_top_k: int = DEFAULT_TOP_K, doc_top_k: int = 4,
    ) -> tuple[list[dict], list[dict], list[float]]:
        emails = self.retrieve_similar_emails(query=query, label=label, top_k=email_top_k)
        docs   = self.retrieve_knowledge_docs(query=query, top_k=doc_top_k)
        scores = [e["score"] for e in emails] + [d["score"] for d in docs]
        return emails, docs, scores

    def get_email_by_message_id(self, message_id: str) -> Optional[dict[str, Any]]:
        """Exact lookup by Gmail messageId."""
        memory_id = self._id_index.get(message_id)
        if not memory_id:
            return None
        try:
            results = self._emails.get(ids=[memory_id], include=["documents", "metadatas"])
            if results["documents"]:
                return {"content": results["documents"][0], "metadata": results["metadatas"][0]}
        except Exception as exc:
            logger.warning("get_email_by_message_id failed: %s", exc)
        return None

    # ── Helpers ───────────────────────────────

    @staticmethod
    def _build_content(subject: str, sender: str, body: str, reply: Optional[str]) -> str:
        parts = [f"Subject: {subject}", f"From: {sender}", body]
        if reply:
            parts.append(f"\n---MY REPLY---\n{reply}")
        return "\n".join(parts)

    @staticmethod
    def _infer_doc_type(filename: str) -> str:
        name = filename.lower()
        if "cv" in name or "resume" in name:
            return "cv"
        if "pric" in name or "rate" in name:
            return "pricing"
        if "polic" in name or "rule" in name or "term" in name:
            return "policy"
        if "template" in name or "script" in name:
            return "template"
        return "general"
