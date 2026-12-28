from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from clearflow.core.redis import RedisCache
from clearflow.models.base import utcnow
from clearflow.models.ledger import OutboxEvent
from clearflow.services.audit import canonical_json

MAX_OUTBOX_ATTEMPTS = 5


@dataclass(frozen=True)
class OutboxDispatchResult:
    published: int
    failed: int
    scanned: int


def enqueue_event(
    session: Session,
    *,
    aggregate_type: str,
    aggregate_id: str | int,
    event_type: str,
    payload: dict[str, Any],
) -> OutboxEvent:
    event = OutboxEvent(
        aggregate_type=aggregate_type,
        aggregate_id=str(aggregate_id),
        event_type=event_type,
        payload_json=json.loads(canonical_json(payload)),
        status="pending",
    )
    session.add(event)
    return event


def dispatch_pending_events(
    session: Session,
    *,
    publisher: Callable[[dict[str, Any]], bool],
    limit: int = 100,
) -> OutboxDispatchResult:
    """Publish pending outbox rows using ``FOR UPDATE SKIP LOCKED``.

    The caller owns the transaction and must commit. Failed deliveries remain
    pending for retry until ``MAX_OUTBOX_ATTEMPTS`` is reached, then become
    ``failed`` for operational follow-up.
    """

    events = list(
        session.execute(
            select(OutboxEvent)
            .where(OutboxEvent.status == "pending")
            .order_by(OutboxEvent.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).scalars()
    )
    published = 0
    failed = 0
    for event in events:
        event.attempts += 1
        envelope = {
            "event_id": event.id,
            "aggregate_type": event.aggregate_type,
            "aggregate_id": event.aggregate_id,
            "event_type": event.event_type,
            "payload": event.payload_json,
            "created_at": event.created_at,
        }
        try:
            delivered = publisher(envelope)
        except Exception as exc:  # noqa: BLE001 - failure is recorded and retried by the outbox.
            delivered = False
            event.last_error = f"{type(exc).__name__}: {exc}"[:1024]
        if delivered:
            event.status = "published"
            event.published_at = utcnow()
            event.last_error = None
            published += 1
        else:
            event.last_error = event.last_error or "publisher returned false"
            if event.attempts >= MAX_OUTBOX_ATTEMPTS:
                event.status = "failed"
            failed += 1
    session.flush()
    return OutboxDispatchResult(published=published, failed=failed, scanned=len(events))


def make_redis_publisher(cache: RedisCache, stream_name: str) -> Callable[[dict[str, Any]], bool]:
    def publish(envelope: dict[str, Any]) -> bool:
        fields = {
            "event_type": str(envelope["event_type"]),
            "aggregate_type": str(envelope["aggregate_type"]),
            "aggregate_id": str(envelope["aggregate_id"]),
            "payload": json.dumps(envelope["payload"], ensure_ascii=False, separators=(",", ":")),
            "created_at": str(envelope["created_at"]),
        }
        return cache.xadd_json(stream_name, fields) is not None

    return publish
