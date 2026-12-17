from __future__ import annotations

import base64
import hashlib
import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from io import BytesIO

import fitz
from PIL import Image
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.main import app
from app.models import (
    AuditLog,
    DeliveryStatus,
    Document,
    DocumentRecipient,
    DocumentStatus,
    RecipientStatus,
    SigningToken,
)
from app.services.email_service import EmailDeliveryError, EmailMessage, get_email_service
from app.services.pdf_service import (
    CertificateParticipant,
    append_completion_certificate,
    inspect_pdf_bytes,
)
from app.services.storage_service import LocalDiskStorage, get_storage_service


class RecordingEmailService:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []
        self.fail_for: set[str] = set()

    def send_signing_invitation(self, message: EmailMessage) -> None:
        self.messages.append(message)
        if message.to_email in self.fail_for:
            raise EmailDeliveryError(
                f"Delivery failed for {message.signing_url}"
            )


@pytest.fixture
def phase3_context(
    tmp_path,
) -> Generator[
    tuple[TestClient, sessionmaker[Session], LocalDiskStorage, RecordingEmailService],
    None,
    None,
]:
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    storage = LocalDiskStorage(tmp_path)
    email_service = RecordingEmailService()

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = lambda: email_service
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, testing_session_local, storage, email_service
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _png_data_uri() -> str:
    image = Image.new("RGBA", (80, 40), (0, 0, 0, 0))
    output = BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _register_sender(client: TestClient) -> dict[str, str]:
    registered = client.post(
        "/api/auth/register",
        json={
            "name": "Sender",
            "email": "sender@example.com",
            "password": "correct horse",
        },
    )
    assert registered.status_code == 201
    login = client.post(
        "/api/auth/login",
        json={"email": "sender@example.com", "password": "correct horse"},
    )
    assert login.status_code == 200
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _create_envelope(
    client: TestClient,
    headers: dict[str, str],
    *,
    routing_mode: str,
) -> tuple[str, list[dict[str, str]], list[str]]:
    source = fitz.open()
    source.new_page()
    pdf_bytes = source.tobytes()
    source.close()
    uploaded = client.post(
        "/api/docs/upload",
        headers=headers,
        files={"file": ("agreement.pdf", pdf_bytes, "application/pdf")},
    )
    assert uploaded.status_code == 201
    document_id = uploaded.json()["id"]

    saved_recipients = client.put(
        f"/api/docs/{document_id}/recipients",
        headers=headers,
        json={
            "routing_mode": routing_mode,
            "recipients": [
                {"name": "First Signer", "email": "first@example.com", "signing_order": 1},
                {"name": "Second Signer", "email": "second@example.com", "signing_order": 2},
            ],
        },
    )
    assert saved_recipients.status_code == 200
    recipients = saved_recipients.json()
    fields = client.put(
        f"/api/docs/{document_id}/fields",
        headers=headers,
        json={
            "fields": [
                {
                    "recipient_id": recipients[0]["id"],
                    "page_number": 1,
                    "x_norm": 0.1,
                    "y_norm": 0.1,
                    "width_norm": 0.3,
                    "height_norm": 0.1,
                    "label": "First signature",
                    "required": True,
                },
                {
                    "recipient_id": recipients[1]["id"],
                    "page_number": 1,
                    "x_norm": 0.5,
                    "y_norm": 0.1,
                    "width_norm": 0.3,
                    "height_norm": 0.1,
                    "label": "Second signature",
                    "required": True,
                },
            ]
        },
    )
    assert fields.status_code == 200
    field_ids = [item["id"] for item in fields.json()]
    return document_id, recipients, field_ids


def _sign(client: TestClient, raw_token: str, field_id: str):
    return client.post(
        "/api/public/sign/complete",
        headers={
            "X-Signing-Token": raw_token,
            "user-agent": "phase3-test-agent",
        },
        json={
            "signatures": [
                {
                    "field_id": field_id,
                    "signature_image_base64": _png_data_uri(),
                }
            ]
        },
    )


def _raw_token(signing_url: str) -> str:
    return signing_url.split("#token=", maxsplit=1)[1]


def test_sequential_signing_progresses_pdf_and_appends_verified_certificate(
    phase3_context,
) -> None:
    client, sessions, storage, email_service = phase3_context
    headers = _register_sender(client)
    document_id, _, field_ids = _create_envelope(
        client, headers, routing_mode="SEQUENTIAL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    assert dispatch.status_code == 200
    assert len(email_service.messages) == 1
    first_token = _raw_token(email_service.messages[0].signing_url)

    first_complete = _sign(client, first_token, field_ids[0])

    assert first_complete.status_code == 200
    assert first_complete.json()["status"] == "PENDING"
    assert first_complete.json()["pre_certificate_sha256"] is None
    assert len(email_service.messages) == 2
    second_token = _raw_token(email_service.messages[1].signing_url)
    second_view = client.get(
        "/api/public/sign",
        headers={"X-Signing-Token": second_token},
    )
    assert second_view.status_code == 200
    assert [field["id"] for field in second_view.json()["fields"]] == [field_ids[1]]
    progressive_pdf = client.get(
        "/api/public/sign/file",
        headers={"X-Signing-Token": second_token},
    )
    assert progressive_pdf.status_code == 200
    with fitz.open(stream=progressive_pdf.content, filetype="pdf") as intermediate:
        assert intermediate.page_count == 1
        assert len(intermediate[0].get_images()) == 1

    second_complete = _sign(client, second_token, field_ids[1])

    assert second_complete.status_code == 200
    assert second_complete.json()["status"] == "SIGNED"
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        signer_rows = db.scalars(
            select(DocumentRecipient)
            .where(DocumentRecipient.document_id == uuid.UUID(document_id))
            .order_by(DocumentRecipient.signing_order)
        ).all()
    assert document is not None
    assert document.status == DocumentStatus.SIGNED
    assert document.pre_certificate_sha256 == second_complete.json()[
        "pre_certificate_sha256"
    ]
    assert document.signed_sha256 == second_complete.json()["signed_sha256"]
    assert document.page_count == 2
    assert [recipient.status for recipient in signer_rows] == [
        RecipientStatus.SIGNED,
        RecipientStatus.SIGNED,
    ]
    final_download = client.get(
        f"/api/docs/{document_id}/file",
        headers=headers,
    )
    assert final_download.status_code == 200
    assert hashlib.sha256(final_download.content).hexdigest() == document.signed_sha256
    with fitz.open(stream=final_download.content, filetype="pdf") as final_pdf:
        assert final_pdf.page_count == 2
        certificate_text = final_pdf[-1].get_text()
    assert "Certificate of Completion" in certificate_text
    assert document.original_sha256 in certificate_text
    assert document.pre_certificate_sha256 in certificate_text
    assert "first@example.com" in certificate_text
    assert "second@example.com" in certificate_text
    assert storage.read_bytes(document.signed_storage_key) == final_download.content


def test_parallel_signers_keep_independent_fields_and_finalize_after_both_sign(
    phase3_context,
) -> None:
    client, sessions, _, email_service = phase3_context
    headers = _register_sender(client)
    document_id, recipients, _ = _create_envelope(
        client, headers, routing_mode="PARALLEL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    assert dispatch.status_code == 200
    assert len(email_service.messages) == 2
    tokens = {
        message.to_email: _raw_token(message.signing_url)
        for message in email_service.messages
    }
    fields = client.get(
        f"/api/docs/{document_id}/fields",
        headers=headers,
    ).json()
    field_by_email = {
        recipient["email"]: next(
            field["id"]
            for field in fields
            if field["recipient_id"] == recipient["id"]
        )
        for recipient in recipients
    }

    first_view = client.get(
        "/api/public/sign",
        headers={"X-Signing-Token": tokens["first@example.com"]},
    )
    first_complete = _sign(
        client,
        tokens["first@example.com"],
        field_by_email["first@example.com"],
    )
    with sessions() as db:
        after_first = db.get(Document, uuid.UUID(document_id))

    assert first_view.status_code == 200
    assert [field["id"] for field in first_view.json()["fields"]] == [
        field_by_email["first@example.com"]
    ]
    assert first_complete.status_code == 200
    assert first_complete.json()["status"] == "PENDING"
    assert after_first is not None and after_first.status == DocumentStatus.PENDING

    second_complete = _sign(
        client,
        tokens["second@example.com"],
        field_by_email["second@example.com"],
    )

    assert second_complete.status_code == 200
    assert second_complete.json()["status"] == "SIGNED"
    assert {item["id"] for item in recipients} == {
        field["recipient_id"]
        for field in client.get(
            f"/api/docs/{document_id}/fields",
            headers=headers,
        ).json()
    }


def test_sequential_auto_advance_email_failure_does_not_undo_signature(
    phase3_context,
) -> None:
    client, sessions, _, email_service = phase3_context
    headers = _register_sender(client)
    document_id, recipients, field_ids = _create_envelope(
        client, headers, routing_mode="SEQUENTIAL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    first_token = _raw_token(dispatch.json()["dispatched_recipients"][0]["signing_url"])
    email_service.fail_for.add("second@example.com")

    response = _sign(client, first_token, field_ids[0])

    assert response.status_code == 200
    assert response.json()["status"] == "PENDING"
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        second_recipient = db.get(DocumentRecipient, uuid.UUID(recipients[1]["id"]))
        second_token = db.scalar(
            select(SigningToken).where(
                SigningToken.document_id == uuid.UUID(document_id),
                SigningToken.recipient_id == uuid.UUID(recipients[1]["id"]),
            )
        )
        failure_event = db.scalar(
            select(AuditLog).where(
                AuditLog.document_id == uuid.UUID(document_id),
                AuditLog.event_type == "EMAIL_DELIVERY_FAILED",
            )
        )
    assert document is not None and document.signed_storage_key is not None
    assert document.status == DocumentStatus.PENDING
    assert second_recipient is not None and second_recipient.status == RecipientStatus.PENDING
    assert second_token is not None and second_token.delivery_status == DeliveryStatus.FAILED
    assert failure_event is not None
    assert "token=" not in (second_token.last_delivery_error or "")
    assert second_token.token_hash not in (second_token.last_delivery_error or "")


def test_decline_pauses_other_signers_until_sender_reissues(
    phase3_context,
) -> None:
    client, _, _, email_service = phase3_context
    headers = _register_sender(client)
    document_id, recipients, _ = _create_envelope(
        client, headers, routing_mode="PARALLEL"
    )
    dispatch = client.post(f"/api/docs/{document_id}/send", headers=headers, json={})
    tokens = {
        message.to_email: _raw_token(message.signing_url)
        for message in email_service.messages
    }
    first_recipient = next(
        recipient
        for recipient in recipients
        if recipient["email"] == "first@example.com"
    )

    decline = client.post(
        "/api/public/sign/reject",
        headers={"X-Signing-Token": tokens["first@example.com"]},
        json={"reason": "Please revise the agreement"},
    )
    paused_view = client.get(
        "/api/public/sign",
        headers={"X-Signing-Token": tokens["second@example.com"]},
    )
    reissued = client.post(
        f"/api/docs/{document_id}/recipients/{first_recipient['id']}/reissue",
        headers=headers,
        json={},
    )
    resumed_view = client.get(
        "/api/public/sign",
        headers={"X-Signing-Token": tokens["second@example.com"]},
    )

    assert dispatch.status_code == 200
    assert decline.status_code == 200
    assert decline.json()["status"] == "ACTION_REQUIRED"
    assert paused_view.status_code == 409
    assert reissued.status_code == 200
    assert resumed_view.status_code == 200
    assert reissued.json()["status"] == "PENDING"
    assert email_service.messages[-1].to_email == "first@example.com"


def test_self_sign_stamps_certificate_and_blocks_external_envelopes(
    phase3_context,
) -> None:
    client, sessions, _, _ = phase3_context
    headers = _register_sender(client)
    source = fitz.open()
    source.new_page()
    pdf_bytes = source.tobytes()
    source.close()
    uploaded = client.post(
        "/api/docs/upload",
        headers=headers,
        files={"file": ("self.pdf", pdf_bytes, "application/pdf")},
    )
    assert uploaded.status_code == 201
    document_id = uploaded.json()["id"]
    fields = client.put(
        f"/api/docs/{document_id}/fields",
        headers=headers,
        json={
            "fields": [
                {
                    "page_number": 1,
                    "x_norm": 0.2,
                    "y_norm": 0.2,
                    "width_norm": 0.3,
                    "height_norm": 0.1,
                    "label": "Sender signature",
                    "required": True,
                }
            ]
        },
    )
    assert fields.status_code == 200
    field_id = fields.json()[0]["id"]

    response = client.post(
        f"/api/docs/{document_id}/self-sign",
        headers=headers,
        json={
            "signatures": [
                {
                    "field_id": field_id,
                    "signature_image_base64": _png_data_uri(),
                }
            ]
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "SIGNED"
    assert response.json()["file_url"] == f"/api/docs/{document_id}/file"
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        self_signed_event = db.scalar(
            select(AuditLog).where(
                AuditLog.document_id == uuid.UUID(document_id),
                AuditLog.event_type == "DOCUMENT_SELF_SIGNED",
            )
        )
    assert document is not None and document.is_self_signed is True
    assert document.status == DocumentStatus.SIGNED
    assert document.pre_certificate_sha256 == response.json()["pre_certificate_sha256"]
    assert document.signed_sha256 == response.json()["signed_sha256"]
    assert self_signed_event is not None
    signed_pdf = client.get(f"/api/docs/{document_id}/file", headers=headers)
    assert signed_pdf.status_code == 200
    assert hashlib.sha256(signed_pdf.content).hexdigest() == document.signed_sha256
    with fitz.open(stream=signed_pdf.content, filetype="pdf") as final_pdf:
        assert "sender@example.com" in final_pdf[-1].get_text()


def test_certificate_paginates_large_signer_ledgers() -> None:
    source = fitz.open()
    source.new_page()
    original_pdf = source.tobytes()
    source.close()
    original_hash = hashlib.sha256(original_pdf).hexdigest()
    participants = [
        CertificateParticipant(
            role="Signer",
            name=f"Participant {index}",
            email=f"participant{index}@example.com",
            status="SIGNED",
            timestamp=None,
            ip_address="192.0.2.10",
            user_agent=None,
        )
        for index in range(20)
    ]

    certificate_pdf = append_completion_certificate(
        original_pdf,
        document_id=uuid.uuid4(),
        title="Agreement",
        routing_label="PARALLEL",
        original_sha256=original_hash,
        pre_certificate_sha256=original_hash,
        completed_at=datetime.now(timezone.utc),
        participants=participants,
    )

    assert inspect_pdf_bytes(certificate_pdf).page_count > 2
    with fitz.open(stream=certificate_pdf, filetype="pdf") as finalized:
        complete_text = "\n".join(page.get_text() for page in finalized)
    assert "participant19@example.com" in complete_text
    assert original_hash in complete_text


def test_self_sign_removes_staged_pdf_when_database_commit_fails(
    phase3_context,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, sessions, storage, _ = phase3_context
    headers = _register_sender(client)
    source = fitz.open()
    source.new_page()
    pdf_bytes = source.tobytes()
    source.close()
    uploaded = client.post(
        "/api/docs/upload",
        headers=headers,
        files={"file": ("rollback.pdf", pdf_bytes, "application/pdf")},
    )
    document_id = uploaded.json()["id"]
    fields = client.put(
        f"/api/docs/{document_id}/fields",
        headers=headers,
        json={
            "fields": [
                {
                    "page_number": 1,
                    "x_norm": 0.2,
                    "y_norm": 0.2,
                    "width_norm": 0.3,
                    "height_norm": 0.1,
                    "label": "Signature",
                    "required": True,
                }
            ]
        },
    )
    field_id = fields.json()[0]["id"]
    original_commit = Session.commit
    fail_next_self_sign_commit = [True]

    def fail_self_sign_commit(self: Session) -> None:
        has_self_sign_event = any(
            isinstance(item, AuditLog)
            and item.event_type == "DOCUMENT_SELF_SIGNED"
            for item in self.new
        )
        if fail_next_self_sign_commit[0] and has_self_sign_event:
            fail_next_self_sign_commit[0] = False
            raise SQLAlchemyError("simulated commit failure")
        original_commit(self)

    monkeypatch.setattr(Session, "commit", fail_self_sign_commit)
    response = client.post(
        f"/api/docs/{document_id}/self-sign",
        headers=headers,
        json={
            "signatures": [
                {
                    "field_id": field_id,
                    "signature_image_base64": _png_data_uri(),
                }
            ]
        },
    )

    assert response.status_code == 500
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
    assert document is not None
    assert document.status == DocumentStatus.DRAFT
    assert document.signed_storage_key is None
    staged_directory = storage.base_dir / "signed" / document_id
    assert not list(staged_directory.glob("*.pdf"))
