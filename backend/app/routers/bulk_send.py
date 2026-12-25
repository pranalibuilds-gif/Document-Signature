"""API routes for creating bulk-send document campaigns."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import EmailStr, TypeAdapter
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import (
    BulkBatchStatus,
    BulkItemStatus,
    BulkSendBatch,
    BulkSendItem,
    Template,
    TemplateRole,
    User,
)
from app.routers.auth import get_current_user
from app.routers.templates import create_envelope_from_template
from app.schemas.bulk_send import BulkSendBatchResponse, BulkSendItemResponse
from app.schemas.template import CreateEnvelopeFromTemplateRequest, RoleAssignmentInput
from app.services.email_service import EmailBackend, get_email_service
from app.services.storage_service import StorageBackend, get_storage_service
from app.utils.request_meta import RequestMeta, get_request_meta

router = APIRouter(prefix="/bulk-send", tags=["bulk-send"])
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ROWS = 500
email_adapter = TypeAdapter(EmailStr)


def _owned_template(db: Session, template_id: uuid.UUID, owner_id: uuid.UUID) -> Template:
    template = db.scalar(select(Template).where(Template.id == template_id, Template.owner_id == owner_id))
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Template not found")
    return template


def _owned_batch(db: Session, batch_id: uuid.UUID, owner_id: uuid.UUID) -> BulkSendBatch:
    batch = db.scalar(select(BulkSendBatch).where(BulkSendBatch.id == batch_id, BulkSendBatch.owner_id == owner_id))
    if batch is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bulk send batch not found")
    return batch


def _batch_response(db: Session, batch: BulkSendBatch, *, include_items: bool) -> BulkSendBatchResponse:
    items = (
        list(db.scalars(select(BulkSendItem).where(BulkSendItem.batch_id == batch.id).order_by(BulkSendItem.row_number.asc())).all())
        if include_items
        else []
    )
    return BulkSendBatchResponse(
        id=batch.id,
        template_id=batch.template_id,
        status=batch.status,
        total_rows=batch.total_rows,
        succeeded_rows=batch.succeeded_rows,
        failed_rows=batch.failed_rows,
        created_at=batch.created_at,
        completed_at=batch.completed_at,
        items=[
            BulkSendItemResponse(
                id=item.id,
                row_number=item.row_number,
                document_id=item.document_id,
                recipient_summary_json=item.recipient_summary_json,
                status=item.status,
                error_message=item.error_message,
                created_at=item.created_at,
            )
            for item in items
        ],
    )


@router.post("/{template_id}", response_model=BulkSendBatchResponse)
async def bulk_send_template(
    template_id: uuid.UUID,
    file: UploadFile = File(...),
    title_prefix: str | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
    email_service: EmailBackend = Depends(get_email_service),
    request_meta: RequestMeta = Depends(get_request_meta),
) -> BulkSendBatchResponse:
    template = _owned_template(db, template_id, current_user.id)
    roles = list(db.scalars(select(TemplateRole).where(TemplateRole.template_id == template.id).order_by(TemplateRole.signing_order.asc())).all())
    content = await file.read(MAX_CSV_BYTES + 1)
    if len(content) > MAX_CSV_BYTES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="CSV exceeds size limit")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="CSV must be UTF-8") from exc
    reader = csv.DictReader(io.StringIO(text))
    headers = {header.strip().lower(): header for header in (reader.fieldnames or []) if header}
    required_headers: dict[str, str] = {}
    for role in roles:
        role_key = role.role_name.strip().lower().replace(" ", "_")
        name_header = f"{role_key}_name"
        email_header = f"{role_key}_email"
        if name_header not in headers or email_header not in headers:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Missing required CSV columns: {name_header}, {email_header}")
        required_headers[f"{role.role_name}:name"] = headers[name_header]
        required_headers[f"{role.role_name}:email"] = headers[email_header]

    rows = list(reader)
    if len(rows) > MAX_CSV_ROWS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="CSV exceeds row limit")
    batch = BulkSendBatch(owner_id=current_user.id, template_id=template.id, status=BulkBatchStatus.PROCESSING, total_rows=len(rows))
    db.add(batch)
    db.flush()

    for row_number, row in enumerate(rows, start=1):
        assignments = []
        error = None
        emails: list[str] = []
        for role in roles:
            name = (row.get(required_headers[f"{role.role_name}:name"]) or "").strip()
            email = (row.get(required_headers[f"{role.role_name}:email"]) or "").strip().lower()
            if not name:
                error = f"{role.role_name} name is required"
                break
            if not email:
                error = f"{role.role_name} email is required"
                break
            try:
                email_adapter.validate_python(email)
            except Exception:
                error = f"{role.role_name} email is invalid"
                break
            emails.append(email)
            assignments.append({"role_name": role.role_name, "name": name, "email": email})
        if error is None and len(set(emails)) != len(emails):
            error = "Recipient emails must be unique within a row"

        item = BulkSendItem(
            batch_id=batch.id,
            row_number=row_number,
            recipient_summary_json={"assignments": assignments},
            status=BulkItemStatus.FAILED,
        )
        if error is not None:
            item.error_message = error
            batch.failed_rows += 1
            db.add(item)
            continue

        try:
            envelope = create_envelope_from_template(
                template.id,
                CreateEnvelopeFromTemplateRequest(
                    title=f"{title_prefix.strip()} {row_number}" if title_prefix and title_prefix.strip() else None,
                    role_assignments=[RoleAssignmentInput.model_validate(a) for a in assignments],
                    dispatch=True,
                ),
                current_user,
                db,
                storage,
                email_service,
                request_meta,
            )
            document_id = envelope.document_id if hasattr(envelope, "document_id") else envelope.get("document_id")
            item.document_id = document_id
            item.status = BulkItemStatus.DISPATCHED
            item.error_message = None
            batch.succeeded_rows += 1
            db.add(item)
        except Exception as exc:
            item.error_message = str(exc)[:500]
            batch.failed_rows += 1
            db.add(item)

    if batch.failed_rows == 0:
        batch.status = BulkBatchStatus.COMPLETED
    elif batch.succeeded_rows == 0:
        batch.status = BulkBatchStatus.FAILED
    else:
        batch.status = BulkBatchStatus.PARTIAL_FAILURE
    batch.completed_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    db.refresh(batch)
    return _batch_response(db, batch, include_items=True)


@router.get("", response_model=list[BulkSendBatchResponse])
def list_batches(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[BulkSendBatchResponse]:
    batches = db.scalars(select(BulkSendBatch).where(BulkSendBatch.owner_id == current_user.id).order_by(BulkSendBatch.created_at.desc())).all()
    return [_batch_response(db, batch, include_items=False) for batch in batches]


@router.get("/{batch_id}", response_model=BulkSendBatchResponse)
def get_batch(batch_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> BulkSendBatchResponse:
    return _batch_response(db, _owned_batch(db, batch_id, current_user.id), include_items=True)
