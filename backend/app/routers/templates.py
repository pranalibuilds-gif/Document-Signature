"""Document-template listing and creation API routes."""

from __future__ import annotations

import hashlib
import logging
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import (
    Document,
    DocumentRecipient,
    DocumentStatus,
    RecipientStatus,
    RoutingMode,
    SignatureField,
    Template,
    TemplateField,
    TemplateRole,
    User,
)
from app.routers.auth import get_current_user
from app.routers.documents import (
    _read_bounded_upload,
    _safe_filename,
    send_document_for_signature,
)
from app.schemas.signature import SendDocumentRequest
from app.schemas.template import (
    CreateEnvelopeFromTemplateRequest,
    TemplateFieldResponse,
    TemplateFieldsSaveRequest,
    TemplateResponse,
    TemplateRoleResponse,
    TemplateRolesSaveRequest,
)
from app.services.audit_service import record_audit_event
from app.services.email_service import EmailBackend, get_email_service
from app.services.pdf_service import PdfInspectionError, inspect_pdf_bytes
from app.services.storage_service import StorageBackend, get_storage_service
from app.utils.request_meta import RequestMeta, get_request_meta

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/templates", tags=["templates"])


def _owned_template(db: Session, template_id: uuid.UUID, owner_id: uuid.UUID, *, for_update: bool = False) -> Template:
    query = select(Template).where(Template.id == template_id, Template.owner_id == owner_id)
    if for_update:
        query = query.with_for_update()
    template = db.scalar(query)
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Template not found")
    return template


def _template_roles(db: Session, template_id: uuid.UUID) -> list[TemplateRole]:
    return list(db.scalars(select(TemplateRole).where(TemplateRole.template_id == template_id).order_by(TemplateRole.signing_order.asc(), TemplateRole.role_name.asc())).all())


def _template_fields(db: Session, template_id: uuid.UUID) -> list[TemplateField]:
    return list(db.scalars(select(TemplateField).where(TemplateField.template_id == template_id).order_by(TemplateField.page_number.asc(), TemplateField.id.asc())).all())


def _template_response(db: Session, template: Template) -> TemplateResponse:
    roles = _template_roles(db, template.id)
    fields = _template_fields(db, template.id)
    return TemplateResponse(
        id=template.id,
        name=template.name,
        description=template.description,
        original_filename=template.original_filename,
        sha256=template.sha256,
        page_count=template.page_count,
        routing_mode=template.routing_mode,
        roles=[TemplateRoleResponse.model_validate(role) for role in roles],
        fields=[
            TemplateFieldResponse.model_validate(field)
            for field in fields
        ],
        created_at=template.created_at,
        updated_at=template.updated_at,
    )


@router.post("", response_model=TemplateResponse)
async def create_template(
    file: UploadFile = File(...),
    name: str | None = Form(default=None),
    description: str | None = Form(default=None),
    routing_mode: RoutingMode = Form(default=RoutingMode.PARALLEL),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: StorageBackend = Depends(get_storage_service),
) -> TemplateResponse:
    pdf_bytes, _ = await _read_bounded_upload(file)
    try:
        inspection = inspect_pdf_bytes(pdf_bytes)
    except PdfInspectionError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    filename = _safe_filename(file.filename)
    template = Template(
        owner_id=current_user.id,
        name=(name or filename.rsplit(".", 1)[0]).strip()[:255] or "Template",
        description=(description.strip() if description and description.strip() else None),
        original_filename=filename,
        storage_key="",
        sha256=inspection.sha256_hex,
        page_count=inspection.page_count,
        routing_mode=routing_mode,
    )
    db.add(template)
    saved = False
    try:
        db.flush()
        template.storage_key = f"templates/{template.id}.pdf"
        storage.save_bytes(template.storage_key, pdf_bytes, content_type="application/pdf")
        saved = True
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        if saved:
            try:
                storage.delete(template.storage_key)
            except (OSError, ValueError):
                pass
        raise
    except (OSError, ValueError):
        db.rollback()
        if saved:
            try:
                storage.delete(template.storage_key)
            except (OSError, ValueError):
                pass
        raise
    db.refresh(template)
    return _template_response(db, template)


@router.get("", response_model=list[TemplateResponse])
def list_templates(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[TemplateResponse]:
    templates = db.scalars(select(Template).where(Template.owner_id == current_user.id).order_by(Template.created_at.desc())).all()
    return [_template_response(db, template) for template in templates]


@router.get("/{template_id}", response_model=TemplateResponse)
def get_template(template_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> TemplateResponse:
    return _template_response(db, _owned_template(db, template_id, current_user.id))


@router.put("/{template_id}/roles", response_model=list[TemplateRoleResponse])
def save_template_roles(template_id: uuid.UUID, payload: TemplateRolesSaveRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[TemplateRoleResponse]:
    template = _owned_template(db, template_id, current_user.id, for_update=True)
    existing_fields = db.scalar(select(TemplateField.id).where(TemplateField.template_id == template.id).limit(1))
    if existing_fields is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Remove template fields before replacing roles")

    if template.routing_mode == RoutingMode.SEQUENTIAL:
        orders = [role.signing_order for role in payload.roles]
        if sorted(orders) != list(range(1, len(payload.roles) + 1)):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Sequential signing orders must be 1..N")
    else:
        for role in payload.roles:
            role.signing_order = 1

    try:
        db.execute(delete(TemplateRole).where(TemplateRole.template_id == template.id))
        roles = [TemplateRole(template_id=template.id, role_name=role.role_name, signing_order=role.signing_order) for role in payload.roles]
        db.add_all(roles)
        db.flush()
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Role names must be unique") from exc
    except SQLAlchemyError:
        db.rollback()
        raise
    return [TemplateRoleResponse.model_validate(role) for role in db.scalars(select(TemplateRole).where(TemplateRole.template_id == template.id).order_by(TemplateRole.signing_order.asc(), TemplateRole.role_name.asc())).all()]


@router.put("/{template_id}/fields", response_model=list[TemplateFieldResponse])
def save_template_fields(
    template_id: uuid.UUID,
    payload: TemplateFieldsSaveRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TemplateFieldResponse]:
    template = _owned_template(db, template_id, current_user.id, for_update=True)
    roles = _template_roles(db, template.id)
    roles_by_id = {role.id: role for role in roles}
    roles_by_name = {role.role_name: role for role in roles}

    resolved_fields: list[TemplateField] = []
    for field in payload.fields:
        if field.page_number > template.page_count:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Template field page exceeds template page count")
        role = roles_by_id.get(field.role_id) if field.role_id is not None else roles_by_name.get(field.role_name or "")
        if role is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Template field role not found")
        resolved_fields.append(
            TemplateField(
                template_id=template.id,
                role_id=role.id,
                field_type=field.field_type,
                page_number=field.page_number,
                x_norm=field.x_norm,
                y_norm=field.y_norm,
                width_norm=field.width_norm,
                height_norm=field.height_norm,
                label=field.label,
                required=field.required,
                validation_config=field.validation_config,
            )
        )

    try:
        db.execute(delete(TemplateField).where(TemplateField.template_id == template.id))
        db.add_all(resolved_fields)
        db.flush()
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    return [
        TemplateFieldResponse.model_validate(field)
        for field in db.scalars(
            select(TemplateField)
            .where(TemplateField.template_id == template.id)
            .order_by(TemplateField.page_number.asc(), TemplateField.id.asc())
        ).all()
    ]


@router.get("/{template_id}/file")
def get_template_file(template_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), storage: StorageBackend = Depends(get_storage_service)) -> Response:
    template = _owned_template(db, template_id, current_user.id)
    try:
        pdf_bytes = storage.read_bytes(template.storage_key)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Stored template is unavailable") from exc
    if hashlib.sha256(pdf_bytes).hexdigest() != template.sha256:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Template integrity verification failed")
    return Response(content=pdf_bytes, media_type="application/pdf", headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(template.original_filename, safe='')}"})


@router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_template(template_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), storage: StorageBackend = Depends(get_storage_service)) -> Response:
    template = _owned_template(db, template_id, current_user.id, for_update=True)
    storage_key = template.storage_key
    db.delete(template)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    try:
        storage.delete(storage_key)
    except (OSError, ValueError):
        logger.exception("Template storage cleanup failed", extra={"storage_key": storage_key})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{template_id}/envelopes")
def create_envelope_from_template(template_id: uuid.UUID, payload: CreateEnvelopeFromTemplateRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), storage: StorageBackend = Depends(get_storage_service), email_service: EmailBackend = Depends(get_email_service), request_meta: RequestMeta = Depends(get_request_meta)):
    template = _owned_template(db, template_id, current_user.id)
    roles = _template_roles(db, template.id)
    role_names = [role.role_name for role in roles]
    assignment_names = [assignment.role_name for assignment in payload.role_assignments]
    if len(set(assignment_names)) != len(assignment_names) or set(assignment_names) != set(role_names) or len(assignment_names) != len(role_names):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Role assignments must include each template role exactly once")
    emails = [str(assignment.email).lower() for assignment in payload.role_assignments]
    if len(set(emails)) != len(emails):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Recipient emails must be unique within an envelope")

    try:
        template_pdf = storage.read_bytes(template.storage_key)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Stored template is unavailable") from exc
    if hashlib.sha256(template_pdf).hexdigest() != template.sha256:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Template integrity verification failed")

    document = Document(
        owner_id=current_user.id,
        title=payload.title or template.name,
        original_filename=template.original_filename,
        original_storage_key="",
        original_sha256=template.sha256,
        routing_mode=template.routing_mode,
        is_self_signed=False,
        page_count=template.page_count,
        file_size_bytes=len(template_pdf),
        status=DocumentStatus.DRAFT,
    )
    db.add(document)
    try:
        db.flush()
        document.original_storage_key = f"originals/{document.id}.pdf"
        # Keep each envelope's original independent of later template changes.
        storage.save_bytes(document.original_storage_key, template_pdf, content_type="application/pdf")
        role_by_id = {role.id: role for role in roles}
        assignment_by_name = {assignment.role_name: assignment for assignment in payload.role_assignments}
        recipients: dict[str, DocumentRecipient] = {}
        for role in roles:
            assignment = assignment_by_name[role.role_name]
            recipient = DocumentRecipient(
                document_id=document.id,
                name=assignment.name,
                email=str(assignment.email).lower(),
                signing_order=role.signing_order if template.routing_mode == RoutingMode.SEQUENTIAL else 1,
                status=RecipientStatus.WAITING,
            )
            db.add(recipient)
            recipients[role.role_name] = recipient
        db.flush()
        for template_field in _template_fields(db, template.id):
            role = role_by_id[template_field.role_id]
            db.add(SignatureField(
                document_id=document.id,
                recipient_id=recipients[role.role_name].id,
                field_type=template_field.field_type,
                validation_config=template_field.validation_config,
                page_number=template_field.page_number,
                x_norm=template_field.x_norm,
                y_norm=template_field.y_norm,
                width_norm=template_field.width_norm,
                height_norm=template_field.height_norm,
                label=template_field.label,
                required=template_field.required,
            ))
        record_audit_event(db, document_id=document.id, event_type="DOCUMENT_CREATED_FROM_TEMPLATE", actor_type="SENDER", actor_id=current_user.id, actor_email=current_user.email, request_meta=request_meta, metadata={"template_id": str(template.id)})
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        try:
            storage.delete(document.original_storage_key)
        except (OSError, ValueError):
            pass
        raise
    except (OSError, ValueError):
        db.rollback()
        try:
            storage.delete(document.original_storage_key)
        except (OSError, ValueError):
            pass
        raise

    if payload.dispatch:
        return send_document_for_signature(
            document.id,
            SendDocumentRequest(),
            current_user,
            db,
            email_service,
            request_meta,
        )
    return {"document_id": document.id, "status": document.status}
