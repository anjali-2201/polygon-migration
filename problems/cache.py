"""
Redis cache for fetched Polygon problems.

Why Redis: fetching a problem from Polygon means one API call per test input
and one per expected output (2N calls), which can take minutes. The fetched
bundle (statement, solution, all tests) is cached for 30 minutes so the later
steps -- "Migrate problem", "Migrate test cases", "Upload to storage" -- reuse
exactly the data the user reviewed instead of calling Polygon again.

Redis is a performance optimisation, not a source of truth: if it is down,
every function here degrades gracefully (logs a warning, returns None) and the
app falls back to fetching from Polygon.
"""
import json
import logging

from django.conf import settings

logger = logging.getLogger(__name__)

KEY_PREFIX = "polygon_migration:problem:"
_client = None


def _redis():
    global _client
    if _client is None:
        import redis
        _client = redis.Redis(
            host=settings.REDIS_HOST or "localhost",
            port=int(settings.REDIS_PORT or 6379),
            password=settings.REDIS_PASSWORD or None,
            ssl=settings.REDIS_SSL,
            ssl_cert_reqs=None if settings.REDIS_SSL else "required",
            socket_connect_timeout=2,
            socket_timeout=5,
        )
    return _client


def _key(polygon_id):
    return f"{KEY_PREFIX}{polygon_id}"


def redis_available() -> bool:
    try:
        return bool(_redis().ping())
    except Exception as exc:
        logger.warning("Redis unavailable: %s", type(exc).__name__)
        return False


def store_problem(polygon_id, bundle: dict) -> bool:
    ttl = int(getattr(settings, "PROBLEM_CACHE_TTL_SECONDS", 1800))
    try:
        _redis().setex(_key(polygon_id), ttl, json.dumps(bundle))
        return True
    except Exception as exc:
        logger.warning("Could not cache problem %s in Redis: %s", polygon_id, type(exc).__name__)
        return False


def load_problem(polygon_id):
    try:
        raw = _redis().get(_key(polygon_id))
    except Exception as exc:
        logger.warning("Could not read problem %s from Redis: %s", polygon_id, type(exc).__name__)
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        logger.warning("Corrupt cache entry for problem %s; ignoring", polygon_id)
        return None


def clear_problem(polygon_id) -> None:
    try:
        _redis().delete(_key(polygon_id))
    except Exception as exc:
        logger.warning("Could not clear Redis cache for %s: %s", polygon_id, type(exc).__name__)
