from base64 import urlsafe_b64decode
from hashlib import sha256
from typing import Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SMS_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    database_url: str = Field(repr=False)
    jwt_secret: SecretStr
    code_key: SecretStr
    totp_key: SecretStr | None = None
    app_origin: str = "http://127.0.0.1:5173"
    cookie_secure: bool = True
    admin_username: str = Field(default="admin", min_length=1, max_length=64)
    admin_password: SecretStr | None = None
    jwt_issuer: str = "sky-sms"
    jwt_audience: str = "sky-sms-web"
    access_seconds: int = Field(default=900, ge=5)
    session_seconds: int = Field(default=28800, ge=5)
    provider: Literal["mock", "luban"] = "mock"
    luban_api_key: SecretStr | None = None
    luban_country_parameter: Literal["country", "countryName"] = "country"
    enable_reuse: bool = False
    poll_seconds: int = Field(default=5, ge=1)
    wait_seconds: int = Field(default=180, ge=1)
    code_ttl_seconds: int = Field(default=300, ge=1)
    upstream_timeout: float = Field(default=8, gt=0)
    lease_seconds: int = Field(default=45, ge=1)
    worker_interval: float = Field(default=1, ge=0.1)

    @model_validator(mode="after")
    def validate_deployment(self) -> "Settings":
        origin = urlsplit(self.app_origin)
        if (
            origin.scheme not in {"http", "https"}
            or not origin.hostname
            or origin.username
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("SMS_APP_ORIGIN must be an origin such as https://localhost:8443")
        if not self.cookie_secure and origin.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("An insecure refresh cookie is allowed only on loopback")
        if len(self.jwt_secret.get_secret_value().encode()) < 32:
            raise ValueError("SMS_JWT_SECRET must contain at least 32 bytes")
        try:
            Fernet(self.code_key.get_secret_value().encode())
        except (ValueError, TypeError):
            raise ValueError("SMS_CODE_KEY must be a Fernet key") from None
        totp_key = self.totp_key.get_secret_value() if self.totp_key else ""
        if totp_key:
            try:
                Fernet(totp_key.encode())
            except (ValueError, TypeError):
                raise ValueError("SMS_TOTP_KEY must be a Fernet key") from None
            if (
                urlsafe_b64decode(totp_key) == urlsafe_b64decode(self.code_key.get_secret_value())
                or totp_key == self.jwt_secret.get_secret_value()
            ):
                raise ValueError("SMS_TOTP_KEY must be separate from the other application keys")
        if self.lease_seconds <= self.upstream_timeout:
            raise ValueError("SMS_LEASE_SECONDS must exceed the upstream timeout")
        if self.provider == "luban" and not (
            self.luban_api_key and self.luban_api_key.get_secret_value().strip()
        ):
            raise ValueError("SMS_LUBAN_API_KEY is required in Luban mode")
        return self

    @property
    def totp_key_id(self) -> str | None:
        value = self.totp_key.get_secret_value() if self.totp_key else ""
        return sha256(urlsafe_b64decode(value)).hexdigest()[:32] if value else None
