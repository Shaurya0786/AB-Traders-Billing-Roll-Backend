"""CRM step 1: the first admin (one-time setup), login and logout, and the admins' staff list.
Passwords are set only by an admin (staff cannot change them), so the admins always know them. A person is archived
(active = false) at any time: their session ends at once and they cannot log in, but their records stay."""
import hmac
import os
from datetime import timedelta
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import delete, func, select

from ..database import session
from . import auth
from .auth import Current, audit, client_ip, utcnow
from .models import LoginAttempt, StaffUser

router = APIRouter(prefix="/crm", tags=["crm"])

LOGIN_PATTERN = r"^[a-z0-9][a-z0-9._-]{2,31}$"


def _err(status: int, message: str, reason: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"message": message, "reason": reason})


class Password(BaseModel):
    password: str = Field(..., min_length=8, max_length=128)


class SetupIn(Password):
    setup_code: str = Field(..., min_length=1, max_length=200)
    name: str = Field(..., min_length=1, max_length=100)
    login: str = Field(..., pattern=LOGIN_PATTERN)

    @field_validator("login", mode="before")
    @classmethod
    def lower(cls, v):
        return v.strip().lower() if isinstance(v, str) else v


class LoginIn(BaseModel):
    login: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class StaffIn(Password):  # password: set by an admin and given to the person
    name: str = Field(..., min_length=1, max_length=100)
    login: str = Field(..., pattern=LOGIN_PATTERN)
    kind: Literal["admin", "office", "field"]
    email: Optional[EmailStr] = None

    @field_validator("login", mode="before")
    @classmethod
    def lower(cls, v):
        return v.strip().lower() if isinstance(v, str) else v


class StaffPatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    email: Optional[EmailStr] = None
    clear_email: bool = False
    kind: Optional[Literal["admin", "office", "field"]] = None
    active: Optional[bool] = None
    takes_enquiries: Optional[bool] = None   # new website enquiries go to these people in turn
    move_leads_to: Optional[UUID] = None   # when archiving: who gets their leads (none: unassigned, for an admin)


def person(u: StaffUser) -> dict:
    return {"id": str(u.id), "name": u.name, "login": u.login, "kind": u.kind, "active": u.active, "email": u.email,
            "takes_enquiries": bool(u.takes_enquiries)}


def signed_in(user: StaffUser, token: str, expires) -> dict:
    return {"token": token, "expires_at": expires.isoformat() + "Z", "user": person(user)}


async def _admin_count(exclude: Optional[UUID] = None) -> int:
    q = select(func.count()).select_from(StaffUser).where(StaffUser.kind == "admin", StaffUser.active.is_(True))
    if exclude:
        q = q.where(StaffUser.id != exclude)
    return (await session.execute(q)).scalar_one()


# ---------- first admin ----------

@router.get("/setup")
async def setup_status():
    """Whether the one-time setup is still open: CRM_SETUP_CODE is set and there is no admin yet."""
    return {"open": bool(os.getenv("CRM_SETUP_CODE")) and await _admin_count() == 0}


@router.post("/setup")
async def setup(body: SetupIn, request: Request):
    """Create the first admin. Needs CRM_SETUP_CODE (set in Vercel, deleted after) and works only while no admin
    exists."""
    code = os.getenv("CRM_SETUP_CODE")
    if not code or await _admin_count() > 0:
        raise _err(403, "Setup is closed.", "setup_closed")
    ip = client_ip(request)
    if await _failures(ip=ip) >= auth.IP_LOCK_AFTER:
        raise _err(429, f"Too many tries. Wait {auth.LOCK_MINUTES} minutes.", "locked")
    if not hmac.compare_digest(body.setup_code.encode("utf-8"), code.encode("utf-8")):
        session.add(LoginAttempt(login="(setup)", ip=ip, ok=False, at=utcnow()))
        await session.commit()
        raise _err(401, "Wrong setup code.", "wrong_code")
    now = utcnow()
    user = StaffUser(name=body.name.strip(), login=body.login, password_hash=auth.hash_password(body.password),
                     kind="admin", active=True, created_at=now, updated_at=now)
    session.add(user)
    await session.flush()
    token, expires = await auth.open_session(user, request)
    await audit(user.id, "setup_admin", "staff", user.id)
    await session.commit()
    return signed_in(user, token, expires)


# ---------- login ----------

async def _failures(login: Optional[str] = None, ip: Optional[str] = None) -> int:
    since = utcnow() - timedelta(minutes=auth.LOCK_MINUTES)
    q = select(func.count()).select_from(LoginAttempt).where(LoginAttempt.ok.is_(False), LoginAttempt.at > since)
    q = q.where(LoginAttempt.login == login) if login is not None else q.where(LoginAttempt.ip == ip)
    return (await session.execute(q)).scalar_one()


@router.post("/auth/login")
async def login(body: LoginIn, request: Request):
    name, ip = body.login.strip().lower()[:64], client_ip(request)
    if await _failures(login=name) >= auth.LOCK_AFTER or await _failures(ip=ip) >= auth.IP_LOCK_AFTER:
        raise _err(429, f"Too many wrong passwords. Wait {auth.LOCK_MINUTES} minutes, or ask an admin to reset it.", "locked")
    user = (await session.execute(select(StaffUser).where(StaffUser.login == name))).scalar_one_or_none()
    ok = auth.check_password(body.password, user.password_hash if user else auth.DUMMY_HASH) and user is not None
    if ok and not user.active:
        raise _err(403, auth.ENDED["deactivated"], "deactivated")
    session.add(LoginAttempt(login=name, ip=ip, ok=ok, at=utcnow()))
    if not ok:
        await session.commit()
        raise _err(401, "Wrong login name or password.", "wrong_password")
    token, expires = await auth.open_session(user, request)  # ends any other open session: one login at a time
    await audit(user.id, "login", ip=ip)
    await session.commit()
    return signed_in(user, token, expires)


@router.post("/auth/logout")
async def logout(current: Current = Depends(auth.staff)):
    await auth.end_sessions(current.user.id, "logout")
    await audit(current.user.id, "logout")
    await session.commit()
    return {"ok": True}


@router.get("/me")
async def me(current: Current = Depends(auth.staff)):
    return {"user": person(current.user), "expires_at": current.session.expires_at.isoformat() + "Z"}


# ---------- the admins' staff list ----------

@router.get("/staff")
async def list_staff(current: Current = Depends(auth.admin)):
    rows = (await session.execute(select(StaffUser).order_by(StaffUser.active.desc(), StaffUser.name))).scalars().all()
    return {"staff": [person(u) for u in rows]}


@router.post("/staff", status_code=201)
async def add_staff(body: StaffIn, current: Current = Depends(auth.admin)):
    if (await session.execute(select(StaffUser.id).where(StaffUser.login == body.login))).first():
        raise _err(409, "That login name is taken. Pick another.", "login_taken")
    now = utcnow()
    user = StaffUser(name=body.name.strip(), login=body.login, password_hash=auth.hash_password(body.password),
                     kind=body.kind, active=True, created_at=now, updated_at=now,
                     email=str(body.email).lower() if body.email else None)
    session.add(user)
    await session.flush()
    await audit(current.user.id, "staff_added", "staff", user.id, login=user.login, kind=user.kind)
    await session.commit()
    return {"user": person(user)}


async def _staff_or_404(staff_id: UUID) -> StaffUser:
    user = await session.get(StaffUser, staff_id)
    if not user:
        raise _err(404, "No such person.", "not_found")
    return user


@router.patch("/staff/{staff_id}")
async def edit_staff(staff_id: UUID, body: StaffPatch, current: Current = Depends(auth.admin)):
    user = await _staff_or_404(staff_id)
    losing_admin = (body.kind and body.kind != "admin" and user.kind == "admin") or (body.active is False and user.kind == "admin")
    if losing_admin and await _admin_count(exclude=user.id) == 0:
        raise _err(409, "There must always be at least one active admin.", "last_admin")
    if user.id == current.user.id and body.active is False:
        raise _err(409, "You cannot switch off your own login.", "self")
    target = None
    if body.move_leads_to is not None:
        target = await session.get(StaffUser, body.move_leads_to)
        if not target or not target.active or target.id == user.id:
            raise _err(422, "Pick another active person to take the leads.", "bad_person")
    changes = body.model_dump(exclude_none=True, exclude={"move_leads_to", "clear_email"})
    if "email" in changes:
        changes["email"] = str(changes["email"]).lower()
    if body.clear_email:
        user.email = None
    for k, v in changes.items():
        setattr(user, k, v.strip() if isinstance(v, str) and k == "name" else v)
    user.updated_at = utcnow()
    moved = 0
    if body.active is False:
        await auth.end_sessions(user.id, "deactivated")
        from .leads import move_leads
        moved = await move_leads(user.id, target.id if target else None)
    await audit(current.user.id, "staff_changed", "staff", user.id, **changes, **({"leads_moved": moved} if moved else {}))
    await session.commit()
    return {"user": person(user)}


@router.post("/staff/{staff_id}/password")
async def reset_staff_password(staff_id: UUID, body: Password, current: Current = Depends(auth.admin)):
    """An admin sets a person's password (their own included). The person's open session ends; they log in with it.
    A lock from wrong passwords ends too, so they can log in with the new one straight away (the reset is in the
    audit log)."""
    user = await _staff_or_404(staff_id)
    user.password_hash = auth.hash_password(body.password)
    user.updated_at = utcnow()
    await auth.end_sessions(user.id, "password_reset")
    await session.execute(delete(LoginAttempt).where(LoginAttempt.login == user.login, LoginAttempt.ok.is_(False)))
    await audit(current.user.id, "password_reset", "staff", user.id)
    await session.commit()
    return {"user": person(user)}


@router.post("/staff/{staff_id}/logout")
async def logout_staff(staff_id: UUID, current: Current = Depends(auth.admin)):
    """End a person's session (a lost phone)."""
    user = await _staff_or_404(staff_id)
    await auth.end_sessions(user.id, "logout")
    await audit(current.user.id, "staff_logged_out", "staff", user.id)
    await session.commit()
    return {"ok": True}
