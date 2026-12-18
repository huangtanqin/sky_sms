from contextlib import asynccontextmanager
import logging

from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import auth, login, orders
from .config import Settings
from .db import create_database_engine, create_session_factory, get_db
from .mfa import totp_cipher
from .provider import Provider, create_provider


log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, provider: Provider | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = create_database_engine(settings.database_url)
    gateway = provider if provider is not None else create_provider(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            gateway.close()
            engine.dispose()

    app = FastAPI(title="Skyai SMS", lifespan=lifespan)
    app.state.settings = settings
    app.state.sessions = create_session_factory(engine)
    app.state.provider = gateway
    app.state.cipher = Fernet(settings.code_key.get_secret_value().encode())
    app.state.totp_cipher = totp_cipher(settings)
    app.include_router(auth.router)
    app.include_router(login.router)
    app.include_router(orders.router)

    @app.middleware("http")
    async def protect_responses(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error: RequestValidationError):
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.exception_handler(SQLAlchemyError)
    async def unavailable_database(_request, error: SQLAlchemyError):
        log.error("database_error category=%s", type(error).__name__)
        return JSONResponse({"detail": "database_unavailable"}, status_code=503)

    @app.get("/api/health", include_in_schema=False)
    def health(db=Depends(get_db)):
        db.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app
