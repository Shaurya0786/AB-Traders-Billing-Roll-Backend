"""CRM login: scrypt password hashes, session codes checked in the database, and the dependencies routes use.

- A password is stored only as scrypt(password, random salt). Checking compares in constant time.
- A session code is 32 random bytes; the database keeps its SHA-256, never the code.
- A session lasts CRM_SESSION_HOURS (8) from login and does not renew. One open session per person: a new login
  ends the old one.
- Every route checks the session, that the person is active, and (admin routes) the kind, on the server."""
import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select, update

from ..database import session
from .models import AuditLog, StaffSession, StaffUser

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_LEN = 2 ** 14, 8, 1, 64

LOCK_AFTER = 5             # wrong passwords for one login name ...
LOCK_MINUTES = 15          # ... within this many minutes lock it for that long
IP_LOCK_AFTER = 30         # and this many failures from one address lock that address


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def session_hours() -> float:
    return float(os.getenv("CRM_SESSION_HOURS", "8"))


# ---------- passwords ----------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_LEN)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(digest)}"


def check_password(password: str, stored: str) -> bool:
    try:
        name, n, r, p, salt, digest = stored.split("$")
        if name != "scrypt":
            return False
        want = base64.b64decode(digest)
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(want))
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError):
        return False


# checked when the login name does not exist, so a wrong name takes as long as a wrong password
DUMMY_HASH = hash_password(secrets.token_hex(8))


# ---------- sessions ----------

def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def client_ip(request: Request) -> str:
    # behind Vercel's proxy the visitor's address is the first one in X-Forwarded-For
    forwarded = request.headers.get("x-forwarded-for")
    return (forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown"))[:64]


async def end_sessions(user_id, reason: str) -> None:
    """End every open session of a person (new login, logout everywhere, switched off, password changed)."""
    await session.execute(
        update(StaffSession)
        .where(StaffSession.user_id == user_id, StaffSession.ended_at.is_(None))
        .values(ended_at=utcnow(), ended_reason=reason)
    )


async def open_session(user: StaffUser, request: Request) -> tuple[str, datetime]:
    await end_sessions(user.id, "new_login")
    token = secrets.token_urlsafe(32)
    now = utcnow()
    expires = now + timedelta(hours=session_hours())
    session.add(StaffSession(token_hash=token_hash(token), user_id=user.id, created_at=now, expires_at=expires,
                             ip=client_ip(request), device=(request.headers.get("user-agent") or "")[:255]))
    return token, expires


async def audit(user_id, action: str, entity: Optional[str] = None, entity_id=None, **detail) -> None:
    session.add(AuditLog(user_id=user_id, action=action, entity=entity, entity_id=str(entity_id) if entity_id else None,
                         detail=json.dumps(detail, default=str) if detail else None, at=utcnow()))


ENDED = {
    "new_login": "You were logged out because you logged in on another device.",
    "logout": "You are logged out.",
    "deactivated": "Your login has been archived. Ask an admin.",
    "password_reset": "Your password was reset by an admin. Log in with the new password.",
}


def _unauthorised(message: str, reason: str) -> HTTPException:
    # reason lets the page decide what to show; the message is ready to show as it is
    return HTTPException(status_code=401, detail={"message": message, "reason": reason})


class Current:
    """The person behind this request and their session."""
    def __init__(self, user: StaffUser, sess: StaffSession):
        self.user, self.session = user, sess

    @property
    def is_admin(self) -> bool:
        return self.user.kind == "admin"


async def _current(authorization: Optional[str]) -> Current:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorised("Log in to continue.", "no_session")
    token = authorization[7:].strip()
    if not token or len(token) > 200:
        raise _unauthorised("Log in to continue.", "no_session")
    row = (await session.execute(
        select(StaffSession, StaffUser).join(StaffUser, StaffUser.id == StaffSession.user_id)
        .where(StaffSession.token_hash == token_hash(token))
    )).first()
    if not row:
        raise _unauthorised("Log in to continue.", "no_session")
    sess, user = row
    if sess.ended_at is not None:
        raise _unauthorised(ENDED.get(sess.ended_reason or "", "Log in again."), sess.ended_reason or "ended")
    if sess.expires_at <= utcnow():
        raise _unauthorised("Your login has expired after 8 hours. Log in again.", "expired")
    if not user.active:
        raise _unauthorised(ENDED["deactivated"], "deactivated")
    return Current(user, sess)


async def staff(authorization: Optional[str] = Header(default=None)) -> Current:
    """Logged in: every CRM route."""
    return await _current(authorization)


# ---------- permissions: the only place the CRM decides who may do what ----------
# Whether someone is an admin comes from their row in crm_staff, looked up from their login on every request.
# Nothing the browser sends (a field, a header, a changed page) can make someone an admin; the page only hides
# buttons, the server refuses.

def only_admin(current: Current, message: str = "Only an admin can do this.") -> None:
    """403 unless the logged-in person is an admin."""
    if not current.is_admin:
        raise HTTPException(status_code=403, detail={"message": message, "reason": "admin_only"})


def owns(current: Current, owner_id) -> bool:
    """An admin, or the person something belongs to (a lead given to them, a call they started, a sale they sent).
    Staff never see or change what belongs to someone else."""
    return current.is_admin or (owner_id is not None and owner_id == current.user.id)


def own_rows(q, owner_col, current: Current):
    """A list query: admins get every row, anyone else only the rows that belong to them (owner_col is theirs)."""
    return q if current.is_admin else q.where(owner_col == current.user.id)


async def admin(current: Current = Depends(staff)) -> Current:
    """Admin routes."""
    only_admin(current)
    return current
