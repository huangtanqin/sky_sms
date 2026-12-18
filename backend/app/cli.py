import argparse
from datetime import timedelta
from getpass import getpass
import logging
import sys

import qrcode
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import mfa
from .auth import PASSWORD_HASH
from .config import Settings
from .db import create_database_engine, create_session_factory, utcnow
from .models import AdminTotp, AdminUser


log = logging.getLogger(__name__)


def init_admin(settings: Settings, db: Session) -> bool:
    existing = db.scalar(select(AdminUser).limit(1))
    if existing is not None:
        if existing.username != settings.admin_username:
            raise ValueError("SMS_ADMIN_USERNAME must match the initialized administrator")
        return False
    password = settings.admin_password.get_secret_value() if settings.admin_password else ""
    if not 12 <= len(password) <= 512:
        raise ValueError("Set SMS_ADMIN_PASSWORD to a password of 12–512 characters to initialize the administrator")
    db.add(AdminUser(username=settings.admin_username, password_hash=PASSWORD_HASH.hash(password)))
    db.commit()
    return True


def enroll_totp(settings: Settings, db: Session, *, reset: bool) -> None:
    cipher = mfa.totp_cipher(settings)
    key_id = settings.totp_key_id
    if cipher is None or key_id is None:
        raise ValueError("Set SMS_TOTP_KEY before enrolling the administrator")
    user = db.scalar(select(AdminUser).where(
        AdminUser.username == settings.admin_username, AdminUser.enabled.is_(True),
    ))
    if user is None:
        raise ValueError("Initialize the enabled administrator before enrollment")
    admin_id, username = user.id, user.username
    factor = db.get(AdminTotp, admin_id)
    version = factor.version if factor else None
    if factor is not None and not reset:
        if factor.key_id != key_id:
            raise ValueError("The current binding uses a different encryption key. Use reset-totp to re-enroll.")
        print("The administrator already has a TOTP binding.")
        return
    if factor is None and reset:
        raise ValueError("Use enroll-totp to create the first binding")
    db.rollback()

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("Open an interactive terminal on the deployment host to enroll TOTP")
    if reset:
        print("Completing this reset replaces the authenticator and invalidates all sessions and recovery codes.")
        if input(f"Type the administrator username ({username}) to continue: ").strip() != username:
            print("Reset cancelled.")
            return

    secret = mfa.generate_secret()
    qr = qrcode.QRCode()
    qr.add_data(mfa.provisioning_uri(secret, username))
    print(f"Scan this QR code with Google Authenticator. Account: Skyai SMS / {username}")
    if sys.stdout.encoding and b"?" not in "█▀▄".encode(sys.stdout.encoding, errors="replace"):
        qr.print_ascii(invert=True)
    print(f"Manual setup key (time-based): {secret}")
    expires = utcnow() + timedelta(seconds=mfa.ENROLLMENT_SECONDS)
    for _ in range(mfa.MAX_CODE_ATTEMPTS):
        code = getpass("Enter the 6-digit code from the new authenticator: ").strip()
        now = utcnow()
        if now >= expires:
            raise ValueError("TOTP enrollment expired. Start enrollment again.")
        step = mfa.find_totp_step(secret, code, now)
        if step is not None:
            break
        print("The code did not match. Check the time on the phone and try again.")
    else:
        raise ValueError("TOTP enrollment expired after too many failed attempts")

    if mfa.lock_admin(db, admin_id) is None:
        raise ValueError("Administrator is no longer enabled")
    current = db.get(AdminTotp, admin_id, populate_existing=True)
    if (current.version if current else None) != version:
        raise ValueError("The TOTP binding changed during enrollment. Start enrollment again.")
    codes = mfa.replace_totp(db, admin_id, key_id, cipher.encrypt(secret.encode("ascii")), step, now)
    db.commit()
    log.info("totp_%s_sessions_revoked admin=%s", "reset" if reset else "enrolled", admin_id)
    print("TOTP enabled. Save these one-time recovery codes offline. They are shown only now.")
    for code in codes:
        print(code)
    print("Use the next code displayed by Google Authenticator for your first login.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init-admin", "enroll-totp", "reset-totp"])
    args = parser.parse_args()

    settings = Settings()
    engine = create_database_engine(settings.database_url)
    try:
        with create_session_factory(engine)() as db:
            if args.command == "init-admin":
                created = init_admin(settings, db)
                print("Administrator created." if created else "Administrator already initialized.")
            else:
                logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
                enroll_totp(settings, db, reset=args.command == "reset-totp")
    except (ValueError, EOFError) as error:
        raise SystemExit(str(error)) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
