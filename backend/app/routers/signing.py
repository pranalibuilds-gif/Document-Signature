"""Public signing-session routes and signed-document submission."""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.rate_limit import rate_limit_dependency
from app.core.database import get_db
from app.core.security import generate_signing_token, hash_signing_token
from app.models import (
    AuditLog,
    DeliveryStatus,
    Document,
    DocumentRecipient,
    DocumentStatus,
    FieldSubmission,
    FieldType,
    RecipientStatus,
    RoutingMode,
    SignatureField,
    SigningToken,
    User,
)
from app.schemas.signing import (
    CompleteSigningRequest,
    CompleteSigningResponse,
    GuestDocumentResponse,
    RejectSigningRequest,
    RejectSigningResponse,
    decode_signature_image,
)
from app.services.audit_service import record_audit_event
from app.services.email_service import (
    EmailBackend,
    EmailDeliveryError,
    EmailMessage,
    get_email_service,
)
from app.services.pdf_service import (
    CertificateParticipant,
    PdfStampingError,
    append_completion_certificate,
    inspect_pdf_bytes,
    stamp_signatures_on_pdf,
)
from app.services.storage_service import StorageBackend, get_storage_service
from app.services.webhook_service import enqueue_webhook_event
from app.utils.request_meta import RequestMeta, get_request_meta

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/public/sign", tags=["public signing"])
signing_rate_limit = rate_limit_dependency(
    "public-sign",
    settings.public_rate_limit if settings.rate_limit_enabled and settings.environment != "test" else 0,
    settings.public_rate_limit_window_seconds,
)


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Signing link not found",
    )


def _get_header_signing_token(
    signing_token: str | None = Header(default=None, alias="X-Signing-Token"),
) -> str:
    if signing_token is None or not signing_token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Signing token is required",
        )
    return signing_token.strip()


@router.get("", response_model=GuestDocumentResponse)
def view_signing_document_with_header(
    raw_token: str = Depends(_get_header_signing_token),
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
    _rate_limit: None = Depends(signing_rate_limit),
) -> GuestDocumentResponse:
    return view_signing_document(raw_token, db, request_meta).model_copy(
        update={"file_url": "/api/public/sign/file"}
    )


@router.get("/file")
def view_original_pdf_with_header(
    raw_token: str = Depends(_get_header_signing_token),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    request_meta: RequestMeta = Depends(get_request_meta),
    _rate_limit: None = Depends(signing_rate_limit),
) -> Response:
    return view_original_pdf(raw_token, db, storage, request_meta)


@router.post("/complete", response_model=CompleteSigningResponse)
def complete_signing_with_header(
    payload: CompleteSigningRequest,
    raw_token: str = Depends(_get_header_signing_token),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    email_service: EmailBackend = Depends(get_email_service),
    request_meta: RequestMeta = Depends(get_request_meta),
    _rate_limit: None = Depends(signing_rate_limit),
) -> CompleteSigningResponse:
    return complete_signing(
        raw_token,
        payload,
        db,
        storage,
        request_meta=request_meta,
        email_service=email_service,
    )


@router.post("/reject", response_model=RejectSigningResponse)
def reject_signing_with_header(
    payload: RejectSigningRequest,
    raw_token: str = Depends(_get_header_signing_token),
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
    _rate_limit: None = Depends(signing_rate_limit),
) -> RejectSigningResponse:
    return reject_signing(raw_token, payload, db, request_meta)


def _get_signing_context(
    db: Session,
    raw_token: str,
    *,
    for_update: bool = False,
) -> tuple[SigningToken, Document]:
    if for_update and db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")

    token_hash = hash_signing_token(raw_token)
    token_reference = db.execute(
        select(SigningToken.id, SigningToken.document_id).where(
            SigningToken.token_hash == token_hash
        )
    ).one_or_none()
    if token_reference is None:
        raise _not_found()

    token_id, document_id = token_reference
    if for_update:
        # Lock the parent first so concurrent signing paths use one lock order.
        document = db.scalar(
            select(Document)
            .where(Document.id == document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None:
            raise _not_found()
        token = db.scalar(
            select(SigningToken)
            .where(
                SigningToken.id == token_id,
                SigningToken.token_hash == token_hash,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    else:
        token = db.scalar(
            select(SigningToken).where(
                SigningToken.id == token_id,
                SigningToken.token_hash == token_hash,
            )
        )
        document = db.get(Document, document_id)

    if token is None or document is None:
        raise _not_found()

    expires_at = token.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if (
        token.revoked_at is not None
        or token.used_at is not None
        or expires_at <= datetime.now(timezone.utc)
    ):
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT if for_update else status.HTTP_410_GONE
            ),
            detail=(
                "Signing link has already been used, revoked, or expired"
                if for_update
                else "Signing link has expired or is no longer active"
            ),
        )
    if document.status == DocumentStatus.ACTION_REQUIRED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Signing is paused while the sender resolves a recipient decline",
        )
    if document.status != DocumentStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document is no longer awaiting a signature",
        )
    if token.recipient_id is not None:
        recipient_query = select(DocumentRecipient).where(
            DocumentRecipient.id == token.recipient_id,
            DocumentRecipient.document_id == document.id,
        )
        if for_update:
            recipient_query = recipient_query.with_for_update().execution_options(
                populate_existing=True
            )
        recipient = db.scalar(recipient_query)
        if recipient is None:
            raise _not_found()
        if recipient.status != RecipientStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This recipient is not currently active for signing",
            )
    return token, document


def _read_document_pdf(
    document: Document,
    storage: StorageBackend,
    *,
    latest_signed: bool,
) -> bytes:
    if latest_signed and document.signed_storage_key is not None:
        storage_key = document.signed_storage_key
        expected_sha256 = document.signed_sha256
        content_label = "Signed"
    else:
        storage_key = document.original_storage_key
        expected_sha256 = document.original_sha256
        content_label = "Original"

    if expected_sha256 is None:
        logger.error(
            "%s PDF has no stored SHA-256 digest",
            content_label,
            extra={"document_id": str(document.id)},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored document integrity metadata is unavailable",
        )
    try:
        pdf_bytes = storage.read_bytes(storage_key)
    except (OSError, ValueError) as exc:
        logger.exception(
            "%s PDF could not be read for guest signing",
            content_label,
            extra={"document_id": str(document.id), "storage_key": storage_key},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored document is unavailable",
        ) from exc

    if hashlib.sha256(pdf_bytes).hexdigest() != expected_sha256:
        logger.error(
            "%s PDF failed SHA-256 integrity verification",
            content_label,
            extra={"document_id": str(document.id), "storage_key": storage_key},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored document integrity verification failed",
        )
    return pdf_bytes


def _read_current_pdf(document: Document, storage: StorageBackend) -> bytes:
    return _read_document_pdf(document, storage, latest_signed=True)


def _cleanup_saved_signature(storage: StorageBackend, storage_key: str) -> None:
    try:
        storage.delete(storage_key)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        logger.exception(
            "Orphaned signed PDF could not be removed",
            extra={"storage_key": storage_key},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Signed PDF cleanup failed after a database error",
        ) from exc


def _certificate_participants(
    db: Session,
    document: Document,
) -> list[CertificateParticipant]:
    audit_rows = db.scalars(
        select(AuditLog)
        .where(
            AuditLog.document_id == document.id,
            AuditLog.event_type.in_(("RECIPIENT_SIGNED", "DOCUMENT_SELF_SIGNED")),
        )
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
    ).all()
    audit_by_recipient: dict[str, AuditLog] = {}
    for event in audit_rows:
        event_recipient_id = (event.metadata_json or {}).get("recipient_id")
        if event_recipient_id is not None:
            audit_by_recipient[str(event_recipient_id)] = event

    recipients = db.scalars(
        select(DocumentRecipient)
        .where(
            DocumentRecipient.document_id == document.id,
            DocumentRecipient.status == RecipientStatus.SIGNED,
        )
        .order_by(DocumentRecipient.signing_order.asc(), DocumentRecipient.id.asc())
    ).all()
    if not recipients:
        legacy_event = next(
            (
                event
                for event in reversed(audit_rows)
                if event.event_type == "RECIPIENT_SIGNED"
            ),
            None,
        )
        if legacy_event is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Signed recipient metadata is unavailable for the certificate",
            )
        metadata = legacy_event.metadata_json or {}
        return [
            CertificateParticipant(
                role="Signer",
                name=str(metadata.get("recipient_name", "Signer")),
                email=legacy_event.actor_email or "Unknown",
                status="SIGNED",
                timestamp=legacy_event.created_at,
                ip_address=legacy_event.ip_address,
                user_agent=legacy_event.user_agent,
            )
        ]
    return [
        CertificateParticipant(
            role="Signer",
            name=recipient.name,
            email=recipient.email,
            status="SIGNED",
            timestamp=recipient.signed_at,
            ip_address=(
                audit_by_recipient.get(str(recipient.id)).ip_address
                if audit_by_recipient.get(str(recipient.id)) is not None
                else None
            ),
            user_agent=(
                audit_by_recipient.get(str(recipient.id)).user_agent
                if audit_by_recipient.get(str(recipient.id)) is not None
                else None
            ),
        )
        for recipient in recipients
    ]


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


def _deliver_next_recipient(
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
) -> None:
    try:
        email_service.send_signing_invitation(
            EmailMessage(
                to_email=recipient.email,
                recipient_name=recipient.name,
                sender_name=current_user.name,
                document_title=document.title,
                signing_url=signing_url,
                expires_at=signing_token.expires_at,
            )
        )
    except EmailDeliveryError as exc:
        safe_error = _safe_delivery_error(
            exc, raw_token=raw_token, signing_url=signing_url
        )
        signing_token.delivery_status = DeliveryStatus.FAILED
        signing_token.last_delivery_error = safe_error
        event_type = "EMAIL_DELIVERY_FAILED"
        metadata = {"recipient_email": recipient.email, "error": safe_error}
    else:
        signing_token.delivery_status = DeliveryStatus.SENT
        signing_token.last_delivery_error = None
        event_type = "EMAIL_SENT"
        metadata = {"recipient_email": recipient.email}
    record_audit_event(
        db,
        document_id=document.id,
        event_type=event_type,
        actor_type="SYSTEM",
        actor_email=recipient.email,
        request_meta=request_meta,
        metadata=metadata,
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise


def view_signing_document(
    raw_token: str,
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> GuestDocumentResponse:
    token, document = _get_signing_context(db, raw_token)
    fields_query = select(SignatureField).where(
        SignatureField.document_id == document.id
    )
    if token.recipient_id is not None:
        fields_query = fields_query.where(
            SignatureField.recipient_id == token.recipient_id
        )
    fields = list(
        db.scalars(
            fields_query
            .order_by(
                SignatureField.page_number.asc(),
                SignatureField.y_norm.asc(),
                SignatureField.x_norm.asc(),
                SignatureField.id.asc(),
            )
        ).all()
    )
    record_audit_event(
        db,
        document_id=document.id,
        event_type="DOCUMENT_VIEWED",
        actor_type="GUEST",
        actor_email=token.recipient_email,
        request_meta=request_meta,
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return GuestDocumentResponse(
        title=document.title,
        page_count=document.page_count,
        recipient_name=token.recipient_name,
        recipient_email=token.recipient_email,
        status=document.status,
        fields=fields,
        file_url="/api/public/sign/file",
    )


def view_original_pdf(
    raw_token: str,
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> Response:
    token, document = _get_signing_context(db, raw_token)
    signing_pdf = _read_current_pdf(document, storage)
    content_type = (
        "signed_pdf" if document.signed_storage_key is not None else "original_pdf"
    )
    record_audit_event(
        db,
        document_id=document.id,
        event_type="DOCUMENT_VIEWED",
        actor_type="GUEST",
        actor_email=token.recipient_email,
        request_meta=request_meta,
        metadata={"content": content_type},
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return Response(
        content=signing_pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                "inline; filename*=UTF-8''"
                f"{quote(document.original_filename, safe='')}"
            )
        },
    )


def complete_signing(
    raw_token: str,
    payload: CompleteSigningRequest,
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    request_meta: RequestMeta = Depends(get_request_meta),
    email_service: EmailBackend = Depends(get_email_service),
) -> CompleteSigningResponse:
    token, document = _get_signing_context(db, raw_token, for_update=True)
    fields_query = select(SignatureField).where(
        SignatureField.document_id == document.id
    )
    if token.recipient_id is not None:
        fields_query = fields_query.where(
            SignatureField.recipient_id == token.recipient_id
        )
    fields = list(
        db.scalars(
            fields_query.order_by(
                SignatureField.page_number.asc(), SignatureField.id.asc()
            )
        ).all()
    )
    if not fields:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This recipient has no assigned signature fields",
        )
    fields_by_id = {field.id: field for field in fields}
    submissions_by_id = {submission.field_id: submission for submission in payload.signatures}
    submitted_field_ids = set(submissions_by_id)
    if submitted_field_ids - fields_by_id.keys():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A submitted signature field does not belong to this document",
        )
    recipient = (
        db.get(DocumentRecipient, token.recipient_id)
        if token.recipient_id is not None
        else None
    )
    stamp_values: dict[uuid.UUID, bytes | str | bool] = {}
    audit_values: dict[str, object] = {}
    completion_date = datetime.now(timezone.utc).date().isoformat()
    recipient_name = recipient.name if recipient is not None else token.recipient_name
    recipient_email = recipient.email if recipient is not None else token.recipient_email
    for field in fields:
        field_type = getattr(field.field_type, "value", field.field_type)
        submission = submissions_by_id.get(field.id)
        if field_type in ("SIGNATURE", "INITIALS"):
            if submission is None or submission.signature_image_base64 is None:
                if field.required:
                    raise HTTPException(status_code=422, detail="Every required signature field must be completed")
                continue
            stamp_values[field.id] = decode_signature_image(submission.signature_image_base64)
        # These values come from the server clock and verified signer identity,
        # never from guest-submitted field values.
        elif field_type == "DATE_SIGNED":
            stamp_values[field.id] = completion_date
        elif field_type == "FULL_NAME":
            stamp_values[field.id] = recipient_name
        elif field_type == "EMAIL":
            stamp_values[field.id] = recipient_email
        elif field_type == "TEXT":
            value = submission.value_text if submission is not None else None
            if value is not None:
                value = value.strip()
            max_length = (
                field.validation_config.get("max_length")
                if isinstance(field.validation_config, dict)
                else None
            )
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

    completed_at = datetime.now(timezone.utc)
    token.used_at = completed_at
    token.revoked_at = completed_at
    if recipient is not None:
        recipient.status = RecipientStatus.SIGNED
        recipient.signed_at = completed_at

    signed_storage_key = f"signed/{document.id}/{uuid.uuid4()}.pdf"
    saved_signed_pdf = False
    next_recipient: DocumentRecipient | None = None
    next_token: SigningToken | None = None
    next_raw_token: str | None = None
    next_signing_url: str | None = None
    pre_certificate_sha256: str | None = None
    committed = False

    try:
        current_pdf = _read_current_pdf(document, storage)
        stamped_pdf = stamp_signatures_on_pdf(
            current_pdf,
            [
                (fields_by_id[field_id], value)
                for field_id, value in stamp_values.items()
            ],
        )
        # The certificate embeds this digest, so hash the PDF before appending it.
        digest_before_certificate = hashlib.sha256(stamped_pdf).hexdigest()

        recipients = list(
            db.scalars(
                select(DocumentRecipient)
                .where(DocumentRecipient.document_id == document.id)
                .order_by(
                    DocumentRecipient.signing_order.asc(),
                    DocumentRecipient.id.asc(),
                )
                .with_for_update()
            ).all()
        )
        is_final_signature = not recipients or all(
            item.status == RecipientStatus.SIGNED for item in recipients
        )
        db.flush()
        if recipient is None:
            signed_event_metadata = {
                "recipient_name": token.recipient_name,
                "signature_count": len(stamp_values),
                "field_values": audit_values,
            }
        else:
            signed_event_metadata = {
                "recipient_id": str(recipient.id),
                "recipient_name": recipient.name,
                "signature_count": len(stamp_values),
                "field_values": audit_values,
            }
        record_audit_event(
            db,
            document_id=document.id,
            event_type="RECIPIENT_SIGNED",
            actor_type="GUEST",
            actor_email=token.recipient_email,
            request_meta=request_meta,
            metadata=signed_event_metadata,
        )
        enqueue_webhook_event(
            db,
            owner_id=document.owner_id,
            event_type="recipient.signed",
            document_id=document.id,
            payload={"document_id": str(document.id), "recipient_id": str(recipient.id) if recipient else None},
        )
        if is_final_signature:
            enqueue_webhook_event(
                db,
                owner_id=document.owner_id,
                event_type="envelope.completed",
                document_id=document.id,
                payload={"document_id": str(document.id), "status": "SIGNED"},
            )
        db.flush()

        if is_final_signature:
            pre_certificate_sha256 = digest_before_certificate
            participants = _certificate_participants(
                db,
                document,
            )
            final_pdf = append_completion_certificate(
                stamped_pdf,
                document_id=document.id,
                title=document.title,
                original_sha256=document.original_sha256,
                pre_certificate_sha256=pre_certificate_sha256,
                routing_label=(
                    "SELF-SIGNED"
                    if document.is_self_signed
                    else document.routing_mode.value
                ),
                participants=participants,
                completed_at=completed_at,
            )
            document.status = DocumentStatus.SIGNED
            document.completed_at = completed_at
            document.pre_certificate_sha256 = pre_certificate_sha256
            document.page_count = inspect_pdf_bytes(final_pdf).page_count
            signed_pdf = final_pdf
        else:
            signed_pdf = stamped_pdf
            document.pre_certificate_sha256 = None

        signed_sha256 = hashlib.sha256(signed_pdf).hexdigest()
        saved_signed_pdf = True
        storage.save_bytes(
            signed_storage_key,
            signed_pdf,
            content_type="application/pdf",
        )
        document.signed_storage_key = signed_storage_key
        document.signed_sha256 = signed_sha256
        if is_final_signature:
            record_audit_event(
                db,
                document_id=document.id,
                event_type="DOCUMENT_SIGNED",
                actor_type="GUEST",
                actor_email=token.recipient_email,
                request_meta=request_meta,
                metadata={
                    "pre_certificate_sha256": pre_certificate_sha256,
                    "signed_sha256": signed_sha256,
                },
            )
        for field in fields:
            field_type = getattr(field.field_type, "value", field.field_type)
            if field_type not in ("TEXT", "CHECKBOX", "DATE_SIGNED", "FULL_NAME", "EMAIL"):
                continue
            value = stamp_values.get(field.id)
            db.add(
                FieldSubmission(
                    document_id=document.id,
                    field_id=field.id,
                    recipient_id=recipient.id if recipient is not None else None,
                    field_type=field.field_type,
                    value_text=value if isinstance(value, str) else None,
                    value_bool=value if isinstance(value, bool) else None,
                )
            )

        if (
            not is_final_signature
            and document.routing_mode == RoutingMode.SEQUENTIAL
        ):
            next_recipient = next(
                (
                    item
                    for item in recipients
                    if item.status == RecipientStatus.WAITING
                ),
                None,
            )
            if next_recipient is not None:
                next_recipient.status = RecipientStatus.PENDING
                next_raw_token, next_token_hash = generate_signing_token()
                next_signing_url = (
                    f"{settings.frontend_base_url.rstrip('/')}/sign"
                    f"#token={next_raw_token}"
                )
                next_token = SigningToken(
                    document_id=document.id,
                    recipient_id=next_recipient.id,
                    recipient_name=next_recipient.name,
                    recipient_email=next_recipient.email,
                    token_hash=next_token_hash,
                    delivery_status=DeliveryStatus.PENDING,
                    expires_at=completed_at
                    + timedelta(hours=settings.signing_link_expire_hours),
                )
                db.add(next_token)
                record_audit_event(
                    db,
                    document_id=document.id,
                    event_type="RECIPIENT_ACTIVATED",
                    actor_type="SYSTEM",
                    actor_email=next_recipient.email,
                    request_meta=request_meta,
                    metadata={
                        "recipient_id": str(next_recipient.id),
                        "signing_order": next_recipient.signing_order,
                    },
                )

        # Commit state and queued webhook rows before delivering external side effects.
        db.commit()
        committed = True
        if next_recipient is not None and next_token is not None:
            sender = db.get(User, document.owner_id)
            if sender is None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Document sender is unavailable",
                )
            _deliver_next_recipient(
                db,
                document,
                next_recipient,
                next_token,
                raw_token=next_raw_token or "",
                signing_url=next_signing_url or "",
                current_user=sender,
                request_meta=request_meta,
                email_service=email_service,
            )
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
            "Guest signature could not be applied",
            extra={"document_id": str(document.id)},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not complete the signature",
        ) from exc

    return CompleteSigningResponse(
        document_id=document.id,
        status=document.status,
        signed_sha256=signed_sha256,
        pre_certificate_sha256=pre_certificate_sha256,
        completed_at=completed_at,
    )


def reject_signing(
    raw_token: str,
    payload: RejectSigningRequest,
    db: Session = Depends(get_db),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> RejectSigningResponse:
    token, document = _get_signing_context(db, raw_token, for_update=True)
    declined_at = datetime.now(timezone.utc)
    token.used_at = declined_at
    token.revoked_at = declined_at
    document.status = DocumentStatus.ACTION_REQUIRED
    document.rejection_reason = payload.reason
    recipient = (
        db.get(DocumentRecipient, token.recipient_id)
        if token.recipient_id is not None
        else None
    )
    metadata = {"reason": payload.reason}
    if recipient is not None:
        recipient.status = RecipientStatus.DECLINED
        recipient.decline_reason = payload.reason
        metadata["recipient_id"] = str(recipient.id)
    record_audit_event(
        db,
        document_id=document.id,
        event_type="DOCUMENT_DECLINED",
        actor_type="GUEST",
        actor_email=token.recipient_email,
        request_meta=request_meta,
        metadata=metadata,
    )
    enqueue_webhook_event(
        db,
        owner_id=document.owner_id,
        event_type="envelope.declined",
        document_id=document.id,
        payload={"document_id": str(document.id), "recipient_id": str(recipient.id) if recipient else None},
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise

    return RejectSigningResponse(
        document_id=document.id,
        status=document.status,
        rejection_reason=payload.reason,
        declined_at=declined_at,
        completed_at=document.completed_at,
    )
