"""Logging a call, visit, WhatsApp or meeting with a lead, and the home screen (To log, Follow-ups, Sales this month).

Least typing: an outcome is one tap, and it sets the next follow-up date and Hot/Warm/Cold by itself (both can be
changed). A remark is required on every call, visit, WhatsApp and meeting: a ready remark, a voice note typed by the
phone, or one line. A visit's location is saved only when the visit is started or logged, never tracked."""
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select

from ..database import session
from . import auth, followups, options, visits
from .auth import Current, audit, utcnow
from .common import err, iso, money_text, today
from .leads import HOT_FIRST, contacts_of, document_out, get_lead, last_remarks, lead_out, names, note, sale_out
from .models import Activity, Document, Lead, Sale

router = APIRouter(prefix="/crm", tags=["crm"])

LOGGED_KINDS = ("call", "visit", "whatsapp", "meeting")
Outcome = Literal["interested", "call_back", "no_answer", "wrong_number", "not_interested", "sold", "all_good", "complaint"]
NO_ANSWER_COLD = 3   # this many calls in a row with no answer make a lead cold
NO_ANSWER_DAYS = (1, 2, 7, 15)   # days to the next try after 1, 2, 3 and more calls in a row with no answer
TIME = r"^([01]\d|2[0-3]):[0-5]\d$"
STEPS = ("problem", "rate", "sample_sent", "sample_arrived", "approved", "packing", "shipped", "received", "feedback", "reorder")   # limits.py
NO_REASON = "Not given"   # closed from a page opened before reasons were asked for
NEED_DATE = ("interested", "call_back")   # these leads are open: they always have a next follow-up date

# outcome -> (days to the next follow-up, or None to clear it; temperature; status)
RULES = {
    "interested": (3, "hot", "interested"),
    "call_back": (1, "warm", "followup"),
    "no_answer": (1, None, None),   # days: NO_ANSWER_DAYS
    "wrong_number": (None, "cold", "not_interested"),
    "not_interested": (None, "cold", "not_interested"),
    # the sale itself is entered with its amount (sales.py), which marks it won and sets the after-sale follow-up;
    # until then, follow up tomorrow, so a sale whose amount was never entered is not forgotten
    "sold": (1, "hot", None),
    # talking to a customer: all is well (check again in a month), or a complaint to sort out (tomorrow)
    "all_good": (30, None, None),
    "complaint": (1, None, None),
}


class ActivityIn(BaseModel):
    kind: Literal["call", "visit", "whatsapp", "meeting", "note"]
    outcome: Optional[Outcome] = None
    remark: Optional[str] = Field(None, max_length=2000)
    pending: bool = False                 # started now (a visit checked in at, a call dialled), logged later
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    accuracy_m: Optional[float] = Field(None, ge=0, le=100000)
    followup_on: Optional[str] = None     # a date (YYYY-MM-DD) to use instead of the outcome's, or "none"
    followup_time: Optional[str] = Field(None, pattern=TIME)   # when they named one
    temperature: Optional[Literal["hot", "warm", "cold"]] = None
    rate: Optional[str] = Field(None, max_length=200)          # the rate told to them, as said
    reason: Optional[str] = Field(None, max_length=100)        # why not interested, from the list


class ActivityDone(BaseModel):
    outcome: Outcome
    remark: Optional[str] = Field(None, max_length=2000)
    followup_on: Optional[str] = None
    followup_time: Optional[str] = Field(None, pattern=TIME)
    temperature: Optional[Literal["hot", "warm", "cold"]] = None
    rate: Optional[str] = Field(None, max_length=200)
    reason: Optional[str] = Field(None, max_length=100)


def parse_followup(raw: Optional[str]):
    """None: use the outcome's date. "none": no follow-up. Otherwise a date."""
    if raw is None:
        return ...
    if raw == "none":
        return None
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        raise err(422, "Pick a follow-up date.", "bad_date")
    if d < today():
        raise err(422, "The follow-up date is in the past.", "bad_date")
    return d


def need_remark(kind: str, remark: Optional[str]) -> str:
    text = (remark or "").strip()
    if kind in LOGGED_KINDS and not text:
        raise err(422, "Add a remark: pick one, speak it, or type one line.", "remark_required")
    return text


async def apply_outcome(lead: Lead, body, user_id) -> None:
    """What an outcome does to the lead."""
    outcome, followup, temperature = body.outcome, parse_followup(body.followup_on), body.temperature
    days, temp, status = RULES[outcome]
    if followup is None and outcome in NEED_DATE and lead.status != "won":
        raise err(422, "Pick the next follow-up date, so this lead is not forgotten.", "followup_required")
    if outcome == "no_answer":
        lead.no_answer_count = (lead.no_answer_count or 0) + 1
        days = NO_ANSWER_DAYS[min(lead.no_answer_count, len(NO_ANSWER_DAYS)) - 1]
        if lead.no_answer_count >= NO_ANSWER_COLD:
            temp = "cold"
    else:
        lead.no_answer_count = 0
    if followup is ...:
        lead.next_followup_on = today() + timedelta(days=days) if days is not None else None
    else:
        lead.next_followup_on = followup
    lead.followup_time = body.followup_time if lead.next_followup_on else None
    if temperature:
        lead.temperature = temperature
    elif temp:
        lead.temperature = temp
    # a customer (won) stays a customer; anything else takes the outcome's status (a lost lead is reopened)
    if status and lead.status != "won":
        lead.lost_reason = lead.lost_note = None
        lead.status = status
        if outcome == "wrong_number":
            lead.lost_reason = "Wrong number"
        elif outcome == "not_interested":
            if body.reason and body.reason not in await options.values("lost_reason"):
                raise err(422, "Pick a reason from the list.", "bad_reason")
            lead.lost_reason = body.reason or NO_REASON
    rate = (body.rate or "").strip()
    if rate:
        lead.price_quoted, lead.rate_on = rate, today()
        await note(lead.id, user_id, "rate", f"Rate told: {rate}")
    lead.last_contact_at, lead.last_contact_by = utcnow(), user_id
    lead.updated_at = utcnow()


def activity_out(a: Activity, who: dict) -> dict:
    return {"id": str(a.id), "lead_id": str(a.lead_id), "kind": a.kind, "state": a.state, "outcome": a.outcome,
            "remark": a.remark, "by": who.get(a.user_id), "at": iso(a.created_at), "done_at": iso(a.done_at),
            "has_location": a.lat is not None}


@router.post("/leads/{lead_id}/activities", status_code=201)
async def log_activity(lead_id: UUID, body: ActivityIn, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    now = utcnow()
    a = Activity(lead_id=lead.id, user_id=current.user.id, kind=body.kind, created_at=now,
                 lat=body.lat, lng=body.lng, accuracy_m=body.accuracy_m if body.lat is not None else None)
    if body.pending:
        if body.kind not in LOGGED_KINDS:
            raise err(422, "Only a call, visit, WhatsApp or meeting can be logged later.", "bad_kind")
        a.state = "pending"
        a.remark = (body.remark or "").strip() or None
        if body.kind == "visit":   # checked in: counts as contact now
            lead.last_contact_at, lead.last_contact_by = now, current.user.id
    else:
        a.remark = need_remark(body.kind, body.remark) or None
        a.state, a.done_at = "done", now
        if body.kind in LOGGED_KINDS:
            if not body.outcome:
                raise err(422, "Pick what happened.", "outcome_required")
            a.outcome = body.outcome
            await apply_outcome(lead, body, current.user.id)
            await followups.track(lead, current.user.id, contact=True)
        elif body.temperature:
            lead.temperature = body.temperature
    session.add(a)
    await session.flush()
    if a.kind == "visit" and a.lat is not None and lead.shop_lat is None:   # the first visit says where the shop is
        lead.shop_lat, lead.shop_lng, lead.shop_visit = a.lat, a.lng, str(a.id)
    await audit(current.user.id, "activity_logged", "lead", lead.id, kind=a.kind, outcome=a.outcome, state=a.state)
    await session.commit()
    return {"activity": activity_out(a, await names()),
            "lead": lead_out(lead, (await contacts_of([lead.id])).get(lead.id, []), await names())}


@router.post("/activities/{activity_id}/done")
async def finish_activity(activity_id: UUID, body: ActivityDone, current: Current = Depends(auth.staff)):
    """Log the outcome of a call or visit that was started earlier (it was waiting in To log)."""
    a = await session.get(Activity, activity_id)
    if not a or not auth.owns(current, a.user_id):
        raise err(404, "Nothing to log here.", "not_found")
    if a.state != "pending":
        raise err(409, "This is already logged.", "done")
    lead = await get_lead(a.lead_id, current)
    a.remark = need_remark(a.kind, body.remark or a.remark)
    # the same person's other contacts with this lead still waiting (say a visit, then a WhatsApp and a call):
    # one result is logged for all of them, so nobody logs the same talk three times
    others = (await session.execute(select(Activity).where(
        Activity.lead_id == a.lead_id, Activity.user_id == a.user_id, Activity.state == "pending", Activity.id != a.id,
    ))).scalars().all()
    now = utcnow()
    for x in [a, *others]:
        x.outcome, x.state, x.done_at = body.outcome, "done", now
        if x is not a:
            x.remark = a.remark
    await apply_outcome(lead, body, current.user.id)
    await followups.track(lead, current.user.id, contact=True)
    for x in [a, *others]:
        await audit(current.user.id, "activity_logged", "lead", lead.id, kind=x.kind, outcome=x.outcome, state="done")
    await session.commit()
    who = await names()
    return {"activity": activity_out(a, who), "also": [activity_out(x, who) for x in others],
            "lead": lead_out(lead, (await contacts_of([lead.id])).get(lead.id, []), who)}


@router.delete("/activities/{activity_id}")
async def drop_pending(activity_id: UUID, current: Current = Depends(auth.staff)):
    """A call or visit started by mistake: remove it while it is still waiting to be logged."""
    a = await session.get(Activity, activity_id)
    if not a or not auth.owns(current, a.user_id):
        raise err(404, "Nothing to remove here.", "not_found")
    if a.state != "pending":
        raise err(409, "A logged entry stays on the timeline.", "done")
    lead = await session.get(Lead, a.lead_id)
    if lead and lead.shop_visit == str(a.id):
        lead.shop_lat = lead.shop_lng = lead.shop_visit = None
    if a.kind == "visit" and lead and lead.last_contact_at == a.created_at:
        # the visit marked the lead contacted when it started: go back to the contact before it
        prev = (await session.execute(
            select(Activity.done_at, Activity.created_at, Activity.state, Activity.user_id)
            .where(Activity.lead_id == lead.id, Activity.id != a.id, Activity.kind.in_(LOGGED_KINDS),
                   or_(Activity.state == "done", Activity.kind == "visit")))).all()
        last = max(((r.done_at if r.state == "done" else r.created_at, r.user_id) for r in prev),
                   key=lambda x: x[0] or a.created_at.min, default=(None, None))
        lead.last_contact_at, lead.last_contact_by = last
    await audit(current.user.id, "activity_removed", "lead", a.lead_id, kind=a.kind)
    await session.delete(a)
    await session.commit()
    return {"ok": True}


class VisitCheck(BaseModel):
    ok: bool


@router.post("/activities/{activity_id}/check")
async def check_visit(activity_id: UUID, body: VisitCheck, current: Current = Depends(auth.admin)):
    """An admin looked at a visit on the map: the right place, or not."""
    a = await session.get(Activity, activity_id)
    if not a or a.kind != "visit":
        raise err(404, "No such visit.", "not_found")
    lead = await session.get(Lead, a.lead_id)
    a.checked = "ok" if body.ok else "bad"
    if not body.ok and lead.shop_visit == str(a.id):   # not the shop after all: the next visit says where it is
        lead.shop_lat = lead.shop_lng = lead.shop_visit = None
    await audit(current.user.id, "visit_checked", "lead", lead.id, visit=str(a.id), ok=body.ok)
    await session.commit()
    return visits.proof(a, lead)


# ---------- home ----------

def month_bounds(d):
    start = d.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


async def reorders_due(current: Current, limit_day) -> list:
    """Customers who usually reorder by now: two or more sales, and the usual gap since the last one has passed.
    An internal reminder; nothing is sent to the customer."""
    q = select(Sale.lead_id, Sale.sale_on).join(Lead, Lead.id == Sale.lead_id).where(Lead.status != "lost", Sale.approval == "approved")
    q = auth.own_rows(q, Lead.assigned_to, current)
    by_lead: dict = {}
    for lead_id, on in (await session.execute(q.order_by(Sale.sale_on))).all():
        by_lead.setdefault(lead_id, []).append(on)
    due = []
    for lead_id, dates in by_lead.items():
        dates = sorted(set(dates))
        if len(dates) < 2:
            continue
        gap = median([(b - a).days for a, b in zip(dates, dates[1:])])
        if gap < 1:
            continue
        expected = dates[-1] + timedelta(days=round(gap))
        if expected <= limit_day:
            due.append((lead_id, expected, round(gap), dates[-1]))
    return due


@router.get("/home")
async def home(current: Current = Depends(auth.staff)):
    """The three blocks of the first screen."""
    from .bank import morning_top_up   # bank imports leads; imported here to keep the module order simple
    await morning_top_up(current)
    t = today()
    who = await names()

    # To log: calls and visits started but not logged, and new leads given to this person with nothing logged yet
    pend_rows = (await session.execute(
        select(Activity, Lead).join(Lead, Lead.id == Activity.lead_id)
        .where(Activity.state == "pending", Activity.user_id == current.user.id).order_by(Activity.created_at)
    )).all()
    pend = [a for a, _ in pend_rows]
    pend_leads = {l.id: l for _, l in pend_rows}
    touched = select(Activity.lead_id).where(Activity.kind.in_(LOGGED_KINDS))
    fresh_q = select(Lead).where(Lead.status == "new", Lead.assigned_to == current.user.id, Lead.id.not_in(touched))
    fresh = (await session.execute(fresh_q.order_by(Lead.created_at.desc()).limit(50))).scalars().all()

    # Follow-ups: due today or overdue (overdue first), then reorder reminders
    fq = select(Lead).where(Lead.next_followup_on <= t, Lead.status.not_in(("lost", "not_interested")))
    fq = auth.own_rows(fq, Lead.assigned_to, current)
    follow = (await session.execute(fq.order_by(Lead.next_followup_on, HOT_FIRST).limit(200))).scalars().all()
    # open leads with no date at all: on no other list, so they are shown here until someone sets one
    nq = select(Lead).where(Lead.next_followup_on.is_(None), Lead.status.in_(("interested", "followup")))
    no_date = (await session.execute(auth.own_rows(nq, Lead.assigned_to, current).order_by(HOT_FIRST, Lead.updated_at).limit(50))).scalars().all()
    reorder = await reorders_due(current, t)
    follow_ids = {l.id for l in follow}
    reorder = [r for r in reorder if r[0] not in follow_ids]
    # what else is due: orders, samples and rates not on the follow-up list; and why a follow-up is due, when it is one of these
    from . import limits
    due = await limits.due(None if current.is_admin else current.user.id)
    also = [r for r in due if r["kind"] in STEPS]
    why = {r["id"]: limits.KINDS[r["kind"]] for r in reversed(also)}

    # Sales this month (by the Indian date): admins see everyone's, with each person's share; and requests waiting for
    # an admin (admins get them in To log; staff see the total of their own). One trip for both.
    start, end = month_bounds(t)
    sq = select(Sale).where(or_(and_(Sale.sale_on >= start, Sale.sale_on < end, Sale.approval == "approved"),
                                Sale.approval == "pending"))
    sq = auth.own_rows(sq, Sale.closed_by, current)
    both = (await session.execute(sq.order_by(Sale.created_at))).scalars().all()
    sales = [x for x in both if x.approval == "approved"]
    waiting = [x for x in both if x.approval == "pending"]

    # proforma invoices: admins see every one waiting; staff see their own waiting, and those decided in the last 3 days
    if current.is_admin:
        dq = select(Document).where(Document.approval == "pending")
    else:
        dq = select(Document).where(Document.user_id == current.user.id, or_(
            Document.approval == "pending",
            and_(Document.decided_by != current.user.id, Document.decided_at >= utcnow() - timedelta(days=3))))
    docs = (await session.execute(dq.order_by(Document.created_at).limit(100))).scalars().all()

    # the leads not loaded yet (reorders, approvals) in one trip, then every lead's contacts in one
    known = {l.id: l for l in fresh + follow}
    known.update(pend_leads)
    missing = {r[0] for r in reorder} | {w.lead_id for w in waiting} | {d.lead_id for d in docs}
    missing -= set(known)
    if missing:
        known.update({l.id: l for l in (await session.execute(select(Lead).where(Lead.id.in_(missing)))).scalars()})
    reorder_leads = {r[0]: known[r[0]] for r in reorder if r[0] in known}
    wait_leads = {w.lead_id: known[w.lead_id] for w in waiting if w.lead_id in known}
    shown = list({*pend_leads, *(l.id for l in fresh), *(l.id for l in follow), *(l.id for l in no_date), *reorder_leads, *wait_leads, *(d.lead_id for d in docs)})
    cs, said = await contacts_of(shown), await last_remarks(shown)
    total = sum((s.amount for s in sales), Decimal("0"))
    received = sum((s.received for s in sales), Decimal("0"))
    people: dict = {}
    for s in sales:
        p = people.setdefault(s.closed_by, {"name": who.get(s.closed_by, "—"), "amount": Decimal("0"), "count": 0})
        p["amount"] += s.amount
        p["count"] += 1

    def brief(l: Lead, **extra) -> dict:
        c = cs.get(l.id, [])
        return {"id": str(l.id), "firm": l.firm, "name": c[0].name if c else None, "phone": c[0].phone if c else None,
                "phone_display": c[0].phone_display if c else None, "status": l.status, "temperature": l.temperature,
                "next_followup_on": l.next_followup_on.isoformat() if l.next_followup_on else None,
                "assigned_name": who.get(l.assigned_to), "product": l.product, "city": l.city, "last_remark": said.get(l.id), **extra}

    return {
        "today": t.isoformat(),
        "past_limit": sum(r["late_days"] > 0 for r in due),
        "to_log": {
            "pending": [{**activity_out(a, who), "lead": brief(pend_leads[a.lead_id])} for a in pend if a.lead_id in pend_leads],
            "new_leads": [brief(l) for l in fresh],
            "approvals": [{**sale_out(w, who), "lead": brief(wait_leads[w.lead_id])} for w in waiting if w.lead_id in wait_leads]
                         if current.is_admin else [],
            "documents": [{**document_out(d, who), "lead": brief(known[d.lead_id])} for d in docs if d.lead_id in known],
        },
        "followups": {
            "due": [brief(l, overdue_days=(t - l.next_followup_on).days, time=l.followup_time, why=why.get(str(l.id)),
                          tries=l.no_answer_count or 0) for l in follow],
            "steps": limits.grouped([r for r in also if r["id"] not in {str(i) for i in follow_ids}]),
            "no_date": [brief(l) for l in no_date],
            "reorders": [brief(reorder_leads[lid], expected_on=exp.isoformat(), usual_gap_days=gap, last_sale_on=last.isoformat())
                         for lid, exp, gap, last in sorted(reorder, key=lambda r: r[1]) if lid in reorder_leads],
        },
        "sales_month": {
            "month": start.strftime("%Y-%m"), "amount": money_text(total), "count": len(sales),
            "received": money_text(received), "pending": money_text(total - received),
            "awaiting": {"amount": money_text(sum((w.amount for w in waiting), Decimal("0"))), "count": len(waiting)},
            "by_person": [{"name": p["name"], "amount": money_text(p["amount"]), "count": p["count"]}
                          for p in sorted(people.values(), key=lambda p: -p["amount"])] if current.is_admin else None,
        },
    }
