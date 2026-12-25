"""Document upload, lifecycle, recipient, field, and export API routes."""

from __future__ import annotations

import hashlib
import csv
import io
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status as http_status,
)
from fastapi.responses import Response
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.security import generate_signing_token
from app.models import (
    AuditLog,
    DeliveryStatus,
    Document,
    DocumentRecipient,
    DocumentStatus,
    FieldSubmission,
    RecipientStatus,
    RoutingMode,
    SignatureField,
    SigningToken,
    User,
)
from app.routers.auth import get_current_user
from app.schemas.document import DocumentResponse, SelfSignRequest, SelfSignResponse
from app.schemas.signing import decode_signature_image
from app.schemas.signature import (
    SendDocumentRequest,
    SendDocumentResponse,
    SignatureFieldResponse,
    SignatureFieldSaveRequest,
)
from app.schemas.recipient import (
    MultiSendResponse,
    RecipientDispatchResult,
    RecipientResponse,
    RecipientsSaveRequest,
    ReissueRecipientRequest,
    ReminderResponse,
    VoidDocumentRequest,
    VoidDocumentResponse,
)
from app.services.audit_service import record_audit_event
from app.services.email_service import EmailBackend, EmailDeliveryError, EmailMessage, get_email_service
from app.services.webhook_service import enqueue_webhook_event
from app.services.pdf_service import (
    CertificateParticipant,
    PdfInspectionError,
    PdfStampingError,
    append_completion_certificate,
    inspect_pdf_bytes,
    stamp_signatures_on_pdf,
)
from app.services.storage_service import StorageBackend, get_storage_service
from app.utils.request_meta import RequestMeta, get_request_meta

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/docs", tags=["documents"])
UPLOAD_CHUNK_SIZE = 64 * 1024


async def _read_bounded_upload(file: UploadFile) -> tuple[bytes, str]:
    chunks: list[bytes] = []
    digest = hashlib.sha256()
    total_bytes = 0
    max_bytes = settings.max_upload_size_bytes

    while True:
        read_size = min(UPLOAD_CHUNK_SIZE, max_bytes - total_bytes + 1)
        chunk = await file.read(read_size)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=http_status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"PDF exceeds the {max_bytes}-byte upload limit",
            )
        chunks.append(chunk)
        digest.update(chunk)

    if total_bytes == 0:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty",
        )
    return b"".join(chunks), digest.hexdigest()


def _safe_filename(filename: str | None) -> str:
    basename = (filename or "").replace("\\", "/").rsplit("/", maxsplit=1)[-1].strip()
    basename = "".join(character for character in basename if character.isprintable())
    if basename in {"", ".", ".."}:
        return "document.pdf"
    return basename[:255]


def _cleanup_saved_signature(storage: StorageBackend, storage_key: str) -> None:
    try:
        storage.delete(storage_key)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        logger.exception(
            "Orphaned self-signed PDF could not be removed",
            extra={"storage_key": storage_key},
        )
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Signed PDF cleanup failed after a database error",
        ) from exc


def _get_owned_document(
    db: Session,
    document_id: uuid.UUID,
    owner_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Document:
    query = select(Document).where(
        Document.id == document_id,
        Document.owner_id == owner_id,
    )
    if for_update:
        query = query.with_for_update()
    document = db.scalar(query)
    if document is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )
    return document


def _sanitize_csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    # Spreadsheet formula prefixes must not become executable when CSVs are opened.
    if text.startswith(("=", "+", "-", "@")):
        text = "'" + text
    return text


def _sanitize_export_metadata(value: object) -> object:
    # Audit downloads can contain attacker-controlled metadata and signing secrets.
    sensitive = {
        "token",
        "raw_token",
        "token_hash",
        "signing_token",
        "password",
        "password_hash",
        "webhook_signing_secret",
        "signing_secret",
    }
    if isinstance(value, dict):
        return {
            str(key): (
                "[redacted]"
                if str(key).lower() in sensitive
                or "token" in str(key).lower()
                or "secret" in str(key).lower()
                or "password" in str(key).lower()
                else _sanitize_export_metadata(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_export_metadata(item) for item in value]
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "[formula neutralized]"
    return value


@router.post(
    "/upload",
    response_model=DocumentResponse,
    status_code=http_status.HTTP_201_CREATED,
)
async def upload_document(
    file: UploadFile = File(...),
    title: str | None = Form(default=None, max_length=255),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> Document:
    pdf_bytes, streamed_sha256 = await _read_bounded_upload(file)
    original_filename = _safe_filename(file.filename)
    title_value = (title or "").strip() or Path(original_filename).stem or original_filename

    try:
        inspection = inspect_pdf_bytes(pdf_bytes)
    except PdfInspectionError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    if inspection.sha256_hex != streamed_sha256:
        raise RuntimeError("PDF upload digest did not match inspected file")

    document_id = uuid.uuid4()
    storage_key = f"originals/{document_id}.pdf"
    storage.save_bytes(storage_key, pdf_bytes, content_type="application/pdf")

    document = Document(
        id=document_id,
        owner_id=current_user.id,
        title=title_value,
        original_filename=original_filename,
        original_storage_key=storage_key,
        original_sha256=streamed_sha256,
        page_count=inspection.page_count,
        file_size_bytes=inspection.file_size_bytes,
        status=DocumentStatus.DRAFT,
    )
    try:
        db.add(document)
        record_audit_event(
            db,
            document_id=document_id,
            event_type="DOCUMENT_UPLOADED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
        )
        db.commit()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            logger.exception(
                "Could not roll back database transaction after upload failure",
                extra={"document_id": str(document_id)},
            )
        try:
            storage.delete(storage_key)
        except OSError:
            logger.exception(
                "Could not remove orphaned upload after database failure",
                extra={"document_id": str(document_id)},
            )
        raise

    db.refresh(document)
    return document


@router.get("", response_model=list[DocumentResponse])
def list_documents(
    status: DocumentStatus | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[Document]:
    query = select(Document).where(Document.owner_id == current_user.id)
    if status is not None:
        query = query.where(Document.status == status)
    return list(
        db.scalars(query.order_by(Document.created_at.desc(), Document.id.desc())).all()
    )


@router.get("/{document_id}/audit/export")
def export_document_audit(
    document_id: uuid.UUID,
    format: Literal["json", "csv"] = "json",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    document = _get_owned_document(db, document_id, current_user.id)
    events = list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.document_id == document.id)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        ).all()
    )
    rows = [
        {
            "created_at": event.created_at.isoformat(),
            "event_type": event.event_type,
            "actor_type": event.actor_type,
            "actor_email": event.actor_email,
            "ip_address": event.ip_address,
            "user_agent": event.user_agent,
            "metadata_json": _sanitize_export_metadata(event.metadata_json),
        }
        for event in events
    ]
    filename = f"{document.title or 'document'}-audit"
    if format == "json":
        content = json.dumps(rows, ensure_ascii=False, indent=2)
        return Response(
            content=content,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}.json"',
            },
        )

    output = io.StringIO(newline="")
    fieldnames = [
        "created_at",
        "event_type",
        "actor_type",
        "actor_email",
        "ip_address",
        "user_agent",
        "metadata_json",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        csv_row = dict(row)
        csv_row["metadata_json"] = json.dumps(row["metadata_json"], ensure_ascii=False, sort_keys=True)
        writer.writerow({key: _sanitize_csv_cell(value) for key, value in csv_row.items()})
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}.csv"',
        },
    )


@router.get("/{document_id}", response_model=DocumentResponse)
def get_document(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Document:
    return _get_owned_document(db, document_id, current_user.id)


@router.get("/{document_id}/file")
def download_document_file(
    document_id: uuid.UUID,
    version: Literal["original", "signed"] | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
) -> Response:
    document = _get_owned_document(db, document_id, current_user.id)
    use_signed = version == "signed" or (
        version is None
        and document.status == DocumentStatus.SIGNED
        and document.signed_storage_key is not None
    )
    if use_signed:
        storage_key = document.signed_storage_key
        expected_sha256 = document.signed_sha256
    else:
        storage_key = document.original_storage_key
        expected_sha256 = document.original_sha256

    if storage_key is None or expected_sha256 is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Requested document version not found",
        )

    try:
        file_bytes = storage.read_bytes(storage_key)
    except (OSError, ValueError) as exc:
        logger.exception(
            "Stored document could not be read",
            extra={"document_id": str(document_id)},
        )
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored document is unavailable",
        ) from exc

    if hashlib.sha256(file_bytes).hexdigest() != expected_sha256:
        logger.error(
            "Stored document failed SHA-256 integrity verification",
            extra={"document_id": str(document_id), "storage_key": storage_key},
        )
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored document integrity verification failed",
        )

    return Response(
        content=file_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f"inline; filename*=UTF-8''{quote(document.original_filename, safe='')}"
            )
        },
    )


@router.put(
    "/{document_id}/recipients",
    response_model=list[RecipientResponse],
)
def save_document_recipients(
    document_id: uuid.UUID,
    payload: RecipientsSaveRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> list[DocumentRecipient]:
    document = _get_owned_document(
        db, document_id, current_user.id, for_update=True
    )
    if document.status != DocumentStatus.DRAFT:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Recipients can only be changed while the document is a draft",
        )

    try:
        db.execute(
            update(SignatureField)
            .where(SignatureField.document_id == document.id)
            .values(recipient_id=None)
        )
        db.flush()
        db.execute(
            delete(DocumentRecipient).where(
                DocumentRecipient.document_id == document.id
            )
        )
        recipients = [
            DocumentRecipient(
                document_id=document.id,
                name=recipient.name,
                email=str(recipient.email).lower(),
                signing_order=(
                    recipient.signing_order
                    if payload.routing_mode == RoutingMode.SEQUENTIAL
                    else 1
                ),
                status=RecipientStatus.WAITING,
            )
            for recipient in payload.recipients
        ]
        document.routing_mode = payload.routing_mode
        db.add_all(recipients)
        record_audit_event(
            db,
            document_id=document.id,
            event_type="RECIPIENTS_SAVED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
            metadata={
                "recipient_count": len(recipients),
                "routing_mode": payload.routing_mode.value,
            },
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return list(
        db.scalars(
            select(DocumentRecipient)
            .where(DocumentRecipient.document_id == document.id)
            .order_by(
                DocumentRecipient.signing_order.asc(),
                DocumentRecipient.created_at.asc(),
                DocumentRecipient.id.asc(),
            )
        ).all()
    )


@router.get(
    "/{document_id}/recipients",
    response_model=list[RecipientResponse],
)
def get_document_recipients(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[DocumentRecipient]:
    document = _get_owned_document(db, document_id, current_user.id)
    return list(
        db.scalars(
            select(DocumentRecipient)
            .where(DocumentRecipient.document_id == document.id)
            .order_by(
                DocumentRecipient.signing_order.asc(),
                DocumentRecipient.created_at.asc(),
                DocumentRecipient.id.asc(),
            )
        ).all()
    )


@router.put("/{document_id}/fields", response_model=list[SignatureFieldResponse])
def save_signature_fields(
    document_id: uuid.UUID,
    payload: SignatureFieldSaveRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> list[SignatureField]:
    document = _get_owned_document(
        db,
        document_id,
        current_user.id,
        for_update=True,
    )
    if document.status != DocumentStatus.DRAFT:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Signature fields can only be changed while the document is a draft",
        )
    if any(field.page_number > document.page_count for field in payload.fields):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Signature field page number exceeds the document page count",
        )

    requested_recipient_ids = {
        field.recipient_id for field in payload.fields if field.recipient_id is not None
    }
    if requested_recipient_ids:
        valid_recipient_ids = set(
            db.scalars(
                select(DocumentRecipient.id).where(
                    DocumentRecipient.document_id == document.id,
                    DocumentRecipient.id.in_(requested_recipient_ids),
                )
            ).all()
        )
        if valid_recipient_ids != requested_recipient_ids:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Signature field recipient must belong to this document",
            )

    fields = [
        SignatureField(
            document_id=document.id,
            recipient_id=field.recipient_id,
            page_number=field.page_number,
            x_norm=field.x_norm,
            y_norm=field.y_norm,
            width_norm=field.width_norm,
            height_norm=field.height_norm,
            label=field.label,
            required=field.required,
            field_type=field.field_type,
            validation_config=field.validation_config,
        )
        for field in payload.fields
    ]
    try:
        db.execute(
            delete(SignatureField).where(SignatureField.document_id == document.id)
        )
        db.add_all(fields)
        record_audit_event(
            db,
            document_id=document.id,
            event_type="FIELDS_SAVED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
            metadata={"field_count": len(fields)},
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return list(
        db.scalars(
            select(SignatureField)
            .where(SignatureField.document_id == document.id)
            .order_by(
                SignatureField.page_number.asc(),
                SignatureField.y_norm.asc(),
                SignatureField.x_norm.asc(),
                SignatureField.id.asc(),
            )
        ).all()
    )


@router.get("/{document_id}/fields", response_model=list[SignatureFieldResponse])
def get_signature_fields(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SignatureField]:
    document = _get_owned_document(db, document_id, current_user.id)
    return list(
        db.scalars(
            select(SignatureField)
            .where(SignatureField.document_id == document.id)
            .order_by(
                SignatureField.page_number.asc(),
                SignatureField.y_norm.asc(),
                SignatureField.x_norm.asc(),
                SignatureField.id.asc(),
            )
        ).all()
    )


def _safe_delivery_error(
    error: EmailDeliveryError,
    *,
    raw_token: str,
    signing_url: str,
) -> str:
    message = str(error).replace(signing_url, "[redacted signing URL]")
    message = message.replace(raw_token, "[redacted]")
    message = re.sub(r"(?i)(#token=)[^\s&]+", r"\1[redacted]", message)
    return message[:500] or "Email delivery failed"


def _create_recipient_token(
    db: Session,
    document: Document,
    recipient: DocumentRecipient,
    *,
    now: datetime,
) -> tuple[SigningToken, str, str]:
    previous_tokens = db.scalars(
        select(SigningToken)
        .where(
            SigningToken.recipient_id == recipient.id,
            SigningToken.revoked_at.is_(None),
        )
        .with_for_update()
    ).all()
    for previous_token in previous_tokens:
        previous_token.revoked_at = now

    raw_token, token_hash = generate_signing_token()
    expires_at = now + timedelta(hours=settings.signing_link_expire_hours)
    signing_token = SigningToken(
        document_id=document.id,
        recipient_id=recipient.id,
        recipient_name=recipient.name,
        recipient_email=recipient.email,
        token_hash=token_hash,
        delivery_status=DeliveryStatus.PENDING,
        expires_at=expires_at,
    )
    db.add(signing_token)
    signing_url = f"{settings.frontend_base_url.rstrip('/')}/sign#token={raw_token}"
    return signing_token, raw_token, signing_url


def _deliver_recipient_invitation(
    db: Session,
    document: Document,
    recipient: DocumentRecipient,
    signing_token: SigningToken,
    *,
    raw_token: str,
    signing_url: str,
    current_user: User,
    request_meta: RequestMeta,
    email_service: EmailBackend,
    success_event: str = "EMAIL_SENT",
) -> RecipientDispatchResult:
    email_message = EmailMessage(
        to_email=recipient.email,
        recipient_name=recipient.name,
        sender_name=current_user.name,
        document_title=document.title,
        signing_url=signing_url,
        expires_at=signing_token.expires_at,
    )
    try:
        email_service.send_signing_invitation(email_message)
    except EmailDeliveryError as exc:
        safe_error = _safe_delivery_error(
            exc,
            raw_token=raw_token,
            signing_url=signing_url,
        )
        signing_token.delivery_status = DeliveryStatus.FAILED
        signing_token.last_delivery_error = safe_error
        record_audit_event(
            db,
            document_id=document.id,
            event_type="EMAIL_DELIVERY_FAILED",
            actor_type="SYSTEM",
            actor_email=recipient.email,
            request_meta=request_meta,
            metadata={"recipient_email": recipient.email, "error": safe_error},
        )
    else:
        signing_token.delivery_status = DeliveryStatus.SENT
        signing_token.last_delivery_error = None
        record_audit_event(
            db,
            document_id=document.id,
            event_type=success_event,
            actor_type="SYSTEM",
            actor_email=recipient.email,
            request_meta=request_meta,
            metadata={"recipient_email": recipient.email},
        )

    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return RecipientDispatchResult(
        recipient_id=recipient.id,
        recipient_name=recipient.name,
        recipient_email=recipient.email,
        signing_order=recipient.signing_order,
        status=recipient.status,
        delivery_status=signing_token.delivery_status,
        last_delivery_error=signing_token.last_delivery_error,
        expires_at=signing_token.expires_at,
        signing_url=signing_url,
    )


def _validate_dispatch_assignments(
    db: Session,
    document: Document,
    recipients: list[DocumentRecipient],
) -> list[SignatureField]:
    fields = list(
        db.scalars(
            select(SignatureField)
            .where(SignatureField.document_id == document.id)
            .order_by(SignatureField.id.asc())
        ).all()
    )
    if not recipients:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="At least one recipient must be assigned before sending",
        )
    if not fields:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="At least one signature field must be placed before sending",
        )

    recipient_ids = {recipient.id for recipient in recipients}
    assigned_field_ids = {
        field.recipient_id for field in fields if field.recipient_id is not None
    }
    if any(field.recipient_id not in recipient_ids for field in fields):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Every signature field must belong to a recipient on this document",
        )
    recipients_without_fields = [
        recipient for recipient in recipients if recipient.id not in assigned_field_ids
    ]
    if recipients_without_fields:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Every recipient must have at least one assigned signature field",
        )

    if document.routing_mode == RoutingMode.SEQUENTIAL:
        orders = [recipient.signing_order for recipient in recipients]
        if sorted(orders) != list(range(1, len(recipients) + 1)):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Sequential signing orders must be a unique, gap-free sequence from 1 to N",
            )
    else:
        for recipient in recipients:
            recipient.signing_order = 1
    return fields


def _sync_send_recipients(
    db: Session,
    document: Document,
    payload: SendDocumentRequest,
    recipients: list[DocumentRecipient],
    fields: list[SignatureField],
) -> list[DocumentRecipient]:
    if payload.recipients is not None:
        requested_by_email = {
            str(item.email).lower(): item for item in payload.recipients
        }
        existing_by_email = {recipient.email.lower(): recipient for recipient in recipients}
        if not recipients:
            if len(requested_by_email) != 1:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail="Save recipients and assign their fields before multi-recipient dispatch",
                )
            input_recipient = next(iter(requested_by_email.values()))
            recipient = DocumentRecipient(
                document_id=document.id,
                name=input_recipient.name,
                email=str(input_recipient.email).lower(),
                signing_order=input_recipient.signing_order,
                status=RecipientStatus.WAITING,
            )
            db.add(recipient)
            db.flush()
            for field in fields:
                if field.recipient_id is None:
                    field.recipient_id = recipient.id
            recipients = [recipient]
        else:
            if set(requested_by_email) != set(existing_by_email):
                raise HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Send recipient list must match the saved recipients",
                )
            for email, input_recipient in requested_by_email.items():
                existing = existing_by_email[email]
                existing.name = input_recipient.name
                existing.signing_order = input_recipient.signing_order

    if payload.routing_mode is not None:
        document.routing_mode = payload.routing_mode

    if not recipients and payload.recipient_name is not None:
        recipient = DocumentRecipient(
            document_id=document.id,
            name=payload.recipient_name,
            email=str(payload.recipient_email).lower(),
            signing_order=1,
            status=RecipientStatus.WAITING,
        )
        db.add(recipient)
        db.flush()
        for field in fields:
            field.recipient_id = recipient.id
        recipients = [recipient]
        document.routing_mode = RoutingMode.PARALLEL
    elif payload.recipient_name is not None:
        if len(recipients) != 1:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Use saved recipient records instead of legacy recipient fields",
            )
        recipient = recipients[0]
        recipient.name = payload.recipient_name
        recipient.email = str(payload.recipient_email).lower()

    if document.routing_mode == RoutingMode.PARALLEL:
        for recipient in recipients:
            recipient.signing_order = 1
    elif sorted(recipient.signing_order for recipient in recipients) != list(
        range(1, len(recipients) + 1)
    ):
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Sequential signing orders must be a unique, gap-free sequence from 1 to N",
        )
    return recipients


@router.post(
    "/{document_id}/send",
    response_model=SendDocumentResponse | MultiSendResponse,
)
def send_document_for_signature(
    document_id: uuid.UUID,
    payload: SendDocumentRequest = Body(default_factory=SendDocumentRequest),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    email_service: EmailBackend = Depends(get_email_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> SendDocumentResponse | MultiSendResponse:
    document = _get_owned_document(
        db,
        document_id,
        current_user.id,
        for_update=True,
    )
    if document.status not in {DocumentStatus.DRAFT, DocumentStatus.PENDING}:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only draft or pending documents can be sent",
        )

    recipients = list(
        db.scalars(
            select(DocumentRecipient)
            .where(DocumentRecipient.document_id == document.id)
            .order_by(DocumentRecipient.signing_order.asc(), DocumentRecipient.id.asc())
            .with_for_update()
        ).all()
    )
    fields = list(
        db.scalars(
            select(SignatureField)
            .where(SignatureField.document_id == document.id)
            .order_by(SignatureField.id.asc())
            .with_for_update()
        ).all()
    )
    recipients = _sync_send_recipients(db, document, payload, recipients, fields)
    _validate_dispatch_assignments(db, document, recipients)

    if document.status == DocumentStatus.DRAFT:
        active_recipients = (
            recipients
            if document.routing_mode == RoutingMode.PARALLEL
            else [recipient for recipient in recipients if recipient.signing_order == 1]
        )
        for recipient in recipients:
            recipient.status = (
                RecipientStatus.PENDING
                if recipient in active_recipients
                else RecipientStatus.WAITING
            )
    else:
        if document.routing_mode == RoutingMode.PARALLEL:
            for recipient in recipients:
                if recipient.status not in {
                    RecipientStatus.SIGNED,
                    RecipientStatus.DECLINED,
                }:
                    recipient.status = RecipientStatus.PENDING
        active_recipients = [
            recipient
            for recipient in recipients
            if recipient.status == RecipientStatus.PENDING
        ]

    if not active_recipients:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="There are no pending recipients to dispatch",
        )

    now = datetime.now(timezone.utc)
    staged: list[tuple[DocumentRecipient, SigningToken, str, str]] = []
    document.status = DocumentStatus.PENDING
    for recipient in active_recipients:
        signing_token, raw_token, signing_url = _create_recipient_token(
            db, document, recipient, now=now
        )
        staged.append((recipient, signing_token, raw_token, signing_url))
        record_audit_event(
            db,
            document_id=document.id,
            event_type="LINK_GENERATED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
            metadata={
                "recipient_email": recipient.email,
                "recipient_id": str(recipient.id),
            },
        )
    enqueue_webhook_event(
        db,
        owner_id=current_user.id,
        event_type="envelope.sent",
        document_id=document.id,
        payload={"document_id": str(document.id), "status": "PENDING"},
    )

    # Commit tokens and queued webhooks before delivering external side effects.
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    results = [
        _deliver_recipient_invitation(
            db,
            document,
            recipient,
            signing_token,
            raw_token=raw_token,
            signing_url=signing_url,
            current_user=current_user,
            request_meta=request_meta,
            email_service=email_service,
        )
        for recipient, signing_token, raw_token, signing_url in staged
    ]
    if (
        len(results) == 1
        and payload.recipient_name is not None
        and payload.recipients is None
    ):
        result = results[0]
        return SendDocumentResponse(
            document_id=document.id,
            status=document.status,
            recipient_name=result.recipient_name,
            recipient_email=result.recipient_email,
            delivery_status=result.delivery_status,
            last_delivery_error=result.last_delivery_error,
            expires_at=result.expires_at,
            signing_url=result.signing_url,
        )
    return MultiSendResponse(
        document_id=document.id,
        status=document.status,
        routing_mode=document.routing_mode,
        dispatched_recipients=results,
    )


@router.post(
    "/{document_id}/remind",
    response_model=ReminderResponse,
)
def remind_pending_recipients(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    email_service: EmailBackend = Depends(get_email_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> ReminderResponse:
    document = _get_owned_document(
        db, document_id, current_user.id, for_update=True
    )
    if document.status != DocumentStatus.PENDING:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Reminders can only be sent for pending documents",
        )
    recipients = list(
        db.scalars(
            select(DocumentRecipient)
            .where(
                DocumentRecipient.document_id == document.id,
                DocumentRecipient.status == RecipientStatus.PENDING,
            )
            .order_by(DocumentRecipient.signing_order.asc(), DocumentRecipient.id.asc())
            .with_for_update()
        ).all()
    )
    if not recipients:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="There are no pending recipients to remind",
        )

    now = datetime.now(timezone.utc)
    staged: list[tuple[DocumentRecipient, SigningToken, str, str]] = []
    for recipient in recipients:
        token, raw_token, signing_url = _create_recipient_token(
            db, document, recipient, now=now
        )
        staged.append((recipient, token, raw_token, signing_url))
        record_audit_event(
            db,
            document_id=document.id,
            event_type="LINK_GENERATED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
            metadata={
                "recipient_email": recipient.email,
                "recipient_id": str(recipient.id),
                "reminder": True,
            },
        )

    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    results = [
        _deliver_recipient_invitation(
            db,
            document,
            recipient,
            token,
            raw_token=raw_token,
            signing_url=signing_url,
            current_user=current_user,
            request_meta=request_meta,
            email_service=email_service,
            success_event="REMINDER_SENT",
        )
        for recipient, token, raw_token, signing_url in staged
    ]
    return ReminderResponse(
        document_id=document.id,
        status=document.status,
        dispatched_recipients=results,
    )


@router.post(
    "/{document_id}/void",
    response_model=VoidDocumentResponse,
)
def void_document(
    document_id: uuid.UUID,
    payload: VoidDocumentRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> VoidDocumentResponse:
    document = _get_owned_document(
        db, document_id, current_user.id, for_update=True
    )
    if document.status not in {
        DocumentStatus.PENDING,
        DocumentStatus.ACTION_REQUIRED,
    }:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only pending or action-required documents can be voided",
        )

    now = datetime.now(timezone.utc)
    active_tokens = db.scalars(
        select(SigningToken)
        .where(
            SigningToken.document_id == document.id,
            SigningToken.revoked_at.is_(None),
        )
        .with_for_update()
    ).all()
    for token in active_tokens:
        token.revoked_at = now
    document.status = DocumentStatus.VOIDED
    document.rejection_reason = payload.reason
    record_audit_event(
        db,
        document_id=document.id,
        event_type="DOCUMENT_VOIDED",
        actor_type="SENDER",
        actor_id=current_user.id,
        actor_email=current_user.email,
        request_meta=request_meta,
        metadata={"reason": payload.reason},
    )
    enqueue_webhook_event(
        db,
        owner_id=current_user.id,
        event_type="envelope.voided",
        document_id=document.id,
        payload={"document_id": str(document.id), "status": "VOIDED"},
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return VoidDocumentResponse(
        document_id=document.id,
        status=document.status,
        reason=document.rejection_reason,
    )


@router.post(
    "/{document_id}/recipients/{recipient_id}/reissue",
    response_model=RecipientDispatchResult,
)
def reissue_declined_recipient(
    document_id: uuid.UUID,
    recipient_id: uuid.UUID,
    payload: ReissueRecipientRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    email_service: EmailBackend = Depends(get_email_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> RecipientDispatchResult:
    document = _get_owned_document(
        db, document_id, current_user.id, for_update=True
    )
    if document.status != DocumentStatus.ACTION_REQUIRED:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only action-required documents can reissue a recipient",
        )

    recipient = db.scalar(
        select(DocumentRecipient)
        .where(
            DocumentRecipient.id == recipient_id,
            DocumentRecipient.document_id == document.id,
        )
        .with_for_update()
    )
    if recipient is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Recipient not found",
        )
    if recipient.status != RecipientStatus.DECLINED:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only declined recipients can be reissued",
        )

    new_email = str(payload.email).lower() if payload.email is not None else None
    if new_email is not None:
        email_in_use = db.scalar(
            select(DocumentRecipient.id).where(
                DocumentRecipient.document_id == document.id,
                DocumentRecipient.email == new_email,
                DocumentRecipient.id != recipient.id,
            )
        )
        if email_in_use is not None:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="Another recipient on this document already uses that email",
            )
        recipient.email = new_email
    if payload.name is not None:
        recipient.name = payload.name
    recipient.status = RecipientStatus.PENDING
    recipient.decline_reason = None
    document.status = DocumentStatus.PENDING

    now = datetime.now(timezone.utc)
    token, raw_token, signing_url = _create_recipient_token(
        db, document, recipient, now=now
    )
    record_audit_event(
        db,
        document_id=document.id,
        event_type="RECIPIENT_REISSUED",
        actor_type="SENDER",
        actor_id=current_user.id,
        actor_email=current_user.email,
        request_meta=request_meta,
        metadata={
            "recipient_id": str(recipient.id),
            "recipient_email": recipient.email,
        },
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Another recipient on this document already uses that email",
        ) from exc
    except SQLAlchemyError:
        db.rollback()
        raise

    return _deliver_recipient_invitation(
        db,
        document,
        recipient,
        token,
        raw_token=raw_token,
        signing_url=signing_url,
        current_user=current_user,
        request_meta=request_meta,
        email_service=email_service,
    )


@router.post(
    "/{document_id}/self-sign",
    response_model=SelfSignResponse,
)
def self_sign_document(
    document_id: uuid.UUID,
    payload: SelfSignRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> SelfSignResponse:
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    document = _get_owned_document(
        db,
        document_id,
        current_user.id,
        for_update=True,
    )
    if document.status != DocumentStatus.DRAFT:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only a draft document can be self-signed",
        )
    recipients = db.scalars(
        select(DocumentRecipient.id).where(
            DocumentRecipient.document_id == document.id
        )
    ).all()
    if recipients:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Remove external recipients before self-signing this document",
        )
    now = datetime.now(timezone.utc)
    active_tokens = db.scalars(
        select(SigningToken.id).where(
            SigningToken.document_id == document.id,
            SigningToken.revoked_at.is_(None),
            SigningToken.used_at.is_(None),
            SigningToken.expires_at > now,
        )
    ).all()
    if active_tokens:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Revoke external signing links before self-signing this document",
        )

    fields = list(
        db.scalars(
            select(SignatureField)
            .where(SignatureField.document_id == document.id)
            .order_by(SignatureField.page_number.asc(), SignatureField.id.asc())
        ).all()
    )
    if not fields:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Place at least one signature field before self-signing",
        )
    fields_by_id = {field.id: field for field in fields}
    submissions_by_id = {submission.field_id: submission for submission in payload.signatures}
    submitted_field_ids = set(submissions_by_id)
    if submitted_field_ids - fields_by_id.keys():
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A submitted signature field does not belong to this document",
        )
    stamp_values: dict[uuid.UUID, bytes | str | bool] = {}
    audit_values: dict[str, object] = {}
    completion_date = datetime.now(timezone.utc).date().isoformat()
    for field in fields:
        field_type = getattr(field.field_type, "value", field.field_type)
        submission = submissions_by_id.get(field.id)
        if field_type in ("SIGNATURE", "INITIALS"):
            if submission is None or submission.signature_image_base64 is None:
                if field.required:
                    raise HTTPException(status_code=422, detail="Every required signature field must be completed")
                continue
            stamp_values[field.id] = decode_signature_image(submission.signature_image_base64)
        # These values come from the server clock and authenticated account,
        # never from client-submitted field values.
        elif field_type == "DATE_SIGNED":
            stamp_values[field.id] = completion_date
        elif field_type == "FULL_NAME":
            stamp_values[field.id] = current_user.name
        elif field_type == "EMAIL":
            stamp_values[field.id] = current_user.email
        elif field_type == "TEXT":
            value = submission.value_text if submission is not None else None
            if value is not None:
                value = value.strip()
            max_length = field.validation_config.get("max_length") if isinstance(field.validation_config, dict) else None
            if isinstance(max_length, int) and value is not None and len(value) > max_length:
                raise HTTPException(status_code=422, detail="Text field exceeds configured max_length")
            if field.required and not value:
                raise HTTPException(status_code=422, detail="Every required text field must be completed")
            if value:
                stamp_values[field.id] = value
                audit_values[str(field.id)] = value
        elif field_type == "CHECKBOX":
            value = submission.value_bool if submission is not None else None
            if field.required and value is not True:
                raise HTTPException(status_code=422, detail="Every required checkbox must be checked")
            if value is not None:
                stamp_values[field.id] = value
                audit_values[str(field.id)] = value

    completed_at = now
    signed_storage_key = f"signed/{document.id}/{uuid.uuid4()}.pdf"
    saved_signed_pdf = False
    committed = False
    try:
        try:
            original_pdf = storage.read_bytes(document.original_storage_key)
        except (OSError, ValueError) as exc:
            logger.exception(
                "Original PDF could not be read for self-signing",
                extra={"document_id": str(document.id)},
            )
            raise HTTPException(
                status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Stored document is unavailable",
            ) from exc
        if hashlib.sha256(original_pdf).hexdigest() != document.original_sha256:
            logger.error(
                "Original PDF failed SHA-256 integrity verification",
                extra={"document_id": str(document.id)},
            )
            raise HTTPException(
                status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Stored document integrity verification failed",
            )

        stamped_pdf = stamp_signatures_on_pdf(
            original_pdf,
            [
                (fields_by_id[field_id], value)
                for field_id, value in stamp_values.items()
            ],
        )
        # The certificate embeds this digest, so hash the PDF before appending it.
        pre_certificate_sha256 = hashlib.sha256(stamped_pdf).hexdigest()
        signed_pdf = append_completion_certificate(
            stamped_pdf,
            document_id=document.id,
            title=document.title,
            original_sha256=document.original_sha256,
            pre_certificate_sha256=pre_certificate_sha256,
            routing_label="SELF-SIGNED",
            participants=[
                CertificateParticipant(
                    role="Sender / signer",
                    name=current_user.name,
                    email=current_user.email,
                    status="SIGNED",
                    timestamp=completed_at,
                    ip_address=request_meta.ip_address,
                    user_agent=request_meta.user_agent,
                )
            ],
            completed_at=completed_at,
        )
        signed_sha256 = hashlib.sha256(signed_pdf).hexdigest()
        saved_signed_pdf = True
        storage.save_bytes(
            signed_storage_key,
            signed_pdf,
            content_type="application/pdf",
        )

        document.status = DocumentStatus.SIGNED
        document.is_self_signed = True
        document.signed_storage_key = signed_storage_key
        document.pre_certificate_sha256 = pre_certificate_sha256
        document.signed_sha256 = signed_sha256
        document.completed_at = completed_at
        document.page_count = inspect_pdf_bytes(signed_pdf).page_count
        record_audit_event(
            db,
            document_id=document.id,
            event_type="DOCUMENT_SELF_SIGNED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
            metadata={
                "original_sha256": document.original_sha256,
                "pre_certificate_sha256": pre_certificate_sha256,
                "signed_sha256": signed_sha256,
                "signature_count": len(stamp_values),
                "field_values": audit_values,
            },
        )
        for field in fields:
            field_type = getattr(field.field_type, "value", field.field_type)
            if field_type not in ("TEXT", "CHECKBOX", "DATE_SIGNED", "FULL_NAME", "EMAIL"):
                continue
            value = stamp_values.get(field.id)
            record = FieldSubmission(
                document_id=document.id,
                field_id=field.id,
                recipient_id=None,
                field_type=field.field_type,
                value_text=value if isinstance(value, str) else None,
                value_bool=value if isinstance(value, bool) else None,
            )
            db.add(record)
        record_audit_event(
            db,
            document_id=document.id,
            event_type="DOCUMENT_SIGNED",
            actor_type="SENDER",
            actor_id=current_user.id,
            actor_email=current_user.email,
            request_meta=request_meta,
            metadata={
                "pre_certificate_sha256": pre_certificate_sha256,
                "signed_sha256": signed_sha256,
            },
        )
        db.commit()
        committed = True
    except SQLAlchemyError:
        db.rollback()
        if saved_signed_pdf and not committed:
            _cleanup_saved_signature(storage, signed_storage_key)
        raise
    except HTTPException:
        db.rollback()
        if saved_signed_pdf and not committed:
            _cleanup_saved_signature(storage, signed_storage_key)
        raise
    except (OSError, PdfStampingError, ValueError) as exc:
        db.rollback()
        if saved_signed_pdf and not committed:
            _cleanup_saved_signature(storage, signed_storage_key)
        logger.exception(
            "Self-signing could not be completed",
            extra={"document_id": str(document.id)},
        )
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not complete the self-signature",
        ) from exc

    return SelfSignResponse(
        document_id=document.id,
        status=document.status,
        pre_certificate_sha256=pre_certificate_sha256,
        signed_sha256=signed_sha256,
        file_url=f"/api/docs/{document.id}/file",
        completed_at=completed_at,
    )
