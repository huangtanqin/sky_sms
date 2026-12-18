from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from time import monotonic, sleep

from cryptography.fernet import Fernet
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .db import create_database_engine, create_session_factory, utcnow
from .models import ActionKind, ActionStatus, OrderStatus, SmsOrder, SmsOrderAction, new_id
from .orders import RELEASABLE, mark_released, resume_after_release_failure, save_number
from .provider import Number, Provider, ProviderError, Sms, create_provider


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    order_id: str
    claim_id: str
    target: str
    kind: ActionKind | None = None
    action_id: str | None = None


def lease_available(now: datetime):
    return or_(SmsOrder.lease_until.is_(None), SmsOrder.lease_until <= now)


def pending_action(order_id):
    return exists().where(
        SmsOrderAction.pending_slot == order_id
    )


class Worker:
    def __init__(self, settings: Settings, sessions: sessionmaker[Session], provider: Provider) -> None:
        self.settings = settings
        self.sessions = sessions
        self.provider = provider
        self.cipher = Fernet(settings.code_key.get_secret_value().encode())
        self.last_heartbeat = float("-inf")

    def recover(self, now: datetime) -> None:
        with self.sessions.begin() as db:
            stale = db.execute(
                select(SmsOrderAction, SmsOrder)
                .join(SmsOrder, SmsOrderAction.order_id == SmsOrder.id)
                .where(
                    SmsOrder.upstream == self.settings.provider,
                    SmsOrderAction.status == ActionStatus.EXECUTING,
                    SmsOrderAction.claim_id == SmsOrder.claim_id,
                    SmsOrder.lease_until <= now,
                )
                .limit(50)
            ).all()
            for action, order in stale:
                changed = db.execute(
                    update(SmsOrder)
                    .where(SmsOrder.id == order.id, SmsOrder.claim_id == action.claim_id, SmsOrder.lease_until <= now)
                    .values(
                        claim_id=None, lease_until=None, next_poll_at=None,
                        status=OrderStatus.REVIEW, last_error="action_interrupted",
                    )
                )
                if changed.rowcount == 1:
                    action.status = ActionStatus.UNKNOWN
                    action.result_code = "action_interrupted"
                    action.finished_at = now
                    log.warning("order=%s action=%s result=action_interrupted", order.id, action.kind)
            db.execute(
                update(SmsOrder)
                .where(SmsOrder.code_ciphertext.is_not(None), SmsOrder.code_visible_until <= now)
                .values(code_ciphertext=None)
            )

    def _new_lease(self, db: Session, order: SmsOrder, now: datetime, *guards) -> str | None:
        claim = new_id()
        changed = db.execute(
            update(SmsOrder)
            .where(SmsOrder.id == order.id, SmsOrder.status == order.status, lease_available(now), *guards)
            .values(claim_id=claim, lease_until=now + timedelta(seconds=self.settings.lease_seconds))
        )
        return claim if changed.rowcount == 1 else None

    def claim_action(self, now: datetime) -> Job | None:
        with self.sessions() as db:
            row = db.execute(
                select(SmsOrderAction, SmsOrder)
                .join(SmsOrder, SmsOrderAction.order_id == SmsOrder.id)
                .where(
                    SmsOrderAction.status == ActionStatus.QUEUED,
                    SmsOrder.upstream == self.settings.provider,
                    lease_available(now),
                )
                .order_by(SmsOrderAction.created_at, SmsOrderAction.id)
                .limit(1)
            ).one_or_none()
            if row is None:
                return None
            action, order = row
            claim = self._new_lease(db, order, now)
            if claim is None:
                return None
            kind = ActionKind(action.kind)
            target = order.service_id if kind == ActionKind.TAKE else action.target_request_id
            allowed = order.status in RELEASABLE if kind == ActionKind.RELEASE else order.status == OrderStatus.QUEUED
            if not allowed or not target:
                db.execute(
                    update(SmsOrderAction)
                    .where(SmsOrderAction.id == action.id, SmsOrderAction.status == ActionStatus.QUEUED)
                    .values(status=ActionStatus.CANCELLED, pending_slot=None, result_code="order_state_changed", finished_at=now)
                )
                order.claim_id = None
                order.lease_until = None
                db.commit()
                return None
            changed = db.execute(
                update(SmsOrderAction)
                .where(SmsOrderAction.id == action.id, SmsOrderAction.status == ActionStatus.QUEUED)
                .values(status=ActionStatus.EXECUTING, claim_id=claim, started_at=now, previous_status=order.status)
            )
            if changed.rowcount != 1:
                return None
            db.commit()
            return Job(order.id, claim, target, kind, action.id)

    def claim_poll(self, now: datetime) -> Job | None:
        with self.sessions() as db:
            order = db.scalar(
                select(SmsOrder)
                .where(
                    SmsOrder.upstream == self.settings.provider,
                    SmsOrder.status == OrderStatus.WAITING,
                    SmsOrder.request_id.is_not(None),
                    SmsOrder.next_poll_at <= now,
                    lease_available(now),
                    ~pending_action(SmsOrder.id),
                )
                .order_by(SmsOrder.next_poll_at, SmsOrder.id)
                .limit(1)
            )
            if order is None or order.request_id is None:
                return None
            claim = self._new_lease(
                db, order, now, SmsOrder.next_poll_at <= now, ~pending_action(SmsOrder.id)
            )
            if claim is None:
                return None
            if order.deadline_at and order.deadline_at <= now:
                order.status = OrderStatus.PAUSED
                order.next_poll_at = None
                order.claim_id = None
                order.lease_until = None
                db.commit()
                return None
            db.commit()
            return Job(order.id, claim, order.request_id)

    def _consume_lease(self, db: Session, job: Job, now: datetime) -> SmsOrder | None:
        changed = db.execute(
            update(SmsOrder)
            .where(SmsOrder.id == job.order_id, SmsOrder.claim_id == job.claim_id, SmsOrder.lease_until > now)
            .values(claim_id=None, lease_until=None)
        )
        return db.get(SmsOrder, job.order_id) if changed.rowcount == 1 else None

    def finish_action(self, job: Job, number: Number | None, error: ProviderError | None) -> None:
        now = utcnow()
        with self.sessions.begin() as db:
            order = self._consume_lease(db, job, now)
            if order is None:
                return
            action = db.get(SmsOrderAction, job.action_id)
            if action is None or action.claim_id != job.claim_id or action.status != ActionStatus.EXECUTING:
                raise RuntimeError("Action and order claims do not match")
            action.finished_at = now
            action.result_code = error.code if error else None
            if error is None:
                action.status = ActionStatus.SUCCEEDED
                action.pending_slot = None
                if job.kind == ActionKind.RELEASE:
                    mark_released(order)
                else:
                    assert number is not None
                    save_number(order, number.request_id, number.phone, now, self.settings)
            elif error.definitive:
                action.status = ActionStatus.FAILED
                action.pending_slot = None
                if job.kind == ActionKind.RELEASE:
                    resume_after_release_failure(order, action, now)
                else:
                    order.status = OrderStatus.FAILED
                    order.active_request_key = None
                order.last_error = error.code
            else:
                action.status = ActionStatus.UNKNOWN
                order.status = OrderStatus.REVIEW
                order.next_poll_at = None
                order.last_error = error.code

    def finish_poll(self, job: Job, sms: Sms | None, error: ProviderError | None) -> None:
        now = utcnow()
        with self.sessions.begin() as db:
            order = self._consume_lease(db, job, now)
            if order is None or order.status != OrderStatus.WAITING:
                return
            if error is None and sms and sms.state in {"received", "expired"}:
                if sms.state == "received":
                    assert sms.code is not None
                    order.status = OrderStatus.RECEIVED
                    order.received_at = now
                    order.code_ciphertext = self.cipher.encrypt(sms.code.encode())
                    order.code_visible_until = now + timedelta(seconds=self.settings.code_ttl_seconds)
                else:
                    order.status = OrderStatus.EXPIRED
                order.active_request_key = None
                order.next_poll_at = None
                order.last_error = None
                order.poll_failures = 0
                db.execute(
                    update(SmsOrderAction)
                    .where(
                        SmsOrderAction.order_id == order.id,
                        SmsOrderAction.kind == ActionKind.RELEASE,
                        SmsOrderAction.status == ActionStatus.QUEUED,
                    )
                    .values(status=ActionStatus.CANCELLED, pending_slot=None, result_code="order_state_changed", finished_at=now)
                )
                return
            order.poll_failures = order.poll_failures + 1 if error else 0
            order.last_error = error.code if error else None
            stop = (
                (order.deadline_at and order.deadline_at <= now)
                or order.poll_failures >= 5
                or (error and error.definitive)
            )
            if stop:
                order.status = OrderStatus.PAUSED
                order.next_poll_at = None
                return
            delay = min(self.settings.poll_seconds * 2**order.poll_failures, max(60, self.settings.poll_seconds))
            due = now + timedelta(seconds=delay)
            order.next_poll_at = min(due, order.deadline_at) if order.deadline_at else due

    def run_job(self, job: Job) -> None:
        with self.sessions() as db:
            current_claim = db.scalar(
                select(SmsOrder.id).where(
                    SmsOrder.id == job.order_id, SmsOrder.claim_id == job.claim_id, SmsOrder.lease_until > utcnow()
                )
            )
        if current_claim is None:
            return
        error = None
        number = None
        sms = None
        started = monotonic()
        try:
            if job.kind == ActionKind.TAKE:
                number = self.provider.take(job.target)
            elif job.kind == ActionKind.REUSE:
                number = self.provider.reuse(job.target)
            elif job.kind == ActionKind.RELEASE:
                self.provider.release(job.target)
            else:
                sms = self.provider.sms(job.target)
        except ProviderError as failure:
            error = failure
        if job.kind is None:
            self.finish_poll(job, sms, error)
        else:
            try:
                self.finish_action(job, number, error)
            except IntegrityError:
                self.finish_action(job, None, ProviderError("provider_request_conflict"))
                error = ProviderError("provider_request_conflict")
        if error:
            log.warning(
                "order=%s action=%s elapsed_ms=%d result=%s",
                job.order_id, job.kind or "poll", round((monotonic() - started) * 1000), error.code,
            )

    def heartbeat(self, now: datetime) -> None:
        if monotonic() - self.last_heartbeat < 15:
            return
        with self.sessions() as db:
            oldest = db.scalar(
                select(func.min(SmsOrderAction.created_at)).where(SmsOrderAction.status == ActionStatus.QUEUED)
            )
            reviews = db.scalar(select(func.count()).select_from(SmsOrder).where(SmsOrder.status == OrderStatus.REVIEW))
        log.info(
            "worker_heartbeat oldest_queued_seconds=%d pending_reviews=%d",
            max(0, int((now - oldest).total_seconds())) if oldest else 0, reviews or 0,
        )
        self.last_heartbeat = monotonic()

    def tick(self) -> bool:
        now = utcnow()
        self.recover(now)
        self.heartbeat(now)
        job = self.claim_action(now) or self.claim_poll(now)
        if job is None:
            return False
        self.run_job(job)
        return True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    engine = create_database_engine(settings.database_url)
    provider = create_provider(settings)
    worker = Worker(settings, create_session_factory(engine), provider)
    try:
        while True:
            try:
                worker.tick()
            except SQLAlchemyError as error:
                log.error("worker_database_error category=%s", type(error).__name__)
            sleep(settings.worker_interval)
    except KeyboardInterrupt:
        pass
    finally:
        provider.close()
        engine.dispose()


if __name__ == "__main__":
    main()
