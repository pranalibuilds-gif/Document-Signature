from __future__ import annotations

import base64
import uuid
from collections.abc import Generator
from io import BytesIO

import fitz
from PIL import Image
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.main import app
from app.models import AuditLog, FieldSubmission
from app.services.storage_service import LocalDiskStorage, get_storage_service


def _pdf() -> bytes:
    document = fitz.open()
    document.new_page()
    result = document.tobytes()
    document.close()
    return result


def _png() -> str:
    image = Image.new("RGBA", (80, 40), (0, 0, 0, 0))
    output = BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def test_rich_fields_registration_and_stamping(tmp_path) -> None:
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    storage = LocalDiskStorage(tmp_path)

    def override_db() -> Generator[Session, None, None]:
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_storage_service] = lambda: storage
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            assert client.post("/api/auth/register", json={"name": "Test Sender", "email": "sender@example.com", "password": "correct horse"}).status_code == 201
            login = client.post("/api/auth/login", json={"email": "sender@example.com", "password": "correct horse"})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            uploaded = client.post("/api/docs/upload", headers=headers, files={"file": ("rich.pdf", _pdf(), "application/pdf")})
            document_id = uploaded.json()["id"]
            fields_payload = {
                "fields": [
                    {"page_number": 1, "x_norm": 0.05, "y_norm": 0.05 + i * 0.12, "width_norm": 0.35, "height_norm": 0.08,
                     "label": field_type, "required": field_type not in {"FULL_NAME", "EMAIL", "DATE_SIGNED"},
                     "field_type": field_type, "validation_config": {"max_length": 20} if field_type == "TEXT" else None}
                    for i, field_type in enumerate(["SIGNATURE", "INITIALS", "DATE_SIGNED", "FULL_NAME", "EMAIL", "TEXT", "CHECKBOX"])
                ]
            }
            saved = client.put(f"/api/docs/{document_id}/fields", headers=headers, json=fields_payload)
            assert saved.status_code == 200
            sent = client.post(
                f"/api/docs/{document_id}/send",
                headers=headers,
                json={"recipient_name": "Guest Signer", "recipient_email": "guest@example.com"},
            )
            assert sent.status_code == 200
            raw_token = sent.json()["signing_url"].split("#token=", 1)[1]
            guest = client.get("/api/public/sign", headers={"X-Signing-Token": raw_token})
            assert guest.status_code == 200
            fields = guest.json()["fields"]
            by_type = {field["field_type"]: field["id"] for field in fields}
            submissions = [
                {"field_id": by_type["SIGNATURE"], "signature_image_base64": _png()},
                {"field_id": by_type["INITIALS"], "signature_image_base64": _png()},
                {"field_id": by_type["TEXT"], "value_text": "Engineer"},
                {"field_id": by_type["CHECKBOX"], "value_bool": True},
            ]
            too_long = client.post(
                "/api/public/sign/complete",
                headers={"X-Signing-Token": raw_token},
                json={
                    "signatures": [
                        submissions[0],
                        submissions[1],
                        {"field_id": by_type["TEXT"], "value_text": "x" * 21},
                        submissions[3],
                    ]
                },
            )
            assert too_long.status_code == 422

            unchecked = client.post(
                "/api/public/sign/complete",
                headers={"X-Signing-Token": raw_token},
                json={
                    "signatures": [
                        submissions[0],
                        submissions[1],
                        submissions[2],
                        {"field_id": by_type["CHECKBOX"], "value_bool": False},
                    ]
                },
            )
            assert unchecked.status_code == 422

            completed = client.post(
                "/api/public/sign/complete",
                headers={"X-Signing-Token": raw_token},
                json={"signatures": submissions},
            )
            assert completed.status_code == 200
            with sessions() as db:
                document = db.get(__import__("app.models.document", fromlist=["Document"]).Document, uuid.UUID(document_id))
                submissions_rows = db.scalars(select(FieldSubmission).where(FieldSubmission.document_id == uuid.UUID(document_id))).all()
                events = db.scalars(select(AuditLog).where(AuditLog.document_id == uuid.UUID(document_id), AuditLog.event_type == "RECIPIENT_SIGNED")).all()
            assert len(submissions_rows) == 5
            assert events and "field_values" in (events[-1].metadata_json or {})
            assert document is not None
            signed_pdf = storage.read_bytes(document.signed_storage_key)
            with fitz.open(stream=signed_pdf, filetype="pdf") as pdf:
                text = "\n".join(page.get_text() for page in pdf)
            assert "Engineer" in text
            assert "Guest Signer" in text
            assert "guest@example.com" in text
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
