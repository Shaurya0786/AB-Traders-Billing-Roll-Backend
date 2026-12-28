"""What must be done next on each lead, and by when. Every open lead has one next step with a day; past that day it is
past its limit, and stays on the list until it is done. Worked out each time from the leads, orders, samples and calls
themselves, so nothing has to be ticked off twice.

The step is, in this order: the order's, the samples', the first call to a new lead, a rate nobody asked about since,
the follow-up date."""
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy import and_, or_, select

from ..database import session
from . import auth
from .auth import Current
from .common import IST, today
from .leads import contacts_of, last_remarks, names
from .models import Activity, Document, Lead, Sale, Sample

router = APIRouter(prefix="/crm", tags=["crm"])

NEW_DAYS = 1        # a new lead is called the day it is given, or the next
RATE_DAYS = 3       # after a rate, ask for a decision
TRIES = 4           # calls in a row with no answer: stop calling the same way
APPROVE_DAYS = 1

# kind -> what the list calls it. The order here is the order on the screen.
KINDS = {
    "problem": "Order problems", "call_back": "Call back", "rate": "Rate given, ask for a decision", "new_lead": "New leads to call",
    "not_picked": "Not picked, try again", "unreachable": f"Not picked {TRIES} times or more", "after_sale": "After-sale calls",
    "to_log": "Started, result not logged", "sample_sent": "Samples: did they arrive?", "sample_arrived": "Samples: how did they print?",
    "approved": "Orders to pack", "packing": "Orders to ship", "shipped": "Orders: did it arrive?", "received": "Orders: ask for feedback",
    "feedback": "Orders: set the reorder date", "reorder": "Ask for the next order", "no_date": "No next date",
    "enquiry": "Enquiries nobody has", "approve_sale": "Sales to approve", "approve_doc": "Proforma invoices to approve",
}
ADMIN_ONLY = ("enquiry", "approve_sale", "approve_doc")
OPEN = ("new", "interested", "followup")
Step = namedtuple("Step", "kind on time note", defaults=(None, None))


def ist_day(dt: datetime) -> date:
    return dt.replace(tzinfo=timezone.utc).astimezone(IST).date()


def steps(l: Lead, sales: list, given: list) -> list[Step]:
    out = [Step(s.stage, s.stage_due, None, s.stage_note if s.stage == "problem" else None)
           for s in sales if s.approval == "approved" and s.stage_due]
    if l.status == "lost" or l.status == "not_interested":
        return out
    out += [Step(f"sample_{x.state}", x.due_on, None, x.what) for x in given if x.due_on]
    if out:
        return sorted(out, key=lambda x: x.on)
    if l.status == "new" and not l.last_contact_at:
        by = ist_day(l.given_at or l.created_at) + timedelta(days=NEW_DAYS)
        return [Step("new_lead" if l.assigned_to else "enquiry", min(by, l.next_followup_on or by))]
    if l.rate_on and l.status in OPEN and (not l.last_contact_at or ist_day(l.last_contact_at) <= l.rate_on):
        ask = l.rate_on + timedelta(days=RATE_DAYS)
        if not l.next_followup_on or ask < l.next_followup_on:
            return [Step("rate", ask, None, l.price_quoted)]
    if l.next_followup_on:
        n = l.no_answer_count or 0
        kind = "after_sale" if l.status == "won" and not n else "unreachable" if n >= TRIES else "not_picked" if n else "call_back"
        return [Step(kind, l.next_followup_on, l.followup_time, f"{n} calls not answered" if n > 1 else None)]
    if l.status in OPEN:
        return [Step("no_date", ist_day(l.last_contact_at or l.updated_at))]
    return []


def step_out(found: list[Step]) -> Optional[dict]:
    if not found:
        return None
    s = found[0]
    return {"kind": s.kind, "title": KINDS[s.kind], "on": s.on.isoformat(), "time": s.time, "note": s.note, "late_days": max((today() - s.on).days, 0)}


async def due(owner=None) -> list[dict]:
    """Everything due today or past its limit, for one person's leads (owner) or everyone's: one row a step."""
    t = today()
    sq = select(Sale).where(Sale.approval == "approved", Sale.stage_due.is_not(None))
    xq = select(Sample).where(Sample.due_on.is_not(None))
    # the bank's untouched sheet leads are not due: nobody has them yet (a website enquiry has a date, so it is)
    lq = select(Lead).where(Lead.status.in_((*OPEN, "won")), or_(
        Lead.next_followup_on <= t, Lead.rate_on <= t - timedelta(days=RATE_DAYS),
        and_(Lead.assigned_to.is_not(None), or_(Lead.status == "new", and_(Lead.next_followup_on.is_(None), Lead.status != "won")))))
    pq = select(Activity).where(Activity.state == "pending")
    if owner is not None:
        mine = select(Lead.id).where(Lead.assigned_to == owner)
        sq, xq = sq.where(Sale.lead_id.in_(mine)), xq.where(Sample.lead_id.in_(mine))
        lq, pq = lq.where(Lead.assigned_to == owner), pq.where(Activity.user_id == owner)
    sales, given = {}, {}
    for s in (await session.execute(sq)).scalars():
        sales.setdefault(s.lead_id, []).append(s)
    for x in (await session.execute(xq)).scalars():
        given.setdefault(x.lead_id, []).append(x)
    leads = {l.id: l for l in (await session.execute(lq)).scalars()}
    pending = (await session.execute(pq.order_by(Activity.created_at))).scalars().all()
    waiting, docs = [], []
    if owner is None:
        waiting = (await session.execute(select(Sale).where(Sale.approval == "pending"))).scalars().all()
        docs = (await session.execute(select(Document).where(Document.approval == "pending"))).scalars().all()
    more = ({*sales, *given} | {a.lead_id for a in pending} | {s.lead_id for s in waiting} | {d.lead_id for d in docs}) - set(leads)
    if more:
        leads.update({l.id: l for l in (await session.execute(select(Lead).where(Lead.id.in_(more)))).scalars()})

    rows = []   # (lead, owner, step)
    started = {}
    for a in pending:
        started.setdefault((a.lead_id, a.user_id), a)
    begun = {lid for lid, _ in started}
    for (lid, uid), a in started.items():
        rows.append((leads[lid], uid, Step("to_log", ist_day(a.created_at), None, None), str(a.id)))
    for l in leads.values():
        for s in steps(l, sales.get(l.id, []), given.get(l.id, [])):
            if s.on <= t and not (l.id in begun and s.kind in ("new_lead", "call_back", "not_picked", "unreachable", "after_sale", "rate", "no_date")):
                rows.append((l, l.assigned_to, s, None))
            elif s.kind == "new_lead" and l.id not in begun:   # given today: to call now, though its limit is tomorrow
                rows.append((l, l.assigned_to, s, None))
    rows += [(leads[s.lead_id], s.closed_by, Step("approve_sale", ist_day(s.created_at) + timedelta(days=APPROVE_DAYS)), None) for s in waiting]
    rows += [(leads[d.lead_id], d.user_id, Step("approve_doc", ist_day(d.created_at) + timedelta(days=APPROVE_DAYS)), None) for d in docs]
    if owner is not None:
        rows = [r for r in rows if r[1] == owner and r[2].kind not in ADMIN_ONLY]

    ids = list({r[0].id for r in rows})
    cs, who, said = await contacts_of(ids), await names(), await last_remarks(ids)
    out = []
    for l, uid, s, log in rows:
        c = cs.get(l.id, [])
        out.append({"kind": s.kind, "id": str(l.id), "firm": l.firm, "name": c[0].name if c else None, "phone": c[0].phone if c else None,
                    "phone_display": c[0].phone_display if c else None, "city": l.city, "product": l.product, "status": l.status,
                    "temperature": l.temperature, "on": s.on.isoformat(), "time": s.time, "note": s.note, "log": log,
                    "late_days": max((t - s.on).days, 0), "owner_id": str(uid) if uid else None, "owner": who.get(uid), "last_remark": said.get(l.id)})
    order = list(KINDS)
    return sorted(out, key=lambda r: (order.index(r["kind"]), -r["late_days"], r["time"] or "99"))


def grouped(rows: list[dict]) -> list[dict]:
    out = []
    for k, title in KINDS.items():
        items = [r for r in rows if r["kind"] == k]
        if items:
            out.append({"kind": k, "title": title, "count": len(items), "late": sum(r["late_days"] > 0 for r in items), "items": items})
    return out


@router.get("/limits")
async def past_limit(current: Current = Depends(auth.staff)):
    """Whatever has passed its limit: staff see their own, admins everyone's with a count for each person."""
    rows = [r for r in await due(None if current.is_admin else current.user.id) if r["late_days"] > 0]
    people: dict = {}
    for r in rows:
        name = "Admins" if r["kind"] in ADMIN_ONLY else r["owner"] or "Nobody"
        people[name] = people.get(name, 0) + 1
    return {"count": len(rows), "groups": grouped(rows),
            "people": [{"name": k, "count": v} for k, v in sorted(people.items(), key=lambda kv: -kv[1])] if current.is_admin else None}
