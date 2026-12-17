from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.database import Base, create_database_engine
from app.main import app
from app.models import (
    Document,
    DocumentStatus,
    SigningToken,
    WebhookDelivery,
    WebhookDeliveryStatus,
    WebhookEndpoint,
)
from app.services.webhook_service import canonical_json, enqueue_webhook_event, sign_payload
from sqlalchemy.orm import Session, sessionmaker


def test_hmac_signature_and_canonical_json() -> None:
    payload = {"z": 1, "a": "hello"}
    signature = sign_payload("0123456789abcdef", payload)
    expected = hmac.new(
        b"0123456789abcdef",
        canonical_json(payload),
        hashlib.sha256,
    ).hexdigest()
    assert signature == f"sha256={expected}"


def test_webhook_enqueue_without_network(tmp_path) -> None:
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = sessions()
    from app.models import User

    owner = User(name="Owner", email="owner@example.com", password_hash="hash")
    db.add(owner)
    db.flush()
    endpoint = WebhookEndpoint(
        owner_id=owner.id,
        url="https://example.com/hook",
        signing_secret="0123456789abcdef",
        events=["envelope.sent"],
        is_active=True,
    )
    db.add(endpoint)
    db.flush()
    deliveries = enqueue_webhook_event(
        db,
        owner_id=owner.id,
        event_type="envelope.sent",
        document_id=None,
        payload={"document_id": "test"},
    )
    db.commit()
    assert len(deliveries) == 1
    assert deliveries[0].status == WebhookDeliveryStatus.PENDING
    assert deliveries[0].attempt_count == 0
    db.close()


def test_expiry_worker_preserves_tokens(tmp_path, monkeypatch) -> None:
    from app.workers import run_worker

    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = sessions()
    from app.models import User

    owner = User(name="Owner", email="owner2@example.com", password_hash="hash")
    db.add(owner)
    db.flush()
    document = Document(
        owner_id=owner.id,
        title="Expired",
        original_filename="expired.pdf",
        original_storage_key="originals/test.pdf",
        original_sha256="a" * 64,
        page_count=1,
        file_size_bytes=1,
        status=DocumentStatus.PENDING,
    )
    db.add(document)
    db.flush()
    token = SigningToken(
        document_id=document.id,
        recipient_name="Recipient",
        recipient_email="recipient@example.com",
        token_hash="a" * 64,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    db.add(token)
    db.commit()
    document_id = document.id
    token_id = token.id
    db.close()
    monkeypatch.setattr(run_worker, "SessionLocal", sessions)

    assert run_worker.expire_envelopes() == 1
    db = sessions()
    assert db.get(Document, document_id).status == DocumentStatus.EXPIRED
    assert db.get(SigningToken, token_id) is not None
    db.close()


def test_reminder_worker_sends_once_and_skips_second_run(tmp_path, monkeypatch) -> None:
    from app.workers import run_worker

    class RecordingEmailService:
        def __init__(self) -> None:
            self.messages = []

        def send_signing_invitation(self, message) -> None:
            self.messages.append(message)

    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = sessions()
    from app.models import User

    owner = User(name="Reminder Sender", email="reminder-sender@example.com", password_hash="hash")
    db.add(owner)
    db.flush()
    document = Document(
        owner_id=owner.id,
        title="Reminder",
        original_filename="reminder.pdf",
        original_storage_key="originals/reminder.pdf",
        original_sha256="b" * 64,
        page_count=1,
        file_size_bytes=1,
        status=DocumentStatus.PENDING,
    )
    db.add(document)
    db.flush()
    token = SigningToken(
        document_id=document.id,
        recipient_name="Recipient",
        recipient_email="recipient@example.com",
        token_hash="b" * 64,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=12),
    )
    db.add(token)
    db.commit()
    db.close()

    email_service = RecordingEmailService()
    monkeypatch.setattr(run_worker, "SessionLocal", sessions)
    monkeypatch.setattr(run_worker, "get_email_service", lambda: email_service)

    assert run_worker.remind_pending() == 1
    assert len(email_service.messages) == 1
    assert run_worker.remind_pending() == 0
    assert len(email_service.messages) == 1


def test_webhook_delivery_200_and_500(monkeypatch) -> None:
    from app.workers import run_worker
    import httpx

    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = sessions()
    from app.models import User

    owner = User(name="Owner", email="owner3@example.com", password_hash="hash")
    db.add(owner)
    db.flush()
    endpoint = WebhookEndpoint(owner_id=owner.id, url="https://example.com/hook", signing_secret="0123456789abcdef", events=["envelope.sent"], is_active=True)
    db.add(endpoint)
    db.flush()
    delivery = WebhookDelivery(endpoint_id=endpoint.id, event_type="envelope.sent", payload_json={"ok": True})
    db.add(delivery)
    db.commit()
    delivery_id = delivery.id
    endpoint_id = endpoint.id
    db.close()
    monkeypatch.setattr(run_worker, "SessionLocal", sessions)
    monkeypatch.setattr(run_worker.httpx, "post", lambda *args, **kwargs: httpx.Response(200, request=httpx.Request("POST", "https://example.com")))
    assert run_worker.deliver_webhooks() == 1
    db = sessions()
    assert db.get(WebhookDelivery, delivery_id).status == WebhookDeliveryStatus.DELIVERED
    db.close()

    db = sessions()
    endpoint = db.get(WebhookEndpoint, endpoint_id)
    failed = WebhookDelivery(endpoint_id=endpoint.id, event_type="envelope.sent", payload_json={"ok": False})
    db.add(failed)
    db.commit()
    failed_id = failed.id
    db.close()
    monkeypatch.setattr(run_worker.httpx, "post", lambda *args, **kwargs: httpx.Response(500, request=httpx.Request("POST", "https://example.com")))
    run_worker.deliver_webhooks()
    db = sessions()
    failed = db.get(WebhookDelivery, failed_id)
    assert failed.status == WebhookDeliveryStatus.FAILED
    assert failed.attempt_count == 1
    assert failed.next_retry_at is not None
    db.close()


def test_webhook_exhausted_after_max_attempts(monkeypatch) -> None:
    from app.workers import run_worker
    import httpx

    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = sessions()
    from app.models import User

    owner = User(name="Owner", email="owner4@example.com", password_hash="hash")
    db.add(owner)
    db.flush()
    endpoint = WebhookEndpoint(owner_id=owner.id, url="https://example.com/hook", signing_secret="0123456789abcdef", events=["envelope.sent"], is_active=True)
    db.add(endpoint)
    db.flush()
    delivery = WebhookDelivery(
        endpoint_id=endpoint.id,
        event_type="envelope.sent",
        payload_json={"ok": False},
        attempt_count=4,
        max_attempts=5,
    )
    db.add(delivery)
    db.commit()
    delivery_id = delivery.id
    db.close()
    monkeypatch.setattr(run_worker, "SessionLocal", sessions)
    monkeypatch.setattr(run_worker.httpx, "post", lambda *args, **kwargs: httpx.Response(500, request=httpx.Request("POST", "https://example.com")))
    run_worker.deliver_webhooks()
    db = sessions()
    exhausted = db.get(WebhookDelivery, delivery_id)
    assert exhausted.status == WebhookDeliveryStatus.EXHAUSTED
    assert exhausted.attempt_count == 5
    assert exhausted.next_retry_at is None
    db.close()
