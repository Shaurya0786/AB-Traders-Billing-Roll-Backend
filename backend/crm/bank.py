"""The lead bank: leads nobody has yet (an imported list left unassigned, website enquiries, the leads of someone
archived). Only admins see it. Leads leave it two ways:
- an admin gives them out: a number each to the people picked, in turn, so the split is even;
- every morning: a person set to N a day gets up to N when they first open the CRM that day (counting any an admin gave
  them that day).
Leads given out that nobody called within a few days can be put back, for someone else to try.
Staff never see the bank and cannot take from it: every route here is admin-only, and the morning top-up runs on the
server for the person who is logged in."""
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, update

from ..database import session
from . import auth, notify, options
from .auth import Current, audit, utcnow
from .common import IST, err, today
from .leads import HOT_FIRST, note
from .models import Lead, StaffUser

router = APIRouter(prefix="/crm/bank", tags=["crm"])

OPEN = ("new", "interested", "followup")   # won, lost and not interested leads are not handed out
TAKE_BACK_DAYS = 3


def in_bank(q, source: Optional[str] = None, city: Optional[str] = None, sheet_type: Optional[str] = None,
            sheet: Optional[str] = None):
    q = q.where(Lead.assigned_to.is_(None), Lead.status.in_(OPEN))
    if source:
        q = q.where(Lead.source == source)
    if city:
        q = q.where(func.lower(Lead.city) == city.strip().lower())
    if sheet_type:
        q = q.where(Lead.sheet_type == sheet_type)
    if sheet:
        q = q.where(Lead.sheet == sheet)
    return q


def day_start_utc():
    return datetime.combine(today(), time(0, 0), tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


async def given_today(user_id) -> int:
    return (await session.execute(select(func.count()).select_from(Lead).where(
        Lead.assigned_to == user_id, Lead.given_at >= day_start_utc()))).scalar_one()


async def hand_out(user: StaffUser, n: int, by, why: str, **only) -> int:
    """Give up to n bank leads to one person: hot ones first, then the newest. A lead someone else took a moment ago
    is skipped (the update only takes a lead that still has no owner)."""
    got = 0
    while got < n:
        ids = (await session.execute(in_bank(select(Lead.id), **only)
                                     .order_by(HOT_FIRST, Lead.created_at.desc()).limit(n - got))).scalars().all()
        if not ids:
            break
        now = utcnow()
        for lid in ids:
            res = await session.execute(update(Lead).where(Lead.id == lid, Lead.assigned_to.is_(None))
                                        .values(assigned_to=user.id, given_at=now, updated_at=now))
            if res.rowcount:
                got += 1
                await note(lid, by, "given", f"Given to {user.name} from the lead bank{why}")
    return got


async def morning_top_up(current: Current) -> int:
    """Called when a person opens the home screen: their leads for today, if they are set to get some."""
    u = current.user
    if current.is_admin or not u.active or not u.daily_leads:
        return 0
    need = u.daily_leads - await given_today(u.id)
    if need <= 0:
        return 0
    got = await hand_out(u, need, None, " (daily leads)", sheet_type=u.daily_sheet_type)
    if got:
        await audit(u.id, "bank_daily", "staff", u.id, count=got)
        await session.commit()
    return got


def untouched_if(days: int):
    """Given out more than `days` ago and nothing logged since (still new, no contact after it was given)."""
    cutoff = utcnow() - timedelta(days=days)
    return and_(Lead.given_at.is_not(None), Lead.given_at < cutoff, Lead.assigned_to.is_not(None),
                Lead.status == "new", or_(Lead.last_contact_at.is_(None), Lead.last_contact_at < Lead.given_at))


def untouched(q, days: int):
    return q.where(untouched_if(days))


@router.get("")
async def bank(current: Current = Depends(auth.admin), source: Optional[str] = None, city: Optional[str] = None,
               sheet_type: Optional[str] = None, sheet: Optional[str] = None, days: int = TAKE_BACK_DAYS):
    if not 1 <= days <= 60:
        raise err(422, "Pick 1 to 60 days.", "bad_days")
    # one trip for the bank's numbers: counts by source, city, sheet type and sheet, added up here
    cols = (Lead.source, Lead.city, Lead.sheet_type, Lead.sheet)
    groups = (await session.execute(in_bank(select(*cols, func.count())).group_by(*cols))).all()
    want = (source, city.strip().lower() if city else None, sheet_type, sheet)
    total = sum(g[4] for g in groups)

    def fits(g, skip=None):
        return all(not w or i == skip or (g[i] if i != 1 else (g[i] or "").lower()) == w for i, w in enumerate(want))

    matching = sum(g[4] for g in groups if fits(g))

    def top(i, limit=12):
        # each list counts what the other picks leave, so the numbers on the chips add up to what can be given
        counts: dict = {}
        for g in groups:
            if fits(g, skip=i):
                counts[g[i]] = counts.get(g[i], 0) + g[4]
        return [{"key": k or "Not set", "value": k, "count": n} for k, n in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]

    people = (await session.execute(select(StaffUser).where(StaffUser.active.is_(True), StaffUser.kind != "admin")
                                    .order_by(StaffUser.name))).scalars().all()
    # and one for each person's given-today and untouched counts
    start = day_start_utc()
    today_n, stale = {}, {}
    for uid, g, u in (await session.execute(
            select(Lead.assigned_to, func.count().filter(Lead.given_at >= start), func.count().filter(untouched_if(days)))
            .where(Lead.given_at.is_not(None)).group_by(Lead.assigned_to))).all():
        today_n[uid], stale[uid] = g, u
    return {"total": total, "matching": matching, "by_source": top(0), "by_city": top(1), "by_sheet_type": top(2),
            "by_sheet": top(3, 30),
            "days": days, "untouched": sum(stale.values()),
            "people": [{"id": str(u.id), "name": u.name, "kind": u.kind, "daily_leads": u.daily_leads or 0,
                        "daily_sheet_type": u.daily_sheet_type,
                        "given_today": today_n.get(u.id, 0), "untouched": stale.get(u.id, 0)} for u in people]}


class GiveIn(BaseModel):
    people: list[UUID] = Field(..., min_length=1, max_length=50)
    each: int = Field(..., ge=1, le=500)
    source: Optional[str] = Field(None, max_length=100)
    city: Optional[str] = Field(None, max_length=100)
    sheet_type: Optional[str] = Field(None, max_length=100)
    sheet: Optional[str] = Field(None, max_length=200)


async def active_staff(ids) -> list:
    users = (await session.execute(select(StaffUser).where(StaffUser.id.in_(ids)))).scalars().all()
    if len(users) != len(set(ids)) or any(not u.active or u.kind == "admin" for u in users):
        raise err(422, "Pick active staff members.", "bad_person")
    return sorted(users, key=lambda u: [str(i) for i in ids].index(str(u.id)))


@router.post("/give")
async def give(body: GiveIn, current: Current = Depends(auth.admin)):
    """A number each, one at a time in turn, so if the bank runs short everyone still gets a fair share."""
    users = await active_staff(body.people)
    got = {u.id: 0 for u in users}
    for _ in range(body.each):
        moved = 0
        for u in users:
            n = await hand_out(u, 1, current.user.id, "", source=body.source, city=body.city,
                               sheet_type=body.sheet_type, sheet=body.sheet)
            got[u.id] += n
            moved += n
        if not moved:
            break
    await audit(current.user.id, "bank_given", "lead", None, each=body.each, source=body.source, city=body.city,
                sheet_type=body.sheet_type, sheet=body.sheet, given={str(k): v for k, v in got.items()})
    for uid, n in got.items():
        if n:
            await notify.tell([uid], "lead", f"{n} new lead{'s' if n > 1 else ''} to call", "Call them today or tomorrow.", "/home")
    await session.commit()
    return {"given": [{"id": str(u.id), "name": u.name, "count": got[u.id]} for u in users],
            "total": sum(got.values())}


class DailyIn(BaseModel):
    staff_id: UUID
    count: int = Field(..., ge=0, le=200)
    sheet_type: Optional[str] = Field(None, max_length=100)   # only leads of this type; none: any


@router.post("/daily")
async def set_daily(body: DailyIn, current: Current = Depends(auth.admin)):
    (u,) = await active_staff([body.staff_id])
    u.daily_leads = body.count or None
    u.daily_sheet_type = (body.sheet_type or "").strip() or None
    u.updated_at = utcnow()
    await audit(current.user.id, "bank_daily_set", "staff", u.id, count=body.count, sheet_type=u.daily_sheet_type)
    await session.commit()
    return {"id": str(u.id), "daily_leads": body.count, "daily_sheet_type": u.daily_sheet_type}


class SheetTypeIn(BaseModel):
    sheet: str = Field(..., min_length=1, max_length=200)
    sheet_type: Optional[str] = Field(None, max_length=100)   # none: clear it


@router.post("/sheet-type")
async def set_sheet_type(body: SheetTypeIn, current: Current = Depends(auth.admin)):
    """Say what kind of list a sheet is, for every lead that came in on it (for lists brought in before sheets had
    a type, or to correct one)."""
    kind = (body.sheet_type or "").strip() or None
    if kind:
        await options.ensure("sheet_type", kind)
    res = await session.execute(update(Lead).where(Lead.sheet == body.sheet).values(sheet_type=kind))
    await audit(current.user.id, "sheet_type_set", "lead", None, sheet=body.sheet, sheet_type=kind, count=res.rowcount)
    await session.commit()
    return {"sheet": body.sheet, "sheet_type": kind, "count": res.rowcount}


class BackIn(BaseModel):
    days: int = Field(TAKE_BACK_DAYS, ge=1, le=60)
    staff_id: Optional[UUID] = None


@router.post("/take-back")
async def take_back(body: BackIn, current: Current = Depends(auth.admin)):
    """Leads given out that nobody called: back into the bank, for someone else."""
    q = untouched(select(Lead), body.days)
    if body.staff_id:
        q = q.where(Lead.assigned_to == body.staff_id)
    leads = (await session.execute(q)).scalars().all()
    who = {u.id: u.name for u in (await session.execute(select(StaffUser))).scalars()}
    now = utcnow()
    for l in leads:
        await note(l.id, current.user.id, "given",
                   f"Back in the lead bank: {who.get(l.assigned_to, 'no one')} had not called in {body.days} day{'s' if body.days != 1 else ''}")
        l.assigned_to, l.given_at, l.updated_at = None, None, now
    await audit(current.user.id, "bank_taken_back", "lead", None, count=len(leads), days=body.days)
    await session.commit()
    return {"count": len(leads)}
