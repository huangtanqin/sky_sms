from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
import os
from threading import Barrier
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
import pyotp
import pytest
from sqlalchemy import delete, func, select

from app import login as login_routes, mfa
from app.auth import COOKIE_NAME, hash_refresh, issue_access
from app.cli import init_admin
from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import AdminTotp, AdminUser, AuthChallenge, AuthSession, Base, RecoveryCode, SmsOrder, SmsOrderAction
from app.provider import LubanProvider, MockProvider, Number, ProviderError, Sms
from app.worker import Worker
from starlette.responses import Response


ORIGIN = "https://workbench.test"
PASSWORD = "local-test-password"
TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
ORIGIN_HEADER = {"Origin": ORIGIN}
SELECTION = {"service_id": "demo-US-login", "country": "US"}
NUMBER = Number("00001234", "+1 202 555 0147")


class FakeProvider(MockProvider):
    def __init__(self):
        self.takes = 0
        self.reads = 0
        self.releases = 0
        self.reuses = 0
        self.lose_write_response = False
        self.sms_result = Sms("received", "024681")

    def take(self, service_id):
        self.takes += 1
        if self.lose_write_response:
            raise ProviderError("provider_timeout")
        return NUMBER

    def sms(self, request_id):
        assert request_id == NUMBER.request_id
        self.reads += 1
        return self.sms_result

    def release(self, request_id):
        assert request_id == NUMBER.request_id
        self.releases += 1
        if self.lose_write_response:
            raise ProviderError("provider_timeout")

    def reuse(self, request_id):
        assert request_id == NUMBER.request_id
        self.reuses += 1
        return NUMBER


@pytest.fixture
def system(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("SMS_"):
            monkeypatch.delenv(name)
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{(tmp_path / 'smoke.sqlite3').as_posix()}",
        app_origin=ORIGIN,
        provider="mock",
        cookie_secure=True,
        jwt_secret="integration-test-key-" + uuid4().hex,
        code_key=Fernet.generate_key().decode(),
        totp_key=Fernet.generate_key().decode(),
        admin_password=PASSWORD,
        enable_reuse=True,
    )
    provider = FakeProvider()
    app = create_app(settings, provider)
    sessions = app.state.sessions
    Base.metadata.create_all(sessions.kw["bind"])
    app.state.test_time = utcnow() - timedelta(minutes=12)
    monkeypatch.setattr(login_routes, "utcnow", lambda: app.state.test_time)
    with sessions() as db:
        assert init_admin(settings, db)
        assert not init_admin(settings, db)
        admin = db.scalar(select(AdminUser))
        app.state.recovery_codes = mfa.replace_totp(
            db, admin.id, settings.totp_key_id, app.state.totp_cipher.encrypt(TOTP_SECRET.encode()),
            -1, app.state.test_time,
        )
        db.commit()
    with TestClient(app, base_url=ORIGIN) as client:
        worker = Worker(settings, sessions, provider)
        yield client, worker, sessions, provider


def start_login(client):
    response = client.post("/api/login", headers=ORIGIN_HEADER, json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "otp_required"
    return response


def current_otp(client, secret=TOTP_SECRET):
    return pyotp.TOTP(secret).at(client.app.state.test_time.replace(tzinfo=UTC))


def sign_in(client, secret=TOTP_SECRET):
    start_login(client)
    response = client.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": current_otp(client, secret)})
    assert response.status_code == 200, response.text
    return response


def bearer(response):
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def submit(client, headers, key=None, selection=None):
    result = client.post(
        "/api/orders",
        json=SELECTION if selection is None else selection,
        headers={**headers, "Idempotency-Key": key or str(uuid4())},
    )
    assert result.status_code == 202, result.text
    return result.json()


def get_order(client, headers, order_id):
    response = client.get(f"/api/orders/{order_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def make_poll_due(sessions, order_id):
    with sessions.begin() as db:
        db.get(SmsOrder, order_id).next_poll_at = utcnow() - timedelta(seconds=1)


def release(client, headers, order_id):
    result = client.post(
        f"/api/orders/{order_id}/release",
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert result.status_code == 202, result.text
    return result.json()


def test_login_origin_rotation_and_revocation(system):
    client, _, _, _ = system
    assert client.get("/api/orders").status_code == 401
    login_data = {"username": "admin", "password": PASSWORD}
    assert client.post("/api/login", json=login_data).status_code == 403
    response = sign_in(client)
    cookie = next(header for header in response.headers.get_list("set-cookie") if header.startswith(COOKIE_NAME))
    for attribute in ("HttpOnly", "Secure", "SameSite=lax"):
        assert attribute in cookie
    assert response.headers["Cache-Control"] == "no-store"
    original_headers = bearer(response)
    original_refresh = client.cookies.get(COOKIE_NAME)
    assert client.get("/api/session", headers=original_headers).status_code == 200

    renewed = client.post("/api/refresh", headers=ORIGIN_HEADER)
    assert renewed.status_code == 200
    assert client.cookies.get(COOKIE_NAME) != original_refresh
    stale = {"Origin": ORIGIN, "Cookie": f"{COOKIE_NAME}={original_refresh}"}
    assert client.post("/api/refresh", headers=stale).status_code == 401
    assert client.post("/api/logout", headers={**ORIGIN_HEADER, **bearer(renewed)}).status_code == 204
    assert client.get("/api/session", headers=original_headers).status_code == 401
    assert client.get("/api/session", headers=bearer(renewed)).status_code == 401


def test_concurrent_refresh_allows_one_rotation(system):
    client, _, _, _ = system
    sign_in(client)
    credential = client.cookies.get(COOKIE_NAME)
    headers = {"Origin": ORIGIN, "Cookie": f"{COOKIE_NAME}={credential}"}
    barrier = Barrier(2)

    def refresh_once():
        concurrent = TestClient(client.app, base_url=ORIGIN)
        try:
            barrier.wait(timeout=5)
            return concurrent.post("/api/refresh", headers=headers).status_code
        finally:
            concurrent.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _item: refresh_once(), range(2)))
    assert sorted(results) == [200, 401]


def test_password_challenge_and_legacy_session_cannot_access_workbench(system):
    client, _, sessions, _ = system
    settings = client.app.state.settings
    old_refresh = "e" * 43
    now = utcnow()
    with sessions.begin() as db:
        user = db.scalar(select(AdminUser))
        previous = AuthSession(
            admin_id=user.id, refresh_hash=hash_refresh(old_refresh), expires_at=now + timedelta(hours=1),
        )
        db.add(previous)
        db.flush()
        old_jwt = issue_access(Response(), settings, user, previous, old_refresh, now).access_token
    assert client.get("/api/orders", headers={"Authorization": f"Bearer {old_jwt}"}).status_code == 401
    assert client.post("/api/refresh", headers={
        **ORIGIN_HEADER, "Cookie": f"{COOKIE_NAME}={old_refresh}",
    }).status_code == 401

    challenge = start_login(client)
    assert set(challenge.json()) == {"state", "expires_at"}
    cookie = challenge.headers["set-cookie"]
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/api/login"):
        assert attribute in cookie
    assert client.cookies.get(COOKIE_NAME) is None
    assert client.get("/api/orders").status_code == 401
    assert client.post("/api/refresh", headers=ORIGIN_HEADER).status_code == 401
    assert client.get("/api/login/enrollment/qr").status_code == 401
    assert client.post("/api/login/otp", headers=ORIGIN_HEADER, json={
        "method": "sms", "code": current_otp(client),
    }).status_code == 422


def test_unbound_administrator_requires_host_enrollment(system):
    client, _, sessions, _ = system
    with sessions.begin() as db:
        db.execute(delete(AdminTotp))
    login_data = {"username": "admin", "password": PASSWORD}
    denied = client.post("/api/login", headers=ORIGIN_HEADER, json=login_data)
    assert denied.status_code == 403
    assert denied.json() == {"detail": "mfa_setup_required"}
    assert client.cookies.get(login_routes.COOKIE) is None


def test_expired_challenge_and_attempt_limit_across_password_logins(system):
    client, _, _, _ = system
    start_login(client)
    client.app.state.test_time += timedelta(seconds=mfa.LOGIN_SECONDS + 1)
    expired = client.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": current_otp(client)})
    assert expired.json() == {"detail": "login_challenge_expired"}

    wrong = next(
        candidate for candidate in (f"{number:06d}" for number in range(10))
        if mfa.find_totp_step(TOTP_SECRET, candidate, client.app.state.test_time) is None
    )
    for _ in range(2):
        start_login(client)
        for _ in range(mfa.MAX_CODE_ATTEMPTS - 1):
            invalid = client.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": wrong})
            assert invalid.status_code == 401
            assert invalid.json()["detail"] == "otp_invalid"
        exhausted = client.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": wrong})
        assert exhausted.status_code == 429
        assert exhausted.json()["detail"] == "mfa_attempts_exhausted"
    start_login(client)
    limited = client.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": current_otp(client)})
    assert limited.status_code == 429
    assert limited.json()["detail"] == "auth_rate_limited"
    assert int(limited.headers["Retry-After"]) > 0


def test_concurrent_totp_from_distinct_challenges_succeeds_once(system):
    client, _, sessions, _ = system
    barrier = Barrier(2)

    def attempt():
        with TestClient(client.app, base_url=ORIGIN) as separate:
            start_login(separate)
            barrier.wait(timeout=10)
            return separate.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": current_otp(separate)})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: attempt(), range(2)))
    assert sorted(result.status_code for result in results) == [200, 401]
    denied = next(result for result in results if result.status_code == 401)
    assert denied.json()["detail"] == "otp_replayed"
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(AuthSession)) == 1


@pytest.mark.parametrize("use_recovery", [True, False])
def test_enrollment_replaces_credentials_and_revokes_sessions(system, use_recovery):
    client, _, sessions, _ = system
    original = sign_in(client)
    original_refresh = client.cookies.get(COOKIE_NAME)
    client.app.state.test_time += timedelta(seconds=mfa.TOTP_PERIOD)
    recovery_code = client.app.state.recovery_codes[0]
    with sessions() as db:
        admin_id = db.scalar(select(AdminUser.id))

    with TestClient(client.app, base_url=ORIGIN) as replacement:
        start_login(replacement)
        if use_recovery:
            begin = replacement.post("/api/login/recovery", headers=ORIGIN_HEADER, json={
                "recovery_code": recovery_code,
            })
            with sessions() as db:
                used = db.get(RecoveryCode, (admin_id, mfa.recovery_digest(recovery_code)))
                assert used.used_at is not None
            with TestClient(client.app, base_url=ORIGIN) as other:
                start_login(other)
                reuse = other.post("/api/login/recovery", headers=ORIGIN_HEADER, json={
                    "recovery_code": recovery_code,
                })
                assert reuse.json()["detail"] == "recovery_code_invalid"
        else:
            begin = replacement.post("/api/login/rebind", headers=ORIGIN_HEADER, json={
                "code": current_otp(replacement),
            })
        assert begin.status_code == 200, begin.text
        assert begin.json()["state"] == "enrollment_required"
        assert replacement.get("/api/orders").status_code == 401
        assert replacement.post("/api/refresh", headers=ORIGIN_HEADER).status_code == 401
        qr = replacement.get("/api/login/enrollment/qr")
        assert qr.status_code == 200
        assert qr.headers["content-type"] == "image/svg+xml"
        assert qr.headers["cache-control"] == "no-store"
        token_hash = mfa.digest(replacement.cookies.get(login_routes.COOKIE))
        with sessions() as db:
            enrollment = db.get(AuthChallenge, token_hash)
            new_secret = client.app.state.totp_cipher.decrypt(enrollment.pending_secret).decode()
        assert new_secret != TOTP_SECRET
        new_code = current_otp(replacement, new_secret)
        wrong_purpose = replacement.post("/api/login/otp", headers=ORIGIN_HEADER, json={"code": new_code})
        assert wrong_purpose.status_code == 401
        finished = replacement.post("/api/login/enrollment/confirm", headers=ORIGIN_HEADER, json={
            "code": new_code,
        })
        assert finished.status_code == 200, finished.text
        assert len(set(finished.json()["recovery_codes"])) == 8
        assert replacement.get("/api/login/enrollment/qr").status_code == 401
        assert replacement.cookies.get(COOKIE_NAME) is None

    assert client.get("/api/orders", headers=bearer(original)).status_code == 401
    assert client.post("/api/refresh", headers={
        **ORIGIN_HEADER, "Cookie": f"{COOKIE_NAME}={original_refresh}",
    }).status_code == 401
    with sessions() as db:
        assert db.get(RecoveryCode, (admin_id, mfa.recovery_digest(recovery_code))) is None
    client.app.state.test_time += timedelta(seconds=mfa.TOTP_PERIOD)
    assert client.get("/api/session", headers=bearer(sign_in(client, new_secret))).status_code == 200


def test_duplicate_intent_poll_and_code_expiry(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    key = str(uuid4())
    receipt = submit(client, headers, key)
    order_id = receipt["order_id"]
    assert submit(client, headers, key) == receipt
    response = client.post(
        "/api/orders",
        headers={**headers, "Idempotency-Key": key},
        json={**SELECTION, "service_id": "demo-US-register"},
    )
    assert response.status_code == 409
    assert get_order(client, headers, order_id)["status"] == "queued"
    assert worker.tick()
    waiting = get_order(client, headers, order_id)
    assert waiting["phone"] == NUMBER.phone
    assert waiting["request_id"] == "00001234"
    assert waiting["status"] == "waiting"
    assert provider.takes == 1

    provider.sms_result = Sms("waiting")
    make_poll_due(sessions, order_id)
    assert worker.tick()
    assert get_order(client, headers, order_id)["status"] == "waiting"
    provider.sms_result = Sms("received", "024681")
    make_poll_due(sessions, order_id)
    assert worker.tick()
    result = get_order(client, headers, order_id)
    assert result["status"] == "received"
    assert result["code"] == "024681"
    listed = client.get("/api/orders", headers=headers).json()
    assert listed["total"] == 1 and listed["items"][0]["masked_phone"] == "•••• 0147"
    assert "code" not in listed["items"][0] and "phone" not in listed["items"][0]

    with sessions.begin() as db:
        order = db.get(SmsOrder, order_id)
        assert b"024681" != order.code_ciphertext
        order.code_visible_until = utcnow() - timedelta(seconds=1)
    assert get_order(client, headers, order_id)["code"] is None
    worker.tick()
    with sessions() as db:
        assert db.get(SmsOrder, order_id).code_ciphertext is None


def test_lost_allocation_response_requires_evidence(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    provider.lose_write_response = True
    key = str(uuid4())
    order_id = submit(client, headers, key)["order_id"]
    assert worker.tick()
    unknown = get_order(client, headers, order_id)
    assert unknown["status"] == "review"
    assert unknown["last_action"]["result_code"] == "provider_timeout"
    assert not worker.tick() and provider.takes == 1
    assert submit(client, headers, key)["order_id"] == order_id

    response = client.post(
        f"/api/orders/{order_id}/reconcile",
        headers=headers,
        json={
            "action_id": unknown["last_action"]["id"],
            "decision": "allocated",
            "phone": NUMBER.phone,
            "request_id": NUMBER.request_id,
            "reference": "供应商演示订单 1234",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "waiting"
    make_poll_due(sessions, order_id)
    assert worker.tick()
    assert get_order(client, headers, order_id)["status"] == "received"
    assert provider.takes == 1


def test_interrupted_write_is_never_dispatched_again(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    order_id = submit(client, headers)["order_id"]
    old_job = worker.claim_action(utcnow())
    assert old_job and old_job.order_id == order_id
    provider.take(SELECTION["service_id"])
    with sessions.begin() as db:
        db.get(SmsOrder, order_id).lease_until = utcnow() - timedelta(seconds=1)

    restarted = Worker(worker.settings, sessions, provider)
    assert not restarted.tick()
    assert get_order(client, headers, order_id)["status"] == "review"
    worker.run_job(old_job)
    assert provider.takes == 1


def test_restarted_worker_reclaims_an_expired_poll(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    order_id = submit(client, headers)["order_id"]
    assert worker.tick()
    make_poll_due(sessions, order_id)
    original_poll = worker.claim_poll(utcnow())
    assert original_poll is not None
    with sessions.begin() as db:
        db.get(SmsOrder, order_id).lease_until = utcnow() - timedelta(seconds=1)

    restarted = Worker(worker.settings, sessions, provider)
    assert restarted.tick()
    assert get_order(client, headers, order_id)["code"] == "024681"
    worker.run_job(original_poll)
    assert provider.reads == 1


def test_release_waits_for_current_poll_and_is_cancelled_if_code_arrives(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    order_id = submit(client, headers)["order_id"]
    worker.tick()
    make_poll_due(sessions, order_id)
    lookup = worker.claim_poll(utcnow())
    assert lookup is not None
    release(client, headers, order_id)
    assert not worker.tick()
    worker.run_job(lookup)
    assert not worker.tick()
    received = get_order(client, headers, order_id)
    assert received["status"] == "received"
    assert received["last_action"]["status"] == "cancelled"
    assert provider.releases == 0


def test_local_deadline_keeps_number_releasable(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    order_id = submit(client, headers)["order_id"]
    worker.tick()
    with sessions.begin() as db:
        order = db.get(SmsOrder, order_id)
        order.next_poll_at = order.deadline_at = utcnow() - timedelta(seconds=1)
    assert not worker.tick()
    paused = get_order(client, headers, order_id)
    assert paused["status"] == "paused" and paused["can_release"]
    release(client, headers, order_id)
    assert worker.tick()
    assert get_order(client, headers, order_id)["status"] == "released"
    assert provider.reads == 0 and provider.releases == 1


def test_reuse_creates_new_order_and_reserves_source_number(system):
    client, worker, sessions, provider = system
    headers = bearer(sign_in(client))
    source = submit(client, headers)["order_id"]
    worker.tick()
    make_poll_due(sessions, source)
    worker.tick()
    path = f"/api/orders/{source}/reuse"
    action_headers = {**headers, "Idempotency-Key": str(uuid4())}
    result = client.post(path, headers=action_headers)
    assert result.status_code == 202, result.text
    duplicate = client.post(path, headers=action_headers)
    assert duplicate.json() == result.json()
    competing = client.post(path, headers={**headers, "Idempotency-Key": str(uuid4())})
    assert competing.status_code == 409
    worker.tick()
    reused = get_order(client, headers, result.json()["order_id"])
    assert reused["parent_id"] == source and reused["status"] == "waiting"
    assert reused["request_id"] == NUMBER.request_id and provider.reuses == 1
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(SmsOrderAction)) == 2


def test_luban_adapter_uses_documented_paths_and_keeps_errors_safe(system):
    _, worker, _, _ = system
    settings = worker.settings.model_copy(update={
        "provider": "luban",
        "luban_api_key": SecretStr("local-fake-key"),
        "luban_country_parameter": "countryName",
    })
    upstream = {
        "countries": {"code": 0, "msg": [{"name_en": "USA", "code": "US"}]},
        "List": {"code": 0, "msg": [{"service_id": "021", "service_name": "演示", "provider": "本地", "cost": 0.25, "country_name_zh": "美国", "country_name_en": "USA"}]},
        "getNumber": {"code": 0, "number": NUMBER.phone, "request_id": NUMBER.request_id},
        "getSms": {"code": 400, "msg": "wrong_status"},
        "setStatus": {"code": 0, "msg": "success"},
        "getAgainNmuber": {"code": 0, "number": NUMBER.phone, "request_id": "00005678"},
    }

    def answer(request):
        assert request.url.host == "lubansms.com"
        assert request.url.params["apikey"] == "local-fake-key"
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "List":
            assert request.url.params["countryName"] == "USA"
            assert request.url.params["language"] == "en"
        if method == "setStatus":
            assert request.url.params["status"] == "reject"
        return httpx.Response(200, json=upstream[method])

    provider = LubanProvider(settings, transport=httpx.MockTransport(answer))
    try:
        assert provider.services("US", "", 1).items[0].service_id == "021"
        allocation = provider.take("021")
        assert allocation == NUMBER
        assert provider.sms(allocation.request_id).state == "expired"
        provider.release(allocation.request_id)
        assert provider.reuse(allocation.request_id).request_id == "00005678"
        upstream["getNumber"] = {"code": 400, "msg": "local-fake-key must not leak"}
        with pytest.raises(ProviderError, match="provider_unconfirmed") as problem:
            provider.take("021")
        assert "local-fake-key" not in str(problem.value)
        upstream["List"]["msg"][0]["country_name_zh"] = "英国"
        upstream["List"]["msg"][0]["country_name_en"] = "England"
        with pytest.raises(ProviderError, match="provider_country_mismatch"):
            provider.services("US", "different-filter", 1)
    finally:
        provider.close()
