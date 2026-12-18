from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import Authenticated, Database
from .config import Settings
from .db import utcnow
from .models import ActionKind, ActionStatus, OrderStatus, SmsOrder, SmsOrderAction, new_id
from .provider import Country, ProviderError, ServicePage, provider_id, provider_phone


router = APIRouter(prefix="/api", tags=["sms"])
Key = Annotated[UUID, Header(alias="Idempotency-Key")]
CountryCode = Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
RELEASABLE = {OrderStatus.WAITING, OrderStatus.PAUSED}
UNRESOLVED = {ActionStatus.QUEUED, ActionStatus.EXECUTING, ActionStatus.UNKNOWN}


class TakeForm(BaseModel):
    service_id: str = Field(min_length=1, max_length=64)
    country: CountryCode
    keyword: str = Field(default="", max_length=80)
    page: int = Field(default=1, ge=1, le=10000)


class ReviewForm(BaseModel):
    action_id: UUID
    decision: Literal["allocated", "released", "not_applied", "inconclusive"]
    reference: str = Field(min_length=2, max_length=160)
    request_id: str | None = Field(default=None, max_length=96)
    phone: str | None = Field(default=None, max_length=48)
    expired: bool = False


class Receipt(BaseModel):
    order_id: str
    action_id: str


class ActionView(BaseModel):
    id: str
    kind: ActionKind
    status: ActionStatus
    result_code: str | None
    created_at: datetime
    started_at: datetime | None
    reviewed_at: datetime | None
    review_decision: str | None
    review_reference: str | None


class OrderView(BaseModel):
    id: str
    status: OrderStatus
    country_name: str
    service_name: str
    supplier: str
    cost: Decimal | None
    masked_phone: str | None
    last_error: str | None
    created_at: datetime
    last_action: ActionView | None


class OrderDetail(OrderView):
    request_id: str | None
    phone: str | None
    code: str | None
    code_visible_until: datetime | None
    deadline_at: datetime | None
    next_poll_at: datetime | None
    parent_id: str | None
    can_release: bool
    can_reuse: bool


class OrderPage(BaseModel):
    items: list[OrderView]
    total: int
    page: int
    size: int


def utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None else None


def request_key(upstream: str, request_id: str) -> str:
    return sha256(f"{upstream}:{request_id}".encode()).hexdigest()


def owned_order(db: Session, admin_id: str, order_id: str, *, lock: bool = False) -> SmsOrder:
    query = select(SmsOrder).where(SmsOrder.id == order_id, SmsOrder.admin_id == admin_id)
    order = db.scalar(query.with_for_update() if lock else query)
    if order is None:
        raise HTTPException(404, "order_not_found")
    return order


def digest(kind: ActionKind, target: str | None, params: dict) -> str:
    payload = json.dumps([kind, target, params], sort_keys=True, ensure_ascii=False)
    return sha256(payload.encode()).hexdigest()


def existing_intent(db: Session, admin_id: str, key: UUID, fingerprint: str) -> Receipt | None:
    action = db.scalar(
        select(SmsOrderAction).where(
            SmsOrderAction.admin_id == admin_id, SmsOrderAction.idempotency_key == str(key)
        )
    )
    if action is None:
        return None
    if action.fingerprint != fingerprint:
        raise HTTPException(409, "idempotency_conflict")
    return Receipt(order_id=action.order_id, action_id=action.id)


def queue(
    db: Session,
    order: SmsOrder,
    key: UUID,
    fingerprint: str,
    kind: ActionKind,
    target_request_id: str | None = None,
) -> Receipt:
    action = SmsOrderAction(
        id=new_id(),
        order_id=order.id,
        admin_id=order.admin_id,
        kind=kind,
        idempotency_key=str(key),
        pending_slot=order.id,
        fingerprint=fingerprint,
        previous_status=order.status,
        target_request_id=target_request_id,
    )
    db.add_all([order, action])
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        replay = existing_intent(db, order.admin_id, key, fingerprint)
        if replay is not None:
            return replay
        if kind == ActionKind.RELEASE:
            raise HTTPException(409, "action_pending") from None
        raise HTTPException(409, "active_number_conflict") from None
    return Receipt(order_id=order.id, action_id=action.id)


def safe_catalog_error(error: ProviderError) -> HTTPException:
    if error.code == "country_unknown":
        return HTTPException(422, error.code)
    return HTTPException(503, error.code)


def action_view(action: SmsOrderAction | None) -> ActionView | None:
    if action is None:
        return None
    return ActionView(
        id=action.id,
        kind=action.kind,
        status=action.status,
        result_code=action.result_code,
        created_at=utc(action.created_at),
        started_at=utc(action.started_at),
        reviewed_at=utc(action.reviewed_at),
        review_decision=action.review_decision,
        review_reference=action.review_reference,
    )


def latest_action(db: Session, order_id: str) -> SmsOrderAction | None:
    return db.scalar(
        select(SmsOrderAction)
        .where(SmsOrderAction.order_id == order_id)
        .order_by(SmsOrderAction.created_at.desc(), SmsOrderAction.id.desc())
        .limit(1)
    )


def summary(order: SmsOrder, action: SmsOrderAction | None) -> OrderView:
    digits = "".join(character for character in (order.phone or "") if character.isdigit())
    return OrderView(
        id=order.id,
        status=order.status,
        country_name=order.country_name,
        service_name=order.service_name,
        supplier=order.supplier,
        cost=order.cost,
        masked_phone=f"•••• {digits[-4:]}" if digits else None,
        last_error=order.last_error,
        created_at=utc(order.created_at),
        last_action=action_view(action),
    )


def detail(request: Request, db: Session, order: SmsOrder) -> OrderDetail:
    action = latest_action(db, order.id)
    code = None
    if order.code_ciphertext and order.code_visible_until and order.code_visible_until > utcnow():
        code = request.app.state.cipher.decrypt(order.code_ciphertext).decode()
    settings = request.app.state.settings
    pending = bool(action and action.status in UNRESOLVED)
    current_upstream = order.upstream == settings.provider
    return OrderDetail(
        **summary(order, action).model_dump(),
        request_id=order.request_id,
        phone=order.phone,
        code=code,
        code_visible_until=utc(order.code_visible_until),
        deadline_at=utc(order.deadline_at),
        next_poll_at=utc(order.next_poll_at),
        parent_id=order.parent_id,
        can_release=current_upstream and bool(order.request_id) and order.status in RELEASABLE and not pending,
        can_reuse=settings.enable_reuse and current_upstream and bool(order.request_id) and order.status == OrderStatus.RECEIVED,
    )


def save_number(
    order: SmsOrder, request_id: str, phone: str, now: datetime, settings: Settings, *, expired: bool = False
) -> None:
    order.request_id = request_id
    order.phone = phone
    order.active_request_key = None if expired else request_key(order.upstream, request_id)
    order.status = OrderStatus.EXPIRED if expired else OrderStatus.WAITING
    order.deadline_at = None if expired else now + timedelta(seconds=settings.wait_seconds)
    order.next_poll_at = None if expired else now + timedelta(seconds=settings.poll_seconds)
    order.poll_failures = 0
    order.last_error = None


def mark_released(order: SmsOrder) -> None:
    order.status = OrderStatus.RELEASED
    order.active_request_key = None
    order.next_poll_at = None
    order.last_error = None


def resume_after_release_failure(order: SmsOrder, action: SmsOrderAction, now: datetime) -> None:
    waiting = action.previous_status == OrderStatus.WAITING and order.deadline_at and order.deadline_at > now
    order.status = OrderStatus.WAITING if waiting else OrderStatus.PAUSED
    order.next_poll_at = now if waiting else None


@router.get("/countries")
def get_countries(request: Request, _user: Authenticated) -> list[Country]:
    try:
        return request.app.state.provider.countries()
    except ProviderError as error:
        raise safe_catalog_error(error) from None


@router.get("/services")
def get_services(
    request: Request,
    _user: Authenticated,
    country: Annotated[str, Query(pattern=r"^[A-Z]{2}$")],
    keyword: Annotated[str, Query(max_length=80)] = "",
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
) -> ServicePage:
    try:
        return request.app.state.provider.services(country, keyword.strip(), page)
    except ProviderError as error:
        raise safe_catalog_error(error) from None


@router.post("/orders", status_code=202)
def take_order(form: TakeForm, request: Request, user: Authenticated, db: Database, key: Key) -> Receipt:
    fingerprint = digest(ActionKind.TAKE, None, form.model_dump())
    replay = existing_intent(db, user.admin_id, key, fingerprint)
    if replay is not None:
        return replay

    try:
        catalog = request.app.state.provider.services(form.country, form.keyword.strip(), form.page)
    except ProviderError as error:
        raise safe_catalog_error(error) from None
    service = next((item for item in catalog.items if item.service_id == form.service_id), None)
    if service is None:
        raise HTTPException(422, "service_not_found")

    order = SmsOrder(
        id=new_id(),
        admin_id=user.admin_id,
        upstream=request.app.state.settings.provider,
        service_id=service.service_id,
        country_code=service.country_code,
        country_name=service.country_name,
        service_name=service.name,
        supplier=service.supplier,
        cost=service.cost,
        status=OrderStatus.QUEUED,
    )
    return queue(db, order, key, fingerprint, ActionKind.TAKE)


@router.get("/orders")
def list_orders(
    user: Authenticated,
    db: Database,
    status: OrderStatus | None = None,
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
    size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> OrderPage:
    conditions = [SmsOrder.admin_id == user.admin_id]
    if status is not None:
        conditions.append(SmsOrder.status == status)
    total = db.scalar(select(func.count()).select_from(SmsOrder).where(*conditions))
    orders = db.scalars(
        select(SmsOrder)
        .where(*conditions)
        .order_by(SmsOrder.created_at.desc(), SmsOrder.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    return OrderPage(
        items=[summary(order, latest_action(db, order.id)) for order in orders],
        total=total or 0,
        page=page,
        size=size,
    )


@router.get("/orders/{order_id}")
def get_order(order_id: UUID, request: Request, user: Authenticated, db: Database) -> OrderDetail:
    return detail(request, db, owned_order(db, user.admin_id, str(order_id)))


@router.post("/orders/{order_id}/release", status_code=202)
def release_order(order_id: UUID, request: Request, user: Authenticated, db: Database, key: Key) -> Receipt:
    order = owned_order(db, user.admin_id, str(order_id), lock=True)
    fingerprint = digest(ActionKind.RELEASE, order.id, {})
    replay = existing_intent(db, user.admin_id, key, fingerprint)
    if replay is not None:
        return replay
    if order.upstream != request.app.state.settings.provider or not order.request_id or order.status not in RELEASABLE:
        raise HTTPException(409, "release_not_available")
    action = latest_action(db, order.id)
    if action and action.status in UNRESOLVED:
        raise HTTPException(409, "action_pending")
    return queue(db, order, key, fingerprint, ActionKind.RELEASE, order.request_id)


@router.post("/orders/{order_id}/reuse", status_code=202)
def reuse_order(order_id: UUID, request: Request, user: Authenticated, db: Database, key: Key) -> Receipt:
    source = owned_order(db, user.admin_id, str(order_id), lock=True)
    fingerprint = digest(ActionKind.REUSE, source.id, {})
    replay = existing_intent(db, user.admin_id, key, fingerprint)
    if replay is not None:
        return replay
    settings = request.app.state.settings
    if (
        not settings.enable_reuse or source.upstream != settings.provider
        or source.status != OrderStatus.RECEIVED or not source.request_id
    ):
        raise HTTPException(409, "reuse_not_available")
    order = SmsOrder(
        id=new_id(),
        admin_id=user.admin_id,
        parent_id=source.id,
        upstream=source.upstream,
        service_id=source.service_id,
        country_code=source.country_code,
        country_name=source.country_name,
        service_name=source.service_name,
        supplier=source.supplier,
        cost=source.cost,
        status=OrderStatus.QUEUED,
        active_request_key=request_key(source.upstream, source.request_id),
    )
    return queue(db, order, key, fingerprint, ActionKind.REUSE, source.request_id)


@router.post("/orders/{order_id}/reconcile")
def reconcile(
    order_id: UUID, form: ReviewForm, request: Request, user: Authenticated, db: Database
) -> OrderDetail:
    order = owned_order(db, user.admin_id, str(order_id), lock=True)
    action = latest_action(db, order.id)
    if (
        order.status != OrderStatus.REVIEW
        or action is None
        or action.id != str(form.action_id)
        or action.status != ActionStatus.UNKNOWN
    ):
        raise HTTPException(409, "review_not_available")
    evidence = form.reference.strip()
    if len(evidence) < 2 or not evidence.isprintable():
        raise HTTPException(422, "reference_required")

    now = utcnow()
    settings = request.app.state.settings
    if form.decision == "allocated":
        if action.kind not in {ActionKind.TAKE, ActionKind.REUSE} or order.upstream != settings.provider:
            raise HTTPException(409, "review_result_conflict")
        try:
            upstream_id, phone = provider_id(form.request_id), provider_phone(form.phone)
        except ProviderError:
            raise HTTPException(422, "allocation_details_required") from None
        save_number(order, upstream_id, phone, now, settings, expired=form.expired)
        action.status = ActionStatus.SUCCEEDED
    elif form.decision == "released":
        if action.kind != ActionKind.RELEASE:
            raise HTTPException(409, "review_result_conflict")
        mark_released(order)
        action.status = ActionStatus.SUCCEEDED
    elif form.decision == "not_applied":
        if action.kind == ActionKind.RELEASE:
            resume_after_release_failure(order, action, now)
        else:
            order.status = OrderStatus.FAILED
            order.active_request_key = None
        order.last_error = None
        action.status = ActionStatus.FAILED

    action.reviewed_by = user.admin_id
    action.reviewed_at = now
    action.review_decision = form.decision
    action.review_reference = evidence
    if action.status != ActionStatus.UNKNOWN:
        action.pending_slot = None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "active_number_conflict") from None
    return detail(request, db, order)
