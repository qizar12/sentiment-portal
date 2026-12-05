"""Customer review sentiment portal.

Flow:  browser -> Flask API (App Service)
         1. check Redis cache  (cache-aside)
         2. on miss: Azure AI Language -> sentiment
         3. save result to Cosmos DB
         4. store result in Redis with a TTL
"""
import hashlib
import logging
import os
import time
import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("portal")

app = Flask(__name__)

MAX_CHARS = 5000  # Language service limit is 5,120 chars per document
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "3600"))
LIST_TTL = 30
MOCK = os.getenv("MOCK_MODE", "false").lower() == "true"


# ---------------------------------------------------------------- Redis cache
_redis = None


def _get_redis():
    """Create the client once. Returns None if Redis isn't configured."""
    global _redis
    host = os.getenv("REDIS_HOST")
    if not host:
        return None
    if _redis is None:
        import redis

        _redis = redis.Redis(
            host=host,
            port=int(os.getenv("REDIS_PORT", "10000")),
            password=os.getenv("REDIS_KEY"),
            ssl=True,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
    return _redis


def cache_get(key):
    try:
        r = _get_redis()
        return r.get(key) if r else None
    except Exception as exc:  # cache must never break the app
        log.warning("Redis get failed: %s", exc)
        return None


def cache_set(key, value, ttl):
    try:
        r = _get_redis()
        if r:
            r.set(key, value, ex=ttl)
    except Exception as exc:
        log.warning("Redis set failed: %s", exc)


def cache_delete(key):
    try:
        r = _get_redis()
        if r:
            r.delete(key)
    except Exception as exc:
        log.warning("Redis delete failed: %s", exc)


# ----------------------------------------------------------------- Cosmos DB
_container = None
_memory_store = []  # used only in MOCK mode


def _get_container():
    global _container
    if _container is None:
        from azure.cosmos import CosmosClient, PartitionKey

        client = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"])
        db = client.create_database_if_not_exists(os.getenv("COSMOS_DB", "reviewsdb"))
        _container = db.create_container_if_not_exists(
            id=os.getenv("COSMOS_CONTAINER", "reviews"),
            partition_key=PartitionKey(path="/id"),
        )
    return _container


def save_review(doc):
    if MOCK:
        _memory_store.append(doc)
    else:
        _get_container().create_item(doc)


def recent_reviews(limit=20):
    if MOCK:
        return sorted(_memory_store, key=lambda d: d["createdAt"], reverse=True)[:limit]
    query = (
        "SELECT TOP @n c.id, c.text, c.sentiment, c.scores, c.createdAt "
        "FROM c ORDER BY c.createdAt DESC"
    )
    return list(
        _get_container().query_items(
            query=query,
            parameters=[{"name": "@n", "value": limit}],
            enable_cross_partition_query=True,
        )
    )


# --------------------------------------------------- Azure AI Language service
_language = None


def analyze_sentiment(text):
    if MOCK:
        return _mock_sentiment(text)
    global _language
    if _language is None:
        from azure.ai.textanalytics import TextAnalyticsClient
        from azure.core.credentials import AzureKeyCredential

        _language = TextAnalyticsClient(
            os.environ["LANGUAGE_ENDPOINT"],
            AzureKeyCredential(os.environ["LANGUAGE_KEY"]),
        )
    result = _language.analyze_sentiment([text])[0]
    if result.is_error:
        raise RuntimeError(result.error.message)
    s = result.confidence_scores
    return {
        "sentiment": result.sentiment,  # positive | neutral | negative | mixed
        "scores": {
            "positive": round(s.positive, 3),
            "neutral": round(s.neutral, 3),
            "negative": round(s.negative, 3),
        },
    }


def _mock_sentiment(text):
    time.sleep(0.4)  # pretend the network call is slow so the cache win is visible
    t = text.lower()
    pos = sum(w in t for w in ("great", "love", "good", "excellent", "happy", "fast"))
    neg = sum(w in t for w in ("bad", "terrible", "hate", "slow", "broken", "worst"))
    if pos > neg:
        label, sc = "positive", (0.9, 0.08, 0.02)
    elif neg > pos:
        label, sc = "negative", (0.02, 0.08, 0.9)
    else:
        label, sc = "neutral", (0.1, 0.8, 0.1)
    return {"sentiment": label, "scores": dict(zip(("positive", "neutral", "negative"), sc))}


# ------------------------------------------------------------------- routes
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return {"status": "ok", "mock": MOCK, "cache": bool(os.getenv("REDIS_HOST"))}


@app.post("/api/analyze")
def api_analyze():
    started = time.perf_counter()
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
    if not text:
        return jsonify(error="Please enter some text."), 400
    if len(text) > MAX_CHARS:
        return jsonify(error=f"Text is too long (max {MAX_CHARS} characters)."), 400

    key = "sentiment:" + hashlib.sha256(text.lower().encode()).hexdigest()

    import json

    cached = cache_get(key)
    if cached:
        analysis, hit = json.loads(cached), True
    else:
        try:
            analysis, hit = analyze_sentiment(text), False
        except Exception as exc:
            log.exception("Language service failed")
            return jsonify(error=f"Sentiment service error: {exc}"), 502
        cache_set(key, json.dumps(analysis), CACHE_TTL)

    doc = {
        "id": str(uuid.uuid4()),
        "text": text,
        "sentiment": analysis["sentiment"],
        "scores": analysis["scores"],
        "cacheHit": hit,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    try:
        save_review(doc)
    except Exception as exc:
        log.exception("Cosmos write failed")
        return jsonify(error=f"Database error: {exc}"), 502
    cache_delete("reviews:recent")  # list is stale now

    return jsonify(
        id=doc["id"],
        sentiment=doc["sentiment"],
        scores=doc["scores"],
        cached=hit,
        elapsed_ms=round((time.perf_counter() - started) * 1000),
    )


@app.get("/api/reviews")
def api_reviews():
    import json

    cached = cache_get("reviews:recent")
    if cached:
        return jsonify(reviews=json.loads(cached), cached=True)
    try:
        items = recent_reviews()
    except Exception as exc:
        log.exception("Cosmos read failed")
        return jsonify(error=f"Database error: {exc}"), 502
    cache_set("reviews:recent", json.dumps(items), LIST_TTL)
    return jsonify(reviews=items, cached=False)


if __name__ == "__main__":
    app.run(debug=True)
