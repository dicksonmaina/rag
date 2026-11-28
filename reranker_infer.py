"""
reranker_infer.py
------------------
Async-safe, session-aware re-ranker for Telegram bot RAG pipelines.

Designed for:
  - Per-user and per-chat frequency tracking in Redis
  - Async/await friendly (python-telegram-bot, aiogram, etc.)
  - Hot-reload after retraining without restarting the bot
  - Graceful fallback when no model is present

Usage:

    from reranker_infer import RerankerService
    import redis

    r = redis.Redis(host="localhost", port=6379, decode_responses=True)
    service = RerankerService(r)

    # Async handler:
    reranked = await service.rerank_async(query, chroma_results, user_id=str(user.id), chat_id=str(chat.id))

    # Sync fallback:
    reranked = service.rerank(query, chroma_results, user_id=str(user.id), chat_id=str(chat.id))

Backward-compatible function interface (drop into enterprise_rag.py):

    from reranker_infer import rerank_results
    results = collection.query(query_texts=[query], n_results=10,
                                include=["documents", "distances", "metadatas"])
    reranked = rerank_results(query, results, redis_client)
    top_docs = reranked[:top_k]
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import redis

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = int(os.environ.get("RAG_DEFAULT_TTL_SECONDS", "86400"))


def _query_hash(query: str) -> str:
    """Deterministic short hash for Redis keys (stable across bot restarts)."""
    return hashlib.sha256(query.encode()).hexdigest()[:16]


class RerankerService:
    """
    Thread-safe, async-friendly re-ranker service for Telegram bot sessions.

    Tracks query frequency per user, per chat, and globally in Redis.
    Lazily loads the scikit-learn MLP model on first inference call.
    """

    def __init__(self, redis_client: redis.Redis):
        self._redis = redis_client
        self._model = None
        self._scaler = None
        self._lock = threading.Lock()
        self._model_path = os.environ.get("RAG_MODEL_OUT", "reranker_model.joblib")
        self._scaler_path = os.environ.get("RAG_SCALER_OUT", "reranker_scaler.joblib")
        self._load_attempted = False

    def _load_model(self) -> None:
        if self._load_attempted:
            return
        with self._lock:
            if self._model is not None:
                return
            try:
                self._model = joblib.load(self._model_path)
                self._scaler = joblib.load(self._scaler_path)
                logger.info("Loaded re-ranker model from %s", self._model_path)
            except FileNotFoundError:
                logger.warning("No re-ranker model found at %s; using raw similarity", self._model_path)
                self._model = None
                self._scaler = None
            self._load_attempted = True

    def reload(self) -> None:
        """Force reload the model from disk (call after retraining)."""
        with self._lock:
            self._model = None
            self._scaler = None
            self._load_attempted = False
        self._load_model()

    @property
    def ready(self) -> bool:
        return self._model is not None

    def _get_frequency(self, query: str, user_id: Optional[str] = None, chat_id: Optional[str] = None) -> int:
        qh = _query_hash(query)
        keys = []
        if user_id:
            keys.append(f"rag:freq:user:{user_id}:{qh}")
        if chat_id:
            keys.append(f"rag:freq:chat:{chat_id}:{qh}")
        keys.append(f"rag:freq:global:{qh}")

        for key in keys:
            val = self._redis.get(key)
            if val is not None:
                try:
                    return max(1, int(val))
                except (ValueError, TypeError):
                    continue
        return 1

    def _record_frequency(self, query: str, user_id: Optional[str] = None, chat_id: Optional[str] = None) -> None:
        qh = _query_hash(query)
        keys = []
        if user_id:
            keys.append(f"rag:freq:user:{user_id}:{qh}")
        if chat_id:
            keys.append(f"rag:freq:chat:{chat_id}:{qh}")
        keys.append(f"rag:freq:global:{qh}")

        pipe = self._redis.pipeline()
        for key in keys:
            pipe.incr(key)
            pipe.expire(key, 86400)  # 24h rolling window
        pipe.execute()

    def _get_age_frac(self, query: str) -> float:
        """Mirror training `age_frac` from the query response TTL when available."""
        qh = _query_hash(query)
        key = f"rag:response:{qh}"
        ttl = self._redis.ttl(key)
        if ttl is None or ttl < 0:
            return 0.0
        ttl = max(ttl, 1)
        return min(1.0, max(0.0, 1.0 - (ttl / float(DEFAULT_TTL_SECONDS))))

    def rerank(
        self,
        query: str,
        chroma_results: Dict[str, Any],
        user_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        record: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Re-rank ChromaDB retrieval results.

        Args:
            query: User query text.
            chroma_results: Raw dict from ``collection.query(...)``.
            user_id: Telegram user ID for per-user frequency tracking.
            chat_id: Telegram chat ID for per-chat frequency tracking.
            record: Increment frequency counters after scoring.

        Returns:
            List of dicts sorted by learned score (descending).
        """
        self._load_model()

        docs = chroma_results.get("documents", [[]])[0]
        dists = chroma_results.get("distances", [[]])[0]
        metas = chroma_results.get("metadatas", None)

        if not docs:
            return []

        if metas is None or not isinstance(metas, list) or len(metas) == 0 or metas[0] is None:
            metas = [{} for _ in docs]
        else:
            row = metas[0] if metas else {}
            if not isinstance(row, list):
                metas = [meta if isinstance(meta, dict) else {} for meta in metas]
            else:
                metas = row

        if record:
            self._record_frequency(query, user_id, chat_id)

        repeat_count = self._get_frequency(query, user_id, chat_id)
        age_frac = self._get_age_frac(query)

        if self._model is None:
            return [
                {
                    "document": doc,
                    "similarity": 1.0 - dist,
                    "score": 1.0 - dist,
                    "metadata": meta,
                }
                for doc, dist, meta in zip(docs, dists, metas)
            ]

        scored = []
        for doc, dist, meta in zip(docs, dists, metas):
            similarity = 1.0 - dist
            feats = self._scaler.transform([[similarity, age_frac, math.log1p(repeat_count)]])
            score = float(self._model.predict(feats)[0])
            scored.append({
                "document": doc,
                "similarity": similarity,
                "score": score,
                "metadata": meta,
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored

    async def rerank_async(
        self,
        query: str,
        chroma_results: Dict[str, Any],
        user_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        record: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Async wrapper for re-ranking. Offloads CPU-bound inference
        to the default thread pool executor so the event loop stays free.
        """
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            lambda: self.rerank(query, chroma_results, user_id, chat_id, record),
        )

    def batch_rerank(
        self,
        queries: List[str],
        chroma_results_list: List[Dict[str, Any]],
        user_ids: Optional[List[Optional[str]]] = None,
        chat_ids: Optional[List[Optional[str]]] = None,
        record: bool = True,
    ) -> List[List[Dict[str, Any]]]:
        """
        Batch re-ranking for multiple queries.

        Useful for processing a backlog of Telegram messages or
        periodic re-scoring jobs.
        """
        n = len(queries)
        return [
            self.rerank(
                queries[i],
                chroma_results_list[i],
                user_ids[i] if user_ids else None,
                chat_ids[i] if chat_ids else None,
                record,
            )
            for i in range(n)
        ]


# Backward-compatible function interface for enterprise_rag.py
_service: Optional[RerankerService] = None


def get_service(redis_client: redis.Redis) -> RerankerService:
    """Get or create the global re-ranker service for this process."""
    global _service
    if _service is None:
        _service = RerankerService(redis_client)
    return _service


def rerank_results(
    query: str,
    chroma_results: dict,
    redis_client,
    user_id: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> list:
    """
    Backward-compatible drop-in function.

    Usage in enterprise_rag.py:

        from reranker_infer import rerank_results
        results = collection.query(query_texts=[query], n_results=10,
                                    include=["documents", "distances", "metadatas"])
        reranked = rerank_results(query, results, redis_client)
        top_docs = reranked[:top_k]
    """
    service = get_service(redis_client)
    return service.rerank(query, chroma_results, user_id=user_id, chat_id=chat_id)
