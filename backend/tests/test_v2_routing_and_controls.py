from __future__ import annotations

import uuid
from collections.abc import Generator
from typing import Any

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.database import Base, create_database_engine, get_db
from app.core.security import hash_signing_token
from app.main import app
from app.models import (
    AuditLog,
    DeliveryStatus,
    Document,
    DocumentRecipient,
    DocumentStatus,
    RecipientStatus,
    SignatureField,
    SigningToken,
)
from app.services.email_service import (
    EmailDeliveryError,
    EmailMessage,
    get_email_service,
)


class RecordingEmailService:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []

    def send_signing_invitation(self, message: EmailMessage) -> None:
        self.messages.append(message)


class FailingEmailService(RecordingEmailService):
    def send_signing_invitation(self, message: EmailMessage) -> None:
        self.messages.append(message)
        raise EmailDeliveryError(f"Delivery failed for {message.signing_url}")


@pytest.fixture
def api_context(
    tmp_path,
) -> Generator[tuple[TestClient, sessionmaker[Session], RecordingEmailService], None, None]:
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    email_service = RecordingEmailService()

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_email_service] = lambda: email_service
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, testing_session_local, email_service
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def register_sender(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/auth/register",
        json={
            "name": "Sender",
            "email": "sender@example.com",
            "password": "correct horse",
        },
    )
    assert response.status_code == 201
    login = client.post(
        "/api/auth/login",
        json={"email": "sender@example.com", "password": "correct horse"},
    )
    assert login.status_code == 200
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def create_draft(
    client: TestClient,
    headers: dict[str, str],
    *,
    title: str = "Agreement",
) -> str:
    pdf = fitz.open()
    pdf.new_page()
    body = pdf.tobytes()
    pdf.close()
    response = client.post(
        "/api/docs/upload",
        headers=headers,
        files={"file": (f"{title}.pdf", body, "application/pdf")},
    )
    assert response.status_code == 201
    return response.json()["id"]


def save_recipients(
    client: TestClient,
    headers: dict[str, str],
    document_id: str,
    recipients: list[dict[str, Any]],
    routing_mode: str = "PARALLEL",
):
    return client.put(
        f"/api/docs/{document_id}/recipients",
        headers=headers,
        json={"routing_mode": routing_mode, "recipients": recipients},
    )


def signature_field(recipient_id: str | None = None) -> dict[str, Any]:
    return {
        "recipient_id": recipient_id,
        "page_number": 1,
        "x_norm": 0.1,
        "y_norm": 0.1,
        "width_norm": 0.3,
        "height_norm": 0.1,
        "label": "Sign",
        "required": True,
    }


def save_fields(
    client: TestClient,
    headers: dict[str, str],
    document_id: str,
    fields: list[dict[str, Any]],
):
    return client.put(
        f"/api/docs/{document_id}/fields",
        headers=headers,
        json={"fields": fields},
    )


def configure_two_signers(
    client: TestClient,
    headers: dict[str, str],
    *,
    routing_mode: str,
) -> tuple[str, list[dict[str, Any]]]:
    document_id = create_draft(client, headers)
    recipients_response = save_recipients(
        client,
        headers,
        document_id,
        [
            {"name": "First", "email": "first@example.com", "signing_order": 1},
            {"name": "Second", "email": "second@example.com", "signing_order": 2},
        ],
        routing_mode,
    )
    assert recipients_response.status_code == 200
    recipients = recipients_response.json()
    fields_response = save_fields(
        client,
        headers,
        document_id,
        [
            signature_field(recipients[0]["id"]),
            signature_field(recipients[1]["id"]),
        ],
    )
    assert fields_response.status_code == 200
    return document_id, recipients


def test_saving_parallel_recipients_normalizes_orders_and_lists_them_stably(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, _, _ = api_context
    headers = register_sender(client)
    document_id = create_draft(client, headers)

    saved = save_recipients(
        client,
        headers,
        document_id,
        [
            {"name": "One", "email": "ONE@example.com", "signing_order": 4},
            {"name": "Two", "email": "two@example.com", "signing_order": 9},
        ],
    )
    listed = client.get(f"/api/docs/{document_id}/recipients", headers=headers)

    assert saved.status_code == listed.status_code == 200
    assert [recipient["signing_order"] for recipient in listed.json()] == [1, 1]
    assert {recipient["email"] for recipient in listed.json()} == {
        "one@example.com",
        "two@example.com",
    }


@pytest.mark.parametrize(
    "recipients",
    [
        [
            {"name": "One", "email": "same@example.com", "signing_order": 1},
            {"name": "Two", "email": "SAME@example.com", "signing_order": 2},
        ],
        [
            {"name": "One", "email": "one@example.com", "signing_order": 1},
            {"name": "Two", "email": "two@example.com", "signing_order": 1},
        ],
        [
            {"name": "One", "email": "one@example.com", "signing_order": 1},
            {"name": "Two", "email": "two@example.com", "signing_order": 3},
        ],
    ],
)
def test_recipient_saving_rejects_duplicate_emails_or_invalid_sequential_order(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
    recipients: list[dict[str, Any]],
) -> None:
    client, _, _ = api_context
    headers = register_sender(client)
    document_id = create_draft(client, headers)

    response = save_recipients(
        client,
        headers,
        document_id,
        recipients,
        routing_mode="SEQUENTIAL",
    )

    assert response.status_code == 422


def test_field_recipient_must_belong_to_same_document(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, _, _ = api_context
    headers = register_sender(client)
    first_document = create_draft(client, headers, title="First")
    second_document = create_draft(client, headers, title="Second")
    recipients = save_recipients(
        client,
        headers,
        second_document,
        [{"name": "Signer", "email": "signer@example.com"}],
    ).json()

    response = save_fields(
        client,
        headers,
        first_document,
        [signature_field(recipients[0]["id"])],
    )

    assert response.status_code == 422


@pytest.mark.parametrize("assign_field", [False, True])
def test_dispatch_requires_each_recipient_to_have_an_assigned_field(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
    assign_field: bool,
) -> None:
    client, _, _ = api_context
    headers = register_sender(client)
    document_id = create_draft(client, headers)
    recipients = save_recipients(
        client,
        headers,
        document_id,
        [
            {"name": "One", "email": "one@example.com"},
            {"name": "Two", "email": "two@example.com"},
        ],
    ).json()
    fields = (
        [signature_field(recipients[0]["id"])]
        if assign_field
        else [signature_field()]
    )
    assert save_fields(client, headers, document_id, fields).status_code == 200

    response = client.post(
        f"/api/docs/{document_id}/send", headers=headers, json={}
    )

    assert response.status_code == 400


def test_parallel_dispatch_activates_all_recipients_and_issues_distinct_tokens(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, email_service = api_context
    headers = register_sender(client)
    document_id, recipients = configure_two_signers(
        client, headers, routing_mode="PARALLEL"
    )

    response = client.post(f"/api/docs/{document_id}/send", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "PENDING"
    assert body["routing_mode"] == "PARALLEL"
    assert len(body["dispatched_recipients"]) == 2
    assert {item["status"] for item in body["dispatched_recipients"]} == {"PENDING"}
    assert {message.to_email for message in email_service.messages} == {
        "first@example.com",
        "second@example.com",
    }
    token_values = [
        item["signing_url"].split("#token=", maxsplit=1)[1]
        for item in body["dispatched_recipients"]
    ]
    assert len(set(token_values)) == 2

    with sessions() as db:
        stored_recipients = db.scalars(
            select(DocumentRecipient).where(
                DocumentRecipient.document_id == uuid.UUID(document_id)
            )
        ).all()
        tokens = db.scalars(
            select(SigningToken).where(
                SigningToken.document_id == uuid.UUID(document_id)
            )
        ).all()
    assert {recipient.status for recipient in stored_recipients} == {
        RecipientStatus.PENDING
    }
    assert len(tokens) == 2
    assert len({token.token_hash for token in tokens}) == 2
    assert {
        token.token_hash for token in tokens
    } == {hash_signing_token(value) for value in token_values}
    assert len(recipients) == 2


def test_parallel_email_failures_are_recorded_after_tokens_commit_without_logging_links(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, _ = api_context
    failing_email = FailingEmailService()
    app.dependency_overrides[get_email_service] = lambda: failing_email
    headers = register_sender(client)
    document_id, _ = configure_two_signers(
        client, headers, routing_mode="PARALLEL"
    )

    response = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})

    assert response.status_code == 200
    results = response.json()["dispatched_recipients"]
    assert {item["delivery_status"] for item in results} == {"FAILED"}
    assert all(
        item["last_delivery_error"] == "Delivery failed for [redacted signing URL]"
        for item in results
    )
    raw_tokens = [
        item["signing_url"].split("#token=", maxsplit=1)[1] for item in results
    ]
    with sessions() as db:
        tokens = db.scalars(
            select(SigningToken).where(
                SigningToken.document_id == uuid.UUID(document_id)
            )
        ).all()
        events = db.scalars(
            select(AuditLog).where(
                AuditLog.document_id == uuid.UUID(document_id)
            )
        ).all()
    assert len(tokens) == 2
    assert all(token.delivery_status == DeliveryStatus.FAILED for token in tokens)
    assert all(
        raw not in str([event.metadata_json for event in events])
        for raw in raw_tokens
    )
    assert sum(event.event_type == "EMAIL_DELIVERY_FAILED" for event in events) == 2


def test_sequential_dispatch_only_issues_first_order_token(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, email_service = api_context
    headers = register_sender(client)
    document_id, recipients = configure_two_signers(
        client, headers, routing_mode="SEQUENTIAL"
    )

    response = client.post(f"/api/docs/{document_id}/send", headers=headers)

    assert response.status_code == 200
    dispatched = response.json()["dispatched_recipients"]
    assert len(dispatched) == 1
    assert dispatched[0]["recipient_id"] == recipients[0]["id"]
    assert len(email_service.messages) == 1
    assert email_service.messages[0].to_email == "first@example.com"
    with sessions() as db:
        recipient_statuses = {
            recipient.signing_order: recipient.status
            for recipient in db.scalars(
                select(DocumentRecipient).where(
                    DocumentRecipient.document_id == uuid.UUID(document_id)
                )
            )
        }
        tokens = db.scalars(
            select(SigningToken).where(
                SigningToken.document_id == uuid.UUID(document_id)
            )
        ).all()
    assert recipient_statuses == {
        1: RecipientStatus.PENDING,
        2: RecipientStatus.WAITING,
    }
    assert len(tokens) == 1
    assert tokens[0].recipient_id == uuid.UUID(recipients[0]["id"])


def test_reminder_rotates_only_currently_pending_recipient_tokens(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, _ = api_context
    headers = register_sender(client)
    document_id, recipients = configure_two_signers(
        client, headers, routing_mode="SEQUENTIAL"
    )
    first_dispatch = client.post(
        f"/api/docs/{document_id}/send", headers=headers, json={}
    )
    old_token_value = first_dispatch.json()["dispatched_recipients"][0][
        "signing_url"
    ].split("#token=", maxsplit=1)[1]

    reminder = client.post(f"/api/docs/{document_id}/remind", headers=headers)

    assert reminder.status_code == 200
    assert len(reminder.json()["dispatched_recipients"]) == 1
    assert reminder.json()["dispatched_recipients"][0]["recipient_id"] == recipients[0]["id"]
    assert reminder.json()["dispatched_recipients"][0]["delivery_status"] == "SENT"
    with sessions() as db:
        tokens = db.scalars(
            select(SigningToken).where(
                SigningToken.document_id == uuid.UUID(document_id)
            )
        ).all()
        events = db.scalars(
            select(AuditLog).where(
                AuditLog.document_id == uuid.UUID(document_id)
            )
        ).all()
    assert len(tokens) == 2
    assert any(
        token.token_hash == hash_signing_token(old_token_value)
        and token.revoked_at is not None
        for token in tokens
    )
    assert sum(token.recipient_id == uuid.UUID(recipients[1]["id"]) for token in tokens) == 0
    assert any(event.event_type == "REMINDER_SENT" for event in events)


def test_reminder_rejects_non_pending_documents(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, _, _ = api_context
    headers = register_sender(client)
    document_id = create_draft(client, headers)

    response = client.post(f"/api/docs/{document_id}/remind", headers=headers)

    assert response.status_code == 409


@pytest.mark.parametrize("document_status", ["PENDING", "ACTION_REQUIRED"])
def test_void_revokes_all_active_tokens_and_records_event(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
    document_status: str,
) -> None:
    client, sessions, _ = api_context
    headers = register_sender(client)
    document_id, _ = configure_two_signers(
        client, headers, routing_mode="PARALLEL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    assert dispatch.status_code == 200
    if document_status == "ACTION_REQUIRED":
        with sessions() as db:
            document = db.get(Document, uuid.UUID(document_id))
            assert document is not None
            document.status = DocumentStatus.ACTION_REQUIRED
            db.commit()

    response = client.post(
        f"/api/docs/{document_id}/void",
        headers=headers,
        json={"reason": "Sender cancelled"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "VOIDED"
    with sessions() as db:
        tokens = db.scalars(
            select(SigningToken).where(
                SigningToken.document_id == uuid.UUID(document_id)
            )
        ).all()
        event = db.scalar(
            select(AuditLog).where(
                AuditLog.document_id == uuid.UUID(document_id),
                AuditLog.event_type == "DOCUMENT_VOIDED",
            )
        )
    assert all(token.revoked_at is not None for token in tokens)
    assert event is not None
    assert event.metadata_json == {"reason": "Sender cancelled"}


@pytest.mark.parametrize("document_status", ["DRAFT", "SIGNED"])
def test_void_rejects_draft_and_signed_documents(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
    document_status: str,
) -> None:
    client, sessions, _ = api_context
    headers = register_sender(client)
    document_id = create_draft(client, headers)
    if document_status == "SIGNED":
        with sessions() as db:
            document = db.get(Document, uuid.UUID(document_id))
            assert document is not None
            document.status = DocumentStatus.SIGNED
            db.commit()

    response = client.post(
        f"/api/docs/{document_id}/void", headers=headers, json={}
    )

    assert response.status_code == 409


def test_reissue_recovers_declined_recipient_with_a_fresh_token(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, _ = api_context
    headers = register_sender(client)
    document_id, recipients = configure_two_signers(
        client, headers, routing_mode="PARALLEL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    old_token_value = next(
        item["signing_url"].split("#token=", maxsplit=1)[1]
        for item in dispatch.json()["dispatched_recipients"]
        if item["recipient_id"] == recipients[0]["id"]
    )
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        recipient = db.get(DocumentRecipient, uuid.UUID(recipients[0]["id"]))
        assert document is not None and recipient is not None
        document.status = DocumentStatus.ACTION_REQUIRED
        recipient.status = RecipientStatus.DECLINED
        recipient.decline_reason = "Please correct the name"
        db.commit()

    response = client.post(
        f"/api/docs/{document_id}/recipients/{recipients[0]['id']}/reissue",
        headers=headers,
        json={"name": "Updated Name", "email": "updated@example.com"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["recipient_name"] == "Updated Name"
    assert body["recipient_email"] == "updated@example.com"
    assert body["status"] == "PENDING"
    assert body["delivery_status"] == "SENT"
    fresh_token_value = body["signing_url"].split("#token=", maxsplit=1)[1]
    assert fresh_token_value != old_token_value
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        recipient = db.get(DocumentRecipient, uuid.UUID(recipients[0]["id"]))
        tokens = db.scalars(
            select(SigningToken).where(
                SigningToken.recipient_id == uuid.UUID(recipients[0]["id"])
            )
        ).all()
        event = db.scalar(
            select(AuditLog).where(
                AuditLog.document_id == uuid.UUID(document_id),
                AuditLog.event_type == "RECIPIENT_REISSUED",
            )
        )
    assert document is not None and document.status == DocumentStatus.PENDING
    assert recipient is not None
    assert recipient.status == RecipientStatus.PENDING
    assert recipient.decline_reason is None
    assert recipient.email == "updated@example.com"
    assert any(
        token.token_hash == hash_signing_token(old_token_value)
        and token.revoked_at is not None
        for token in tokens
    )
    assert any(
        token.token_hash == hash_signing_token(fresh_token_value)
        and token.revoked_at is None
        for token in tokens
    )
    assert event is not None


def test_reissue_rejects_duplicate_email_and_wrong_document_state(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, _ = api_context
    headers = register_sender(client)
    document_id, recipients = configure_two_signers(
        client, headers, routing_mode="PARALLEL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    assert dispatch.status_code == 200
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        recipient = db.get(DocumentRecipient, uuid.UUID(recipients[0]["id"]))
        assert document is not None and recipient is not None
        document.status = DocumentStatus.ACTION_REQUIRED
        recipient.status = RecipientStatus.DECLINED
        db.commit()

    duplicate_email = client.post(
        f"/api/docs/{document_id}/recipients/{recipients[0]['id']}/reissue",
        headers=headers,
        json={"email": recipients[1]["email"]},
    )
    wrong_state = client.post(
        f"/api/docs/{document_id}/recipients/{recipients[1]['id']}/reissue",
        headers=headers,
        json={},
    )

    assert duplicate_email.status_code == 409
    assert wrong_state.status_code == 409


def test_legacy_single_recipient_send_still_assigns_fields_and_returns_v1_shape(
    api_context: tuple[TestClient, sessionmaker[Session], RecordingEmailService],
) -> None:
    client, sessions, _ = api_context
    headers = register_sender(client)
    document_id = create_draft(client, headers)
    assert save_fields(client, headers, document_id, [signature_field()]).status_code == 200

    response = client.post(
        f"/api/docs/{document_id}/send",
        headers=headers,
        json={
            "recipient_name": " Legacy Signer ",
            "recipient_email": "LEGACY@example.com",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["recipient_name"] == "Legacy Signer"
    assert body["recipient_email"] == "legacy@example.com"
    assert "dispatched_recipients" not in body
    with sessions() as db:
        recipient = db.scalar(
            select(DocumentRecipient).where(
                DocumentRecipient.document_id == uuid.UUID(document_id)
            )
        )
        field = db.scalar(
            select(SignatureField).where(
                SignatureField.document_id == uuid.UUID(document_id)
            )
        )
    assert recipient is not None and field is not None
    assert field.recipient_id == recipient.id
