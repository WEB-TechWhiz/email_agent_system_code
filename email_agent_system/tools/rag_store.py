"""
tools/rag_store.py
==================
Vector memory layer used by Agent 1 (writes) and Agent 3 (reads).
Uses ChromaDB as the local vector store + OpenAI embeddings.
Swap the embeddings class for any LangChain-compatible provider.
"""

from __future__ import annotations

import uuid
import logging
from typing import Any, Optional

from langchain_community.vectorstores import Chroma
from langchain_openai import OpenAIEmbeddings
from langchain.schema import Document

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────

EMAILS_COLLECTION  = "emails"
DOCS_COLLECTION    = "knowledge_docs"
DEFAULT_TOP_K      = 5
EMBEDDING_MODEL    = "text-embedding-3-small"


# ─────────────────────────────────────────────
# RAG Store
# ─────────────────────────────────────────────

class RAGStore:
    """
    Thin wrapper around Chroma with two collections:
      - 'emails'         : every processed email + its reply (written by Agent 1 only)
      - 'knowledge_docs' : CV, policies, pricing, templates (loaded once at startup)
    """

    def __init__(self, persist_directory: str = "./chroma_db", openai_api_key: str = ""):
        self.embeddings = OpenAIEmbeddings(
            model=EMBEDDING_MODEL,
            openai_api_key=openai_api_key,
        )
        self._emails_store = Chroma(
            collection_name=EMAILS_COLLECTION,
            embedding_function=self.embeddings,
            persist_directory=persist_directory,
        )
        self._docs_store = Chroma(
            collection_name=DOCS_COLLECTION,
            embedding_function=self.embeddings,
            persist_directory=persist_directory,
        )
        logger.info("RAGStore initialised at %s", persist_directory)

    # ─────────────────────────────────────────
    # Write (Agent 1 only)
    # ─────────────────────────────────────────

    def store_email(
        self,
        normalized_body:  str,
        message_id:       str,
        thread_id:        str,
        sender:           str,
        subject:          str,
        label:            str,
        sender_type:      str,
        topic:            str,
        urgency:          str,
        date:             str,
        reply_body:       Optional[str] = None,
    ) -> str:
        """
        Embed and persist an email.  If reply_body is provided it is
        concatenated so that future retrieval surfaces both email + reply.
        Returns the memory_id (UUID string).
        """
        memory_id = str(uuid.uuid4())

        content_parts = [f"Subject: {subject}", f"From: {sender}", normalized_body]
        if reply_body:
            content_parts.append(f"\n---MY REPLY---\n{reply_body}")
        content = "\n".join(content_parts)

        doc = Document(
            page_content=content,
            metadata={
                "memory_id":   memory_id,
                "message_id":  message_id,
                "thread_id":   thread_id,
                "sender":      sender,
                "subject":     subject,
                "label":       label,
                "sender_type": sender_type,
                "topic":       topic,
                "urgency":     urgency,
                "date":        date,
                "has_reply":   bool(reply_body),
            },
        )
        self._emails_store.add_documents([doc], ids=[memory_id])
        logger.info("Stored email %s as memory_id=%s", message_id, memory_id)
        return memory_id

    def load_knowledge_doc(self, content: str, source: str, doc_type: str) -> str:
        """
        Add a knowledge document (CV, policy, pricing sheet, etc.).
        Call this at startup or whenever docs are updated.
        """
        doc_id = str(uuid.uuid4())
        doc = Document(
            page_content=content,
            metadata={"source": source, "doc_type": doc_type, "doc_id": doc_id},
        )
        self._docs_store.add_documents([doc], ids=[doc_id])
        logger.info("Loaded knowledge doc: %s (%s)", source, doc_type)
        return doc_id

    # ─────────────────────────────────────────
    # Read (Agent 3)
    # ─────────────────────────────────────────

    def retrieve_similar_emails(
        self,
        query:       str,
        label:       Optional[str] = None,
        top_k:       int = DEFAULT_TOP_K,
    ) -> list[dict[str, Any]]:
        """
        Similarity search over the emails collection.
        Optionally filter by label (e.g. 'JOB').
        """
        where = {"label": label} if label else None
        try:
            results = self._emails_store.similarity_search_with_score(
                query=query,
                k=top_k,
                filter=where,
            )
        except Exception as exc:
            logger.warning("Email retrieval failed: %s", exc)
            return []

        return [
            {
                "content":  doc.page_content,
                "metadata": doc.metadata,
                "score":    float(score),
            }
            for doc, score in results
        ]

    def retrieve_knowledge_docs(
        self,
        query:    str,
        doc_type: Optional[str] = None,
        top_k:    int = 3,
    ) -> list[dict[str, Any]]:
        """Similarity search over knowledge docs (CV, policies, pricing)."""
        where = {"doc_type": doc_type} if doc_type else None
        try:
            results = self._docs_store.similarity_search_with_score(
                query=query,
                k=top_k,
                filter=where,
            )
        except Exception as exc:
            logger.warning("Doc retrieval failed: %s", exc)
            return []

        return [
            {
                "content":  doc.page_content,
                "metadata": doc.metadata,
                "score":    float(score),
            }
            for doc, score in results
        ]

    def retrieve_all_context(
        self,
        query:       str,
        label:       Optional[str] = None,
        email_top_k: int = DEFAULT_TOP_K,
        doc_top_k:   int = 3,
    ) -> tuple[list[dict], list[dict], list[float]]:
        """
        Convenience method: returns (similar_emails, relevant_docs, all_scores).
        Used by Agent 3 to assemble its RAG context block.
        """
        emails = self.retrieve_similar_emails(query=query, label=label, top_k=email_top_k)
        docs   = self.retrieve_knowledge_docs(query=query, top_k=doc_top_k)
        scores = [e["score"] for e in emails] + [d["score"] for d in docs]
        return emails, docs, scores
