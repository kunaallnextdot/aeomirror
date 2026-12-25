"""Single-flight guard: stops two requests from paying for the same model call at once.

Holds across web processes: in Redis when configured, otherwise in the database. Claims
expire, so a crashed holder never blocks for long. If the store errors the guard lets the work through: a rare duplicate beats a blocked feature."""
from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from app.core.cache import get_redis
from app.db.models import InflightClaim
from app.db.session import LedgerSession

logger = logging.getLogger("aeomirror.inflight")

_PREFIX = "aeomirror:inflight:"
# Delete only our own claim: ours may have expired and been taken by someone else.
_RELEASE = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"


def acquire(key: str, ttl: int) -> str | None:
    """A token when the caller now holds `key`, None when someone else does."""
    token = uuid.uuid4().hex
    client = get_redis()
    if client is not None:
        try:
            return token if client.set(_PREFIX + key, token, nx=True, ex=ttl) else None
        except Exception as e:  # noqa: BLE001
            logger.warning("inflight acquire failed, allowing: %s", type(e).__name__)
            return token
    now = datetime.utcnow()
    try:
        with LedgerSession() as db:
            db.query(InflightClaim).filter(InflightClaim.key == key, InflightClaim.expires_at <= now).delete(
                synchronize_session=False)
            db.add(InflightClaim(key=key, token=token, expires_at=now + timedelta(seconds=ttl)))
            try:
                db.commit()
            except IntegrityError:      # someone holds it: the key is unique
                db.rollback()
                return None
    except Exception as e:  # noqa: BLE001
        logger.warning("inflight acquire failed, allowing: %s", type(e).__name__)
    return token


def release(key: str, token: str) -> None:
    client = get_redis()
    if client is not None:
        try:
            client.eval(_RELEASE, 1, _PREFIX + key, token)
        except Exception as e:  # noqa: BLE001 — it expires on its own
            logger.warning("inflight release failed: %s", type(e).__name__)
        return
    try:
        with LedgerSession() as db:
            db.query(InflightClaim).filter(InflightClaim.key == key, InflightClaim.token == token).delete(
                synchronize_session=False)
            db.commit()
    except Exception as e:  # noqa: BLE001 — it expires on its own
        logger.warning("inflight release failed: %s", type(e).__name__)


@contextmanager
def single_flight(key: str, ttl: int):
    """Yields True when the caller should do the work, False when it is already running."""
    token = acquire(key, ttl)
    try:
        yield token is not None
    finally:
        if token is not None:
            release(key, token)
