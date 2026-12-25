"""Webhook configuration and delivery API routes."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import User, WebhookDelivery, WebhookEndpoint
from app.routers.auth import get_current_user
from app.schemas.webhook import (
    WebhookDeliveryResponse,
    WebhookEndpointCreate,
    WebhookEndpointPatch,
    WebhookEndpointResponse,
)
from app.services.webhook_service import SUPPORTED_EVENTS

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _owned_endpoint(db: Session, owner_id: uuid.UUID, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    endpoint = db.scalar(
        select(WebhookEndpoint).where(
            WebhookEndpoint.id == endpoint_id,
            WebhookEndpoint.owner_id == owner_id,
        )
    )
    if endpoint is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Webhook endpoint not found")
    return endpoint


@router.post("", response_model=WebhookEndpointResponse)
def create_webhook(
    payload: WebhookEndpointCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WebhookEndpoint:
    unsupported = set(payload.events) - SUPPORTED_EVENTS
    if unsupported:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unsupported events: {sorted(unsupported)}")
    endpoint = WebhookEndpoint(
        owner_id=current_user.id,
        url=str(payload.url),
        signing_secret=payload.signing_secret,
        events=payload.events,
        is_active=payload.is_active,
    )
    db.add(endpoint)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    db.refresh(endpoint)
    return endpoint


@router.get("", response_model=list[WebhookEndpointResponse])
def list_webhooks(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[WebhookEndpoint]:
    return list(db.scalars(select(WebhookEndpoint).where(WebhookEndpoint.owner_id == current_user.id).order_by(WebhookEndpoint.created_at.desc())).all())


@router.patch("/{endpoint_id}", response_model=WebhookEndpointResponse)
def patch_webhook(endpoint_id: uuid.UUID, payload: WebhookEndpointPatch, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> WebhookEndpoint:
    endpoint = _owned_endpoint(db, current_user.id, endpoint_id)
    if payload.events is not None:
        unsupported = set(payload.events) - SUPPORTED_EVENTS
        if unsupported:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unsupported events: {sorted(unsupported)}")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(endpoint, field, str(value) if field == "url" and value is not None else value)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    db.refresh(endpoint)
    return endpoint


@router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_webhook(endpoint_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    endpoint = _owned_endpoint(db, current_user.id, endpoint_id)
    db.delete(endpoint)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    return None


@router.get("/{endpoint_id}/deliveries", response_model=list[WebhookDeliveryResponse])
def list_deliveries(endpoint_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[WebhookDelivery]:
    _owned_endpoint(db, current_user.id, endpoint_id)
    return list(
        db.scalars(
            select(WebhookDelivery)
            .where(WebhookDelivery.endpoint_id == endpoint_id)
            .order_by(WebhookDelivery.created_at.desc())
        ).all()
    )
