"""Follow-ups kept as a record, so an admin can see how many were done, done late, moved or missed.

The lead's next_followup_on is the date staff work from; track() is called after anything that may change it (or that
counts as contact) and keeps one open row per lead in step with it. Follow-ups on a customer (a won lead) are
after-sale follow-ups."""
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import select, update

from ..database import session
from .auth import utcnow
from .common import today
from .models import Followup, Lead

AFTER_SALE_DAYS = 7   # the after-sale call, unless another date is picked when the sale is entered
CLOSED_STATUSES = ("lost", "not_interested")


async def track(lead: Lead, by=None, contact: bool = False, close_as: str = "moved") -> None:
    """contact: a call, visit, WhatsApp, meeting or sale was just logged, so the open follow-up is done.
    close_as: what a follow-up whose date changed without contact counts as (moved, or closed when it is no longer
    needed: the lead was lost, or a sale replaced it)."""
    open_row = (await session.execute(
        select(Followup).where(Followup.lead_id == lead.id, Followup.result.is_(None))
    )).scalars().first()
    t, now = today(), utcnow()
    want = None if lead.status in CLOSED_STATUSES else lead.next_followup_on

    def close(row: Followup, result: str) -> None:
        row.result, row.closed_on, row.closed_at, row.closed_by = result, t, now, by
        row.owner_id = lead.assigned_to
        if result == "moved":
            row.moved_to = want

    if open_row and contact:
        close(open_row, "done")
        open_row = None
    elif open_row and open_row.due_on != want:
        close(open_row, "closed" if lead.status in CLOSED_STATUSES else close_as)
        open_row = None
    if want and not open_row:
        session.add(Followup(lead_id=lead.id, kind="after_sale" if lead.status == "won" else "lead", due_on=want,
                             set_on=t, set_by=by))


def after_sale_date(sale_on: date, asked: Optional[date]) -> date:
    return asked if asked and asked > today() else max(sale_on + timedelta(days=AFTER_SALE_DAYS), today() + timedelta(days=1))


async def close_all(lead_id, by, result: str = "closed") -> None:
    """A lead merged into another: its open follow-up ends here."""
    t = today()
    await session.execute(update(Followup).where(Followup.lead_id == lead_id, Followup.result.is_(None))
                          .values(result=result, closed_on=t, closed_at=utcnow(), closed_by=by))


def out(f: Followup, who: dict) -> dict:
    t = today()
    if f.result == "done":
        late = (f.closed_on - f.due_on).days
        state = "done_late" if late > 0 else "done"
    elif f.result:
        late = (f.closed_on - f.due_on).days
        state = "missed" if late > 0 else f.result
    else:
        late = (t - f.due_on).days
        state = "missed" if late > 0 else "due" if late == 0 else "upcoming"
    return {"id": str(f.id), "kind": f.kind, "due_on": f.due_on.isoformat(), "set_on": f.set_on.isoformat(),
            "state": state, "days_late": max(late, 0), "closed_on": f.closed_on.isoformat() if f.closed_on else None,
            "closed_at": f.closed_at.isoformat() + "Z" if f.closed_at else None, "by": who.get(f.closed_by),
            "set_by": who.get(f.set_by), "moved_to": f.moved_to.isoformat() if f.moved_to else None}


def blank() -> dict:
    return {"due": 0, "done": 0, "on_time": 0, "late": 0, "missed": 0, "moved": 0, "open_today": 0,
            "after_sale_due": 0, "after_sale_done": 0}


async def stats(d0: date, d1: date, owner=None) -> dict:
    """Follow-ups due from d0 to before d1, counted for whoever had the lead: the owner when it was closed, or the
    lead's owner now if still open. A follow-up whose day has not come yet counts only once it is done or moved.
    The day passing with no call is a miss, whatever happened after (moved or the lead closed later); moved means moved
    before its day; one closed before its day (the lead lost, a sale) is not counted. A follow-up set after its own date
    (an old date from an imported sheet) is left out. Returns {owner_id: counts}."""
    t = today()
    q = select(Followup, Lead.assigned_to).join(Lead, Lead.id == Followup.lead_id).where(
        Followup.due_on >= d0, Followup.due_on < d1, Followup.due_on >= Followup.set_on,
        (Followup.due_on <= t) | Followup.result.is_not(None))
    out_: dict = {}
    for f, now_owner in (await session.execute(q)).all():
        if f.result == "closed" and f.closed_on <= f.due_on:
            continue
        who = f.owner_id if f.result else now_owner
        if owner is not None and who != owner:
            continue
        c = out_.setdefault(who, blank())
        c["due"] += 1
        after = f.kind == "after_sale"
        c["after_sale_due"] += after
        if f.result == "done":
            c["done"] += 1
            c["after_sale_done"] += after
            c["on_time" if f.closed_on <= f.due_on else "late"] += 1
        elif f.result and f.closed_on <= f.due_on:
            c["moved"] += 1
        elif f.result or f.due_on < t:
            c["missed"] += 1
        else:
            c["open_today"] += 1
    return out_
