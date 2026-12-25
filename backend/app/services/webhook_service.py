"""Webhook event queueing and HTTP delivery helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WebhookDelivery, WebhookDeliveryStatus, WebhookEndpoint

SUPPORTED_EVENTS = {
    "envelope.sent",
    "recipient.signed",
    "envelope.completed",
    "envelope.declined",
    "envelope.voided",
}


def canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_payload(secret: str, payload: dict[str, Any]) -> str:
    digest = hmac.new(secret.encode("utf-8"), canonical_json(payload), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def enqueue_webhook_event(
    db: Session,
    *,
    owner_id: uuid.UUID,
    event_type: str,
    document_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> list[WebhookDelivery]:
    if event_type not in SUPPORTED_EVENTS:
        raise ValueError(f"Unsupported webhook event: {event_type}")
    endpoints = db.scalars(
        select(WebhookEndpoint).where(
            WebhookEndpoint.owner_id == owner_id,
            WebhookEndpoint.is_active.is_(True),
        )
    ).all()
    deliveries: list[WebhookDelivery] = []
    for endpoint in endpoints:
        events = endpoint.events if isinstance(endpoint.events, list) else []
        if event_type not in events:
            continue
        delivery = WebhookDelivery(
            endpoint_id=endpoint.id,
            event_type=event_type,
            document_id=document_id,
            payload_json=payload,
            status=WebhookDeliveryStatus.PENDING,
            attempt_count=0,
            max_attempts=5,
        )
        db.add(delivery)
        deliveries.append(delivery)
    return deliveries
