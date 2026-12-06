"""The admins' editable lists. Filled with the lead sheet's own lists the first time the CRM starts."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..database import session
from . import auth
from .auth import Current, audit
from .common import err
from .models import Option

DEFAULTS = {
    "source": ["IndiaMART", "Referral", "Website", "WhatsApp", "Cold Call", "Walk-in", "Field visit", "Other"],
    "industry": ["Printing Press", "Textile", "Pharma", "Logistics", "Retail", "FMCG", "Electronics", "Other"],
    "product": ["Thermal rolls", "Labels", "Wax ribbon", "Computer paper", "Butter paper", "Other"],
    "remark": ["Asked for rates", "Will order next week", "Price too high", "Using another supplier", "Send samples"],
    "lost_reason": ["Price", "Freight", "Quality", "Delivery time", "Bought elsewhere", "Other"],
    "sheet_type": [],   # the admins' own names for their lead lists; a new one typed at import is added here
}
KINDS = tuple(DEFAULTS)

# how many days a contact by anyone counts as recent (the call button warns)
RECENT_CONTACT_DAYS = 2

router = APIRouter(prefix="/crm/options", tags=["crm"])


async def seed_defaults(db) -> None:
    """Add the default lists once, when there are no options at all."""
    if (await db.execute(select(func.count()).select_from(Option))).scalar_one():
        return
    for kind, values in DEFAULTS.items():
        for n, v in enumerate(values):
            db.add(Option(kind=kind, value=v, sort=n, active=True))
    await db.commit()


async def ensure(kind: str, value: str) -> None:
    """Put a value on a list if it is not there yet (the caller commits)."""
    if (await session.execute(select(Option).where(Option.kind == kind, func.lower(Option.value) == value.lower()))).first():
        return
    top = (await session.execute(select(func.max(Option.sort)).where(Option.kind == kind))).scalar_one() or 0
    session.add(Option(kind=kind, value=value, sort=top + 1, active=True))


async def values(kind: str) -> list[str]:
    rows = (await session.execute(
        select(Option.value).where(Option.kind == kind, Option.active.is_(True)).order_by(Option.sort, Option.value)
    )).scalars().all()
    return list(rows)


@router.get("")
async def all_options(current: Current = Depends(auth.staff)):
    rows = (await session.execute(select(Option).order_by(Option.kind, Option.sort, Option.value))).scalars().all()
    out = {k: [] for k in KINDS}
    for o in rows:
        if o.active or current.is_admin:
            out.setdefault(o.kind, []).append({"id": str(o.id), "value": o.value, "active": o.active})
    return {"lists": out, "recent_contact_days": RECENT_CONTACT_DAYS,
            "outcomes": ["interested", "call_back", "no_answer", "not_interested", "sold", "all_good", "complaint"]}


class OptionIn(BaseModel):
    kind: str = Field(..., pattern="^(" + "|".join(KINDS) + ")$")
    value: str = Field(..., min_length=1, max_length=100)


class OptionPatch(BaseModel):
    value: str | None = Field(None, min_length=1, max_length=100)
    active: bool | None = None
    sort: int | None = Field(None, ge=0, le=10000)


@router.post("", status_code=201)
async def add_option(body: OptionIn, current: Current = Depends(auth.admin)):
    value = body.value.strip()
    if (await session.execute(select(Option).where(Option.kind == body.kind, func.lower(Option.value) == value.lower()))).first():
        raise err(409, "That is already on the list.", "exists")
    top = (await session.execute(select(func.max(Option.sort)).where(Option.kind == body.kind))).scalar_one() or 0
    o = Option(kind=body.kind, value=value, sort=top + 1, active=True)
    session.add(o)
    await audit(current.user.id, "option_added", "option", None, kind=body.kind, value=value)
    await session.commit()
    return {"id": str(o.id), "value": o.value, "active": True}


@router.patch("/{option_id}")
async def edit_option(option_id: str, body: OptionPatch, current: Current = Depends(auth.admin)):
    from uuid import UUID
    try:
        o = await session.get(Option, UUID(option_id))
    except ValueError:
        o = None
    if not o:
        raise err(404, "Not on the list.", "not_found")
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(o, k, v.strip() if isinstance(v, str) else v)
    await audit(current.user.id, "option_changed", "option", o.id, **changes)
    await session.commit()
    return {"id": str(o.id), "value": o.value, "active": o.active}
