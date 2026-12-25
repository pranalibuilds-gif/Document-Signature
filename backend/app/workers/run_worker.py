"""Background worker entry point for queued delivery tasks."""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import SessionLocal
from app.core.security import generate_signing_token
from app.core.config import settings
from app.models import (
    AuditLog,
    Document,
    DocumentStatus,
    SigningToken,
    User,
    WebhookDelivery,
    WebhookDeliveryStatus,
)
from app.services.audit_service import record_audit_event
from app.services.email_service import EmailDeliveryError, EmailMessage, get_email_service
from app.services.webhook_service import canonical_json, sign_payload

logger = logging.getLogger(__name__)


def expire_envelopes() -> int:
    now = datetime.now(timezone.utc)
    changed = 0
    db = SessionLocal()
    try:
        documents = db.scalars(select(Document).where(Document.status == DocumentStatus.PENDING)).all()
        for document in documents:
            tokens = db.scalars(select(SigningToken).where(SigningToken.document_id == document.id)).all()
            active = [token for token in tokens if token.revoked_at is None and token.used_at is None]
            if active and all(token.expires_at.replace(tzinfo=timezone.utc) <= now for token in active):
                document.status = DocumentStatus.EXPIRED
                record_audit_event(
                    db,
                    document_id=document.id,
                    event_type="DOCUMENT_EXPIRED",
                    actor_type="SYSTEM",
                    metadata={"expired_at": now.isoformat()},
                )
                changed += 1
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    finally:
        db.close()
    return changed


def remind_pending() -> int:
    now = datetime.now(timezone.utc)
    window_end = now + timedelta(hours=settings.reminder_window_hours)
    sent = 0
    db = SessionLocal()
    try:
        tokens = db.scalars(
            select(SigningToken).join(Document).where(
                Document.status == DocumentStatus.PENDING,
                SigningToken.used_at.is_(None),
                SigningToken.revoked_at.is_(None),
                SigningToken.expires_at <= window_end,
                SigningToken.expires_at > now,
                SigningToken.reminder_count < settings.max_reminders,
            )
        ).all()
        claimed: list[tuple[SigningToken, Document, User, str]] = []
        for token in tokens:
            cooldown_ok = token.reminder_sent_at is None or token.reminder_sent_at.replace(tzinfo=timezone.utc) <= now - timedelta(hours=settings.reminder_cooldown_hours)
            if not cooldown_ok:
                continue
            document = db.get(Document, token.document_id)
            sender = db.get(User, document.owner_id) if document is not None else None
            if document is None or sender is None:
                continue
            token.revoked_at = now
            raw_token, token_hash = generate_signing_token()
            reminder_token = SigningToken(
                document_id=document.id,
                recipient_id=token.recipient_id,
                recipient_name=token.recipient_name,
                recipient_email=token.recipient_email,
                token_hash=token_hash,
                expires_at=token.expires_at,
            )
            db.add(reminder_token)
            reminder_token.reminder_count = token.reminder_count + 1
            reminder_token.reminder_sent_at = now
            claimed.append((reminder_token, document, sender, raw_token))
            token.reminder_sent_at = now
            token.reminder_count += 1
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    finally:
        if claimed:
            pass
    email_service = get_email_service()
    successful_claimed: list[tuple[SigningToken, Document, User, str]] = []
    for token, document, sender, raw_token in claimed:
        try:
            email_service.send_signing_invitation(
                EmailMessage(
                    to_email=token.recipient_email,
                    recipient_name=token.recipient_name,
                    sender_name=sender.name,
                    document_title=document.title,
                    signing_url=f"{settings.frontend_base_url.rstrip('/')}/sign#token={raw_token}",
                    expires_at=token.expires_at,
                )
            )
        except EmailDeliveryError as exc:
            logger.exception("Reminder delivery failed")
            failure_db = SessionLocal()
            try:
                record_audit_event(
                    failure_db,
                    document_id=document.id,
                    event_type="EMAIL_DELIVERY_FAILED",
                    actor_type="SYSTEM",
                    actor_email=token.recipient_email,
                    metadata={"error": str(exc)[:500]},
                )
                failure_db.commit()
            finally:
                failure_db.close()
        else:
            sent += 1
            successful_claimed.append((token, document, sender, raw_token))
    db = SessionLocal()
    try:
        for token, document, sender, _ in successful_claimed:
            record_audit_event(
                db,
                document_id=document.id,
                event_type="REMINDER_SENT",
                actor_type="SYSTEM",
                actor_email=token.recipient_email,
                metadata={"recipient_id": str(token.recipient_id)} if token.recipient_id else {},
            )
        db.commit()
    finally:
        db.close()
    return sent


def deliver_webhooks() -> int:
    now = datetime.now(timezone.utc)
    delivered = 0
    db = SessionLocal()
    try:
        rows = db.scalars(
            select(WebhookDelivery).where(
                WebhookDelivery.status.in_((WebhookDeliveryStatus.PENDING, WebhookDeliveryStatus.FAILED)),
                (WebhookDelivery.next_retry_at.is_(None) | (WebhookDelivery.next_retry_at <= now)),
            )
        ).all()
        claimed = list(rows)
    finally:
        db.close()

    for delivery in claimed:
        db = SessionLocal()
        endpoint = db.get(__import__("app.models", fromlist=["WebhookEndpoint"]).WebhookEndpoint, delivery.endpoint_id)
        if endpoint is None or not endpoint.is_active:
            db.close()
            continue
        payload = delivery.payload_json
        body = canonical_json(payload)
        signature = sign_payload(endpoint.signing_secret, payload)
        try:
            response = httpx.post(endpoint.url, content=body, headers={"Content-Type": "application/json", "X-Papertrail-Signature": signature}, timeout=10)
            if 200 <= response.status_code < 300:
                delivery = db.get(WebhookDelivery, delivery.id)
                delivery.status = WebhookDeliveryStatus.DELIVERED
                delivery.delivered_at = datetime.now(timezone.utc)
                delivery.last_status_code = response.status_code
                delivery.last_error = None
                delivered += 1
            else:
                delivery = db.get(WebhookDelivery, delivery.id)
                delivery.attempt_count += 1
                delivery.last_status_code = response.status_code
                delivery.last_error = f"HTTP {response.status_code}"
                if delivery.attempt_count >= delivery.max_attempts:
                    delivery.status = WebhookDeliveryStatus.EXHAUSTED
                    delivery.next_retry_at = None
                else:
                    delivery.status = WebhookDeliveryStatus.FAILED
                    delivery.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 60 * (2 ** (delivery.attempt_count - 1))))
        except httpx.HTTPError as exc:
            delivery = db.get(WebhookDelivery, delivery.id)
            delivery.attempt_count += 1
            delivery.last_error = str(exc)[:500]
            if delivery.attempt_count >= delivery.max_attempts:
                delivery.status = WebhookDeliveryStatus.EXHAUSTED
                delivery.next_retry_at = None
            else:
                delivery.status = WebhookDeliveryStatus.FAILED
                delivery.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 60 * (2 ** (delivery.attempt_count - 1))))
        db.commit()
        db.close()
    return delivered


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", choices=("all", "expire", "remind", "webhooks"), default="all")
    args = parser.parse_args()
    if args.task in ("all", "expire"):
        expire_envelopes()
    if args.task in ("all", "remind"):
        remind_pending()
    if args.task in ("all", "webhooks"):
        deliver_webhooks()


if __name__ == "__main__":
    main()
