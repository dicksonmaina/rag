"""
train_reranker.py
------------------
Trains a small MLP re-ranker on top of the existing ChromaDB + Redis RAG stack.

Idea (borrowed from TikTok/Monolith, sized for a homelab):
  - Batch layer  = ChromaDB embeddings (stable, long-term "taste")
  - Real-time layer = Redis query/response log (recent behavior signal)
  - This script fuses both into one small trained model that re-ranks
    retrieval results better than raw cosine similarity alone.

Telegram bot sessions:
  Each bot instance (Mint, Windows, etc.) trains its own model file.
  Query frequency is tracked per-user and per-chat at inference time.
  The training script remains global — it learns general relevance signals
  from the aggregate log, then inference personalizes via frequency.

Requirements:
    pip install scikit-learn redis chromadb numpy joblib

Run:
    python train_reranker.py

Output:
    reranker_model.joblib
    reranker_scaler.joblib
    reranker_meta.json
"""

import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone

import numpy as np
import redis
import chromadb
from sklearn.neural_network import MLPRegressor
from sklearn.preprocessing import StandardScaler
import joblib

# ---- Config: reads env vars so the same script runs on Mint and Windows ----
# Mint  (Linux):   defaults below match enterprise_rag.py's existing paths
# Windows:         set RAG_CHROMA_PATH to C:\Users\user\RAG\chroma_db before running
#                   e.g. (PowerShell)  $env:RAG_CHROMA_PATH="C:\Users\user\RAG\chroma_db"
REDIS_HOST = os.environ.get("RAG_REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("RAG_REDIS_PORT", "6379"))
CHROMA_PATH = os.environ.get("RAG_CHROMA_PATH", "./chroma_db")
CHROMA_COLLECTION = os.environ.get("RAG_CHROMA_COLLECTION", "documents")
MODEL_OUT = os.environ.get("RAG_MODEL_OUT", "reranker_model.joblib")
SCALER_OUT = os.environ.get("RAG_SCALER_OUT", "reranker_scaler.joblib")


def connect():
    r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
    client = chromadb.PersistentClient(path=CHROMA_PATH)
    collection = client.get_or_create_collection(CHROMA_COLLECTION)
    return r, collection


def load_query_log(r: redis.Redis):
    """
    Pulls every cached query/response pair Redis already has
    (rag:embed:<hash>, rag:response:<hash>) plus timestamps if present.
    Falls back gracefully if your keys are hit with no metadata.
    """
    records = []
    for key in r.scan_iter(match="rag:response:*"):
        raw = r.get(key)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            # if you're storing plain strings, wrap minimally
            data = {"response": raw}
        ttl = r.ttl(key)
        records.append({
            "key": key,
            "query": data.get("query", ""),
            "response": data.get("response", ""),
            "ttl": ttl if ttl and ttl > 0 else 3600,
        })
    return records


def build_features(records, collection):
    """
    For each logged query, build (feature_vector, label) pairs against
    the docs actually retrieved for it, using:
      - cosine similarity (from ChromaDB)
      - recency (inferred from Redis TTL remaining -> reverse into age)
      - repeat frequency (how many times this query/topic reappeared)
    Label = proxy implicit feedback: frequency-weighted recency score.
    This is a bootstrap label, not ground truth -- refine once you have
    more signal (e.g. explicit thumbs up/down or dwell time from your bots).
    """
    X, y = [], []
    freq = {}
    for rec in records:
        freq[rec["query"]] = freq.get(rec["query"], 0) + 1

    for rec in records:
        q = rec["query"]
        if not q:
            continue
        try:
            result = collection.query(query_texts=[q], n_results=5,
                                       include=["distances", "embeddings"])
        except Exception:
            continue
        if not result.get("distances") or not result["distances"][0]:
            continue

        age_frac = 1 - (rec["ttl"] / 3600.0)  # 0 = fresh, 1 = about to expire
        repeat_count = freq[q]

        for dist in result["distances"][0]:
            similarity = 1 - dist  # chroma returns distance; convert to similarity
            features = [
                similarity,
                age_frac,
                math.log1p(repeat_count),
            ]
            # bootstrap label: repeated + fresh queries = higher relevance signal
            label = similarity * (1 + 0.3 * math.log1p(repeat_count)) * (1 - 0.2 * age_frac)
            X.append(features)
            y.append(label)

    return np.array(X), np.array(y)


def train(X, y):
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    model = MLPRegressor(
        hidden_layer_sizes=(64, 32),
        activation="relu",
        max_iter=2000,
        random_state=42,
    )
    model.fit(X_scaled, y)
    return model, scaler


def save_metadata(model_out, scaler_out, n_records, n_pairs, out_dir="."):
    meta = {
        "model_path": model_out,
        "scaler_path": scaler_out,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "n_query_records": n_records,
        "n_training_pairs": int(n_pairs),
        "feature_names": ["similarity", "age_frac", "log_frequency"],
        "model": "MLPRegressor(64, 32)",
        "label": "implicit_feedback_signal",
    }
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "reranker_meta.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    print(f"Saved metadata: {path}")


def main():
    print("Connecting to Redis + ChromaDB...")
    r, collection = connect()

    print("Loading query log from Redis...")
    records = load_query_log(r)
    print(f"  {len(records)} cached query/response records found")

    if len(records) < 20:
        print("WARNING: very little data. The model will overfit / be noisy.")
        print("Let the bots run a few more days before training, or lower")
        print("your expectations for this first pass.")

    print("Building features...")
    X, y = build_features(records, collection)
    print(f"  {len(X)} (query, doc) training pairs built")

    if len(X) < 10:
        print("Not enough training pairs to fit a model. Exiting.")
        return

    print("Training MLP re-ranker...")
    model, scaler = train(X, y)

    out_dir = os.path.dirname(MODEL_OUT) or "."
    joblib.dump(model, MODEL_OUT)
    joblib.dump(scaler, SCALER_OUT)
    save_metadata(MODEL_OUT, SCALER_OUT, len(records), len(X), out_dir)
    print(f"Saved: {MODEL_OUT}, {SCALER_OUT}")
    print("\nRestart the bot or call RerankerService.reload() to pick up the new model.")


if __name__ == "__main__":
    main()
