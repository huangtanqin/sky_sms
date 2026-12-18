from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import logging
import re
from threading import Lock
from time import monotonic, time
from typing import Literal, Protocol
from uuid import uuid4

import httpx

from .config import Settings


@dataclass(frozen=True)
class Country:
    code: str
    name: str
    name_en: str = ""


@dataclass(frozen=True)
class Service:
    service_id: str
    country_code: str
    country_name: str
    name: str
    supplier: str
    cost: Decimal | None


@dataclass(frozen=True)
class ServicePage:
    items: list[Service]
    has_more: bool


@dataclass(frozen=True)
class Number:
    request_id: str
    phone: str


@dataclass(frozen=True)
class Sms:
    state: Literal["waiting", "received", "expired"]
    code: str | None = None


class ProviderError(Exception):
    def __init__(self, code: str, *, definitive: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.definitive = definitive


class Provider(Protocol):
    def countries(self) -> list[Country]: ...
    def services(self, country: str, keyword: str, page: int) -> ServicePage: ...
    def take(self, service_id: str) -> Number: ...
    def sms(self, request_id: str) -> Sms: ...
    def release(self, request_id: str) -> None: ...
    def reuse(self, request_id: str) -> Number: ...
    def close(self) -> None: ...


def provider_id(value: object, max_length: int = 96) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not 1 <= len(value) <= max_length or not value.isprintable():
        raise ProviderError("provider_format")
    return value


def provider_phone(value: object) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or re.fullmatch(r"\+?[0-9 ()-]{5,47}", value) is None:
        raise ProviderError("provider_format")
    if not 5 <= sum(character.isdigit() for character in value) <= 24:
        raise ProviderError("provider_format")
    return value


def label(value: object, max_length: int) -> str:
    if not isinstance(value, str):
        raise ProviderError("provider_format")
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= max_length or not cleaned.isprintable():
        raise ProviderError("provider_format")
    return cleaned


def cost_value(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount < 10**8:
            raise InvalidOperation()
        return amount.quantize(Decimal("0.0001"))
    except InvalidOperation:
        raise ProviderError("provider_format") from None


def redact_http_logs() -> None:
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).disabled = True
        logging.getLogger(name).setLevel(logging.WARNING)


class LubanProvider:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        assert settings.luban_api_key is not None
        redact_http_logs()
        self._key = settings.luban_api_key.get_secret_value()
        self._country_parameter = settings.luban_country_parameter
        self._http = httpx.Client(
            base_url="https://lubansms.com/v2/api/",
            timeout=settings.upstream_timeout,
            follow_redirects=False,
            transport=transport,
        )
        self._cache_lock = Lock()
        self._countries: tuple[float, list[Country]] | None = None
        self._services: dict[tuple[str, str, int], tuple[float, ServicePage]] = {}

    def _call(self, method: str, **params: str | int) -> tuple[int, dict]:
        try:
            response = self._http.get(method, params={"apikey": self._key, **params})
        except httpx.TimeoutException:
            raise ProviderError("provider_timeout") from None
        except httpx.HTTPError:
            raise ProviderError("provider_network") from None
        if response.status_code == 429:
            raise ProviderError("provider_rate_limit")
        if response.status_code >= 500 or response.is_redirect:
            raise ProviderError("provider_http")
        try:
            body = response.json()
            if not isinstance(body, dict) or type(body.get("code")) not in {int, str}:
                raise ValueError()
            code = int(body["code"])
        except (ValueError, TypeError, OverflowError):
            raise ProviderError("provider_format") from None
        if not response.is_success and code == 0:
            raise ProviderError("provider_http")
        return code, body

    def _success(self, code: int, body: dict) -> None:
        if code == 0:
            return
        message = body.get("msg")
        if code in {400, 401, 403} and isinstance(message, str):
            message = message.strip().lower()
            if message in {"不正确的apikey", "invalid apikey", "invalid api key"}:
                raise ProviderError("provider_credentials", definitive=True)
            if message in {"没有可用号码", "暂无号码", "no numbers available"}:
                raise ProviderError("provider_unavailable", definitive=True)
            if message in {"您账户的可用余额不足,立即前往充值?", "余额不足", "insufficient balance"}:
                raise ProviderError("provider_balance", definitive=True)
        raise ProviderError("provider_unconfirmed")

    def countries(self) -> list[Country]:
        with self._cache_lock:
            if self._countries and self._countries[0] > monotonic():
                return self._countries[1]
        code, body = self._call("countries")
        self._success(code, body)
        countries = []
        if not isinstance(body.get("msg"), list):
            raise ProviderError("provider_format")
        for item in body["msg"]:
            if not isinstance(item, dict):
                raise ProviderError("provider_format")
            country_code = item.get("code")
            if not isinstance(country_code, str) or re.fullmatch(r"[A-Za-z]{2}", country_code) is None:
                continue
            name_en = item.get("name_en")
            countries.append(
                Country(
                    country_code.upper(),
                    label(item.get("name_cn") or item.get("name_zh") or name_en, 150),
                    label(name_en, 150) if name_en else "",
                )
            )
        with self._cache_lock:
            self._countries = (monotonic() + 300, countries)
        return countries

    def services(self, country: str, keyword: str, page: int) -> ServicePage:
        cache_key = (country, keyword, page)
        with self._cache_lock:
            cached = self._services.get(cache_key)
            if cached and cached[0] > monotonic():
                return cached[1]
        selected = next((item for item in self.countries() if item.code == country), None)
        if selected is None:
            raise ProviderError("country_unknown", definitive=True)
        params = {
            self._country_parameter: selected.name_en or selected.name,
            "language": "en" if selected.name_en else "zh",
            "page": page,
        }
        if keyword:
            params["service"] = keyword
        code, body = self._call("List", **params)
        self._success(code, body)
        if not isinstance(body.get("msg"), list):
            raise ProviderError("provider_format")
        items = []
        expected_names = {name.casefold() for name in (selected.name, selected.name_en) if name}
        for entry in body["msg"]:
            if not isinstance(entry, dict):
                raise ProviderError("provider_format")
            returned_names = {
                name.strip().casefold()
                for name in (entry.get("country_name_zh"), entry.get("country_name_en"))
                if isinstance(name, str) and name.strip()
            }
            if expected_names.isdisjoint(returned_names):
                raise ProviderError("provider_country_mismatch")
            items.append(
                Service(
                    provider_id(entry.get("service_id"), 64),
                    selected.code,
                    label(entry.get("country_name_zh") or selected.name, 150),
                    label(entry.get("service_name"), 150),
                    label(entry.get("provider"), 100),
                    cost_value(entry.get("cost")),
                )
            )
        result = ServicePage(items, bool(items))
        with self._cache_lock:
            if len(self._services) >= 128:
                self._services.clear()
            self._services[cache_key] = (monotonic() + 30, result)
        return result

    def take(self, service_id: str) -> Number:
        code, body = self._call("getNumber", service_id=service_id)
        self._success(code, body)
        return Number(provider_id(body.get("request_id")), provider_phone(body.get("number")))

    def sms(self, request_id: str) -> Sms:
        code, body = self._call("getSms", request_id=request_id)
        if code == 400 and body.get("msg") == "wrong_status":
            return Sms("expired")
        self._success(code, body)
        if body.get("msg") == "wait":
            return Sms("waiting")
        if body.get("msg") == "success":
            return Sms("received", label(body.get("sms_code"), 64))
        raise ProviderError("provider_format")

    def release(self, request_id: str) -> None:
        code, body = self._call("setStatus", request_id=request_id, status="reject")
        self._success(code, body)
        if body.get("msg") != "success":
            raise ProviderError("provider_unconfirmed")

    def reuse(self, request_id: str) -> Number:
        code, body = self._call("getAgainNmuber", request_id=request_id)
        self._success(code, body)
        return Number(provider_id(body.get("request_id")), provider_phone(body.get("number")))

    def close(self) -> None:
        self._http.close()


MOCK_COUNTRIES = [Country("US", "美国"), Country("GB", "英国"), Country("CA", "加拿大")]
MOCK_SERVICES = [
    Service(f"demo-{region.code}-{slug}", region.code, region.name, name, supplier, Decimal(price))
    for region in MOCK_COUNTRIES
    for slug, name, supplier, price in (
        ("login", "账号登录", "演示通道 A", "0.25"),
        ("register", "注册验证", "演示通道 A", "0.32"),
        ("order", "订单确认", "演示通道 B", "0.45"),
        ("slow", "安全校验", "演示通道 B", "0.48"),
    )
]


class MockProvider:
    def countries(self) -> list[Country]:
        return MOCK_COUNTRIES

    def services(self, country: str, keyword: str, page: int) -> ServicePage:
        items = [item for item in MOCK_SERVICES if item.country_code == country and keyword.casefold() in item.name.casefold()]
        return ServicePage(items if page == 1 else [], False)

    def _number(self, country: str, speed: str, slot: str) -> Number:
        prefix = {"US": "+1 202 555 01", "GB": "+44 7700 9000", "CA": "+1 416 555 01"}[country]
        return Number(f"{country}-{speed}-{slot}-{int(time())}-{uuid4().hex}", prefix + slot)

    def _parts(self, request_id: str) -> tuple[str, str, str, int]:
        matched = re.fullmatch(r"(US|GB|CA)-(normal|slow)-([0-9]{2})-([0-9]{1,12})-[a-f0-9]{32}", request_id)
        if matched is None:
            raise ProviderError("provider_format")
        country, speed, slot, issued = matched.groups()
        return country, speed, slot, int(issued)

    def take(self, service_id: str) -> Number:
        service = next((item for item in MOCK_SERVICES if item.service_id == service_id), None)
        if service is None:
            raise ProviderError("provider_unavailable", definitive=True)
        return self._number(service.country_code, "slow" if service_id.endswith("-slow") else "normal", str(uuid4().int % 100).zfill(2))

    def sms(self, request_id: str) -> Sms:
        _, speed, _, issued = self._parts(request_id)
        age = time() - issued
        if age > 90:
            return Sms("expired")
        if age >= (45 if speed == "slow" else 8):
            return Sms("received", "024681")
        return Sms("waiting")

    def release(self, request_id: str) -> None:
        self._parts(request_id)

    def reuse(self, request_id: str) -> Number:
        country, speed, slot, _ = self._parts(request_id)
        return self._number(country, speed, slot)

    def close(self) -> None:
        pass


def create_provider(settings: Settings) -> Provider:
    return LubanProvider(settings) if settings.provider == "luban" else MockProvider()
