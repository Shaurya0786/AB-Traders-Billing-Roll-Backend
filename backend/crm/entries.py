"""Entries: everything people put into the CRM (calls, visits, WhatsApps, meetings, notes, leads added, quotes, sales,
payments, lost and other updates, imports), newest first, by person, date and kind.

Admins see everyone's and may pick a person; office and field staff see only their own (checked here, on the server).
An admin may also download the entries as a spreadsheet; every download is recorded."""
import csv
import io
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from ..database import session
from . import auth, visits
from .auth import Current, audit
from .common import IST, cell, err, iso, today
from .leads import contacts_of, names
from .models import Activity, Lead

router = APIRouter(prefix="/crm/entries", tags=["crm"])

KINDS = ("call", "visit", "whatsapp", "meeting", "note", "added", "quote", "sale", "payment", "status", "import", "enquiry", "rate", "sample", "order")
PAGE = 100
DAY = r"^\d{4}-\d{2}-\d{2}$"


def _utc(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def _day(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).astimezone(IST).date().isoformat()


def _query(current: Current, user_id: Optional[UUID], start: Optional[str], end: Optional[str], kind: Optional[str]):
    """The entries asked for, and the dates they cover (Indian dates, both days included; default today)."""
    if user_id and user_id != current.user.id:
        auth.only_admin(current, "Only an admin can see someone else's entries.")
    t = today()
    try:
        d1 = date.fromisoformat(end) if end else t
        d0 = date.fromisoformat(start) if start else d1
    except ValueError:
        raise err(422, "Pick a date.", "bad_date")
    if d0 > d1:
        raise err(422, "The first date is after the last.", "bad_date")
    if (d1 - d0).days > 366:
        raise err(422, "Pick up to a year at a time.", "bad_date")
    if kind and kind not in KINDS:
        raise err(422, "Pick a kind of entry from the list.", "bad_kind")
    at = func.coalesce(Activity.done_at, Activity.created_at)
    q = select(Activity).where(at >= _utc(d0), at < _utc(d1 + timedelta(days=1)), Activity.user_id.is_not(None),
                          Activity.kind != "given")   # hand-outs are in the audit log and on the lead, not entries
    q = auth.own_rows(q, Activity.user_id, current)          # staff: their own, whatever they ask for
    if user_id:
        q = q.where(Activity.user_id == user_id)
    if kind:
        q = q.where(Activity.kind == kind)
    return q, at, d0, d1


async def _rows(acts: list, current: Current):
    leads = {l.id: l for l in (await session.execute(select(Lead).where(Lead.id.in_({a.lead_id for a in acts})))).scalars()} if acts else {}
    cs, who = await contacts_of(list(leads)), await names()

    def lead_name(lid) -> str:
        l, c = leads.get(lid), cs.get(lid) or []
        return (l.firm if l else None) or (c[0].name if c and c[0].name else None) or (c[0].phone_display if c else "No name")

    return [{"id": str(a.id), "at": iso(a.done_at or a.created_at), "day": _day(a.done_at or a.created_at), "kind": a.kind,
             "state": a.state, "outcome": a.outcome, "remark": a.remark, "with_location": a.lat is not None,
             "user_id": str(a.user_id), "user": who.get(a.user_id, "—"), "lead_id": str(a.lead_id), "lead": lead_name(a.lead_id),
             **({"proof": visits.proof(a, leads[a.lead_id])} if a.kind == "visit" and a.lead_id in leads else {}),
             "lead_open": bool(leads.get(a.lead_id)) and auth.owns(current, leads[a.lead_id].assigned_to)} for a in acts]


@router.get("")
async def entries(current: Current = Depends(auth.staff), user_id: Optional[UUID] = None,
                  start: Optional[str] = Query(None, alias="from", pattern=DAY), end: Optional[str] = Query(None, alias="to", pattern=DAY),
                  kind: Optional[str] = Query(None, max_length=20), offset: int = Query(0, ge=0, le=100000)):
    """A page of entries, newest first, with how many of each kind the whole selection holds."""
    q, at, d0, d1 = _query(current, user_id, start, end, kind)
    sub = q.subquery()
    counts = {k: n for k, n in (await session.execute(select(sub.c.kind, func.count()).group_by(sub.c.kind))).all()}
    acts = (await session.execute(q.order_by(at.desc(), Activity.id).offset(offset).limit(PAGE + 1))).scalars().all()
    return {"from": d0.isoformat(), "to": d1.isoformat(), "total": sum(counts.values()), "counts": counts,
            "entries": await _rows(acts[:PAGE], current), "offset": offset, "more": len(acts) > PAGE}


@router.get("/csv")
async def entries_csv(current: Current = Depends(auth.admin), user_id: Optional[UUID] = None,
                      start: Optional[str] = Query(None, alias="from", pattern=DAY), end: Optional[str] = Query(None, alias="to", pattern=DAY),
                      kind: Optional[str] = Query(None, max_length=20)):
    """The same selection as a spreadsheet, for an admin. Recorded in the audit log."""
    q, at, d0, d1 = _query(current, user_id, start, end, kind)
    acts = (await session.execute(q.order_by(at, Activity.id).limit(20000))).scalars().all()
    rows = await _rows(acts, current)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Time", "Person", "Entry", "Outcome", "Lead", "Remark", "Logged", "Location saved"])
    for r in rows:
        local = datetime.fromisoformat(r["at"].replace("Z", "+00:00")).astimezone(IST)
        w.writerow([r["day"], local.strftime("%H:%M"), cell(r["user"]), r["kind"], r["outcome"] or "", cell(r["lead"]),
                    cell(r["remark"]), "yes" if r["state"] == "done" else "not yet", "yes" if r["with_location"] else ""])
    await audit(current.user.id, "entries_exported", "activity", None, count=len(rows), start=d0.isoformat(), end=d1.isoformat(),
                person=str(user_id) if user_id else "all")
    await session.commit()
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="entries-{d0.isoformat()}-to-{d1.isoformat()}.csv"'})
