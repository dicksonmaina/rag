"""
telegram_reranker_example.py
-----------------------------
Minimal example of integrating the RerankerService into a Telegram bot
using python-telegram-bot v20+.

Run:
    python telegram_reranker_example.py

Requirements:
    pip install python-telegram-bot==20.* redis chromadb
"""

import logging
import os
import sys

# Ensure the RAG root is on the path so reranker_infer can be imported
RAG_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if RAG_ROOT not in sys.path:
    sys.path.insert(0, RAG_ROOT)

from telegram import Update
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, filters

import redis
import chromadb

from reranker_infer import RerankerService

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---- Config ----
REDIS_HOST = os.environ.get("RAG_REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("RAG_REDIS_PORT", "6379"))
CHROMA_PATH = os.environ.get("RAG_CHROMA_PATH", "./chroma_db")
CHROMA_COLLECTION = os.environ.get("RAG_CHROMA_COLLECTION", "documents")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

# ---- Shared clients (one per bot process) ----
r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
chroma_client = chromadb.PersistentClient(path=CHROMA_PATH)
collection = chroma_client.get_or_create_collection(CHROMA_COLLECTION)
reranker = RerankerService(r)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.message.text
    user_id = str(update.effective_user.id)
    chat_id = str(update.effective_chat.id)

    try:
        results = collection.query(query_texts=[query], n_results=10,
                                    include=["documents", "distances", "metadatas"])
        reranked = await reranker.rerank_async(
            query, results, user_id=user_id, chat_id=chat_id
        )
        top = reranked[:3]

        if not top:
            await update.message.reply_text("No results found.")
            return

        reply = "\n\n---\n\n".join(
            f"Score: {doc['score']:.3f}\n{doc['document'][:500]}"
            for doc in top
        )
        await update.message.reply_text(reply)
    except Exception:
        logger.exception("RAG query failed for user %s chat %s", user_id, chat_id)
        await update.message.reply_text("Sorry, something went wrong.")


def main():
    if not TELEGRAM_TOKEN or TELEGRAM_TOKEN == "your-token":
        raise RuntimeError(
            "Set a real TELEGRAM_BOT_TOKEN from @BotFather. "
            "Example: $env:TELEGRAM_BOT_TOKEN='123456:ABC-DEF...'"
        )
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling()


if __name__ == "__main__":
    main()
