"""Leads and their contacts: one record per phone number, lookup while typing, the list with filters, a lead's page,
and the admins' tools (assign, merge, delete, export).

Who sees what: staff see the leads assigned to them; admins see every lead. Looking a number up tells anyone that it
is already a lead, whose it is and when it was last contacted (so nobody calls it twice), but not its details."""
import csv
import io
import json
from datetime import date
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..database import session
from . import auth, followups, phones, visits
from .auth import Current, audit, utcnow
from .common import cell, clean_gstin, err, iso, money_text, today
from .options import HSN_OF
from .models import STATUSES, TEMPERATURES, Activity, Contact, Document, Followup, Lead, Payment, Quote, Sale, Sample, StaffUser

router = APIRouter(prefix="/crm/leads", tags=["crm"])

# hot leads first (a CASE, so a lead with no temperature sorts the same in Postgres and SQLite)
HOT_FIRST = case((Lead.temperature == "hot", 0), else_=1)

EDITABLE = ("firm", "industry", "address", "city", "source", "product", "quantity_value", "price_quoted", "other_products",
            "customer_type", "gstin", "credit_days", "temperature", "next_followup_on", "status")


# ---------- shared ----------

async def names() -> dict:
    return {u.id: u.name for u in (await session.execute(select(StaffUser))).scalars()}


def visible(q, current: Current):
    return auth.own_rows(q, Lead.assigned_to, current)


async def get_lead(lead_id: UUID, current: Current) -> Lead:
    lead = await session.get(Lead, lead_id)
    if not lead or not auth.owns(current, lead.assigned_to):
        raise err(404, "No such lead, or it is not yours.", "not_found")
    return lead


async def contacts_of(lead_ids) -> dict:
    out: dict = {}
    if not lead_ids:
        return out
    rows = (await session.execute(
        select(Contact).where(Contact.lead_id.in_(lead_ids)).order_by(Contact.is_primary.desc(), Contact.created_at)
    )).scalars()
    for c in rows:
        out.setdefault(c.lead_id, []).append(c)
    return out


async def last_remarks(lead_ids) -> dict:
    """What was said last with each lead (a call, visit, WhatsApp, meeting, note or website enquiry), and when."""
    if not lead_ids:
        return {}
    at = func.coalesce(Activity.done_at, Activity.created_at)
    rank = func.row_number().over(partition_by=Activity.lead_id, order_by=(at.desc(), Activity.id)).label("n")
    sub = select(Activity.lead_id, Activity.remark, at.label("at"), rank).where(
        Activity.lead_id.in_(lead_ids), Activity.state == "done", Activity.remark.is_not(None), Activity.remark != "",
        Activity.kind.in_(("call", "visit", "whatsapp", "meeting", "note", "enquiry"))).subquery()
    rows = (await session.execute(select(sub.c.lead_id, sub.c.remark, sub.c.at).where(sub.c.n == 1))).all()
    return {r.lead_id: {"text": r.remark[:200], "at": iso(r.at)} for r in rows}


def contact_out(c: Contact) -> dict:
    return {"id": str(c.id), "name": c.name, "phone": c.phone, "phone_display": c.phone_display, "is_primary": c.is_primary}


def lead_out(lead: Lead, contacts: list, who: dict) -> dict:
    primary = contacts[0] if contacts else None
    return {
        "id": str(lead.id), "firm": lead.firm, "name": primary.name if primary else None,
        "phone": primary.phone if primary else None, "phone_display": primary.phone_display if primary else None,
        "industry": lead.industry, "address": lead.address, "city": lead.city, "source": lead.source,
        "sheet_type": lead.sheet_type, "sheet": lead.sheet,
        "product": lead.product, "quantity_value": lead.quantity_value, "price_quoted": lead.price_quoted,
        "other_products": lead.other_products, "status": lead.status, "temperature": lead.temperature,
        "lost_reason": lead.lost_reason, "lost_note": lead.lost_note, "customer_type": lead.customer_type,
        "gstin": lead.gstin, "credit_days": lead.credit_days,
        "assigned_to": str(lead.assigned_to) if lead.assigned_to else None, "assigned_name": who.get(lead.assigned_to),
        "next_followup_on": lead.next_followup_on.isoformat() if lead.next_followup_on else None,
        "followup_time": lead.followup_time, "rate_on": lead.rate_on.isoformat() if lead.rate_on else None,
        "last_contact_at": iso(lead.last_contact_at), "last_contact_name": who.get(lead.last_contact_by),
        "last_contact_by": str(lead.last_contact_by) if lead.last_contact_by else None,
        "no_answer_count": lead.no_answer_count or 0,
        "created_at": iso(lead.created_at), "updated_at": iso(lead.updated_at),
        "contacts": [contact_out(c) for c in contacts],
    }


async def find_by_phone(phone: str) -> Optional[Lead]:
    row = (await session.execute(select(Lead).join(Contact, Contact.lead_id == Lead.id).where(Contact.phone == phone))).first()
    return row[0] if row else None


def match_out(lead: Lead, contacts: list, who: dict, current: Current) -> dict:
    """A number that is already a lead. Its owner and admins get the details; anyone else only learns that it is
    taken (so it is not added twice), never whose it is or anything about the customer."""
    if not auth.owns(current, lead.assigned_to):
        return {"id": None, "mine": False, "firm": None, "name": None, "assigned_name": None, "status": None,
                "last_contact_at": None, "last_contact_name": None}
    primary = contacts[0] if contacts else None
    return {"id": str(lead.id), "firm": lead.firm, "name": primary.name if primary else None,
            "assigned_name": who.get(lead.assigned_to), "mine": True, "status": lead.status,
            "last_contact_at": iso(lead.last_contact_at), "last_contact_name": who.get(lead.last_contact_by)}


def clean_or_422(raw: str) -> str:
    phone = phones.clean(raw)
    if not phone:
        raise err(422, "That does not look like a phone number. Enter 10 digits for a mobile.", "bad_phone")
    return phone


async def note(lead_id, user_id, kind: str, remark: Optional[str] = None, ref_id=None, **kw) -> Activity:
    now = utcnow()
    a = Activity(lead_id=lead_id, user_id=user_id, kind=kind, state="done", remark=remark,
                 ref_id=str(ref_id) if ref_id else None, created_at=now, done_at=now, **kw)
    session.add(a)
    return a


# ---------- lookup and create ----------

@router.get("/lookup")
async def lookup(phone: str = Query(..., max_length=40), current: Current = Depends(auth.staff)):
    """While a number is typed: is it already a lead? Every number of every lead is checked."""
    p = phones.clean(phone)
    if not p:
        return {"phone": None, "match": None}
    lead = await find_by_phone(p)
    if not lead:
        return {"phone": p, "match": None}
    cs = (await contacts_of([lead.id])).get(lead.id, [])
    return {"phone": p, "match": match_out(lead, cs, await names(), current)}


class LeadIn(BaseModel):
    phone: str = Field(..., min_length=1, max_length=40)
    name: Optional[str] = Field(None, max_length=100)
    firm: Optional[str] = Field(None, max_length=200)
    industry: Optional[str] = Field(None, max_length=100)
    address: Optional[str] = Field(None, max_length=1000)
    city: Optional[str] = Field(None, max_length=100)
    source: Optional[str] = Field(None, max_length=100)
    product: Optional[str] = Field(None, max_length=200)
    quantity_value: Optional[str] = Field(None, max_length=200)
    other_products: Optional[str] = Field(None, max_length=2000)
    gstin: Optional[str] = Field(None, max_length=30)
    temperature: Optional[Literal["hot", "warm", "cold"]] = None
    assigned_to: Optional[UUID] = None   # admins only; staff's leads are their own


async def create_lead(fields: dict, phone: str, phone_raw: str, name: Optional[str], assigned_to, created_by) -> Lead:
    now = utcnow()
    fields = dict(fields)
    status, created_at = fields.pop("status", None), fields.pop("created_at", None)
    lead = Lead(**fields, status=status or "new", assigned_to=assigned_to, created_by=created_by,
                created_at=created_at or now, updated_at=now, no_answer_count=0)
    session.add(lead)
    await session.flush()
    session.add(Contact(lead_id=lead.id, name=(name or "").strip() or None, phone=phone,
                        phone_display=phones.display(phone_raw), is_primary=True, created_at=now))
    await session.flush()
    return lead


@router.post("", status_code=201)
async def add_lead(body: LeadIn, current: Current = Depends(auth.staff)):
    phone = clean_or_422(body.phone)
    who = await names()
    existing = await find_by_phone(phone)
    if existing:
        cs = (await contacts_of([existing.id])).get(existing.id, [])
        raise err(409, "This number is already a lead.", "exists", match=match_out(existing, cs, who, current))
    assigned = current.user.id
    if body.assigned_to is not None:
        auth.only_admin(current, "Only an admin can give a lead to someone else.")
        target = await session.get(StaffUser, body.assigned_to)
        if not target or not target.active:
            raise err(422, "Pick an active person to give the lead to.", "bad_person")
        assigned = target.id
    fields = {k: (v.strip() if isinstance(v, str) else v) or None
              for k, v in body.model_dump(exclude={"phone", "name", "assigned_to"}).items()}
    fields["gstin"] = clean_gstin(body.gstin)
    try:
        lead = await create_lead(fields, phone, body.phone, body.name, assigned, current.user.id)
    except IntegrityError:  # the same number saved a moment ago by someone else
        await session.rollback()
        raise err(409, "This number is already a lead.", "exists")
    await note(lead.id, current.user.id, "added", "Lead added" + (f" from {lead.source}" if lead.source else "")
               + (f", given to {target.name}" if body.assigned_to is not None else ""))
    await audit(current.user.id, "lead_added", "lead", lead.id)
    await session.commit()
    return lead_out(lead, (await contacts_of([lead.id])).get(lead.id, []), who)


# ---------- the list ----------

@router.get("")
async def list_leads(
    current: Current = Depends(auth.staff),
    q: Optional[str] = Query(None, max_length=100),
    status: Optional[str] = Query(None, max_length=200),          # comma separated
    temperature: Optional[str] = Query(None, max_length=50),
    assigned_to: Optional[str] = Query(None, max_length=40),      # a person's id, or "none" (admins)
    source: Optional[str] = Query(None, max_length=100),
    industry: Optional[str] = Query(None, max_length=100),
    sheet_type: Optional[str] = Query(None, max_length=100),
    sheet: Optional[str] = Query(None, max_length=200),
    followup: Optional[Literal["due", "overdue", "today", "none"]] = None,
    created_from: Optional[date] = None,
    created_to: Optional[date] = None,
    page: int = Query(1, ge=1, le=10000),
    per_page: int = Query(50, ge=1, le=200),
):
    base = visible(select(Lead), current)
    if status:
        base = base.where(Lead.status.in_([s for s in status.split(",") if s in STATUSES]))
    if temperature:
        base = base.where(Lead.temperature.in_([t for t in temperature.split(",") if t in TEMPERATURES]))
    if assigned_to and current.is_admin:
        if assigned_to == "none":
            base = base.where(Lead.assigned_to.is_(None))
        else:
            try:
                base = base.where(Lead.assigned_to == UUID(assigned_to))
            except ValueError:
                raise err(422, "Unknown person.", "bad_person")
    if source:
        base = base.where(Lead.source == source)
    if industry:
        base = base.where(Lead.industry == industry)
    if sheet_type:
        base = base.where(Lead.sheet_type == sheet_type)
    if sheet:
        base = base.where(Lead.sheet == sheet)
    t = today()
    if followup == "due":
        base = base.where(Lead.next_followup_on <= t)
    elif followup == "overdue":
        base = base.where(Lead.next_followup_on < t)
    elif followup == "today":
        base = base.where(Lead.next_followup_on == t)
    elif followup == "none":
        base = base.where(Lead.next_followup_on.is_(None))
    if created_from:
        base = base.where(func.date(Lead.created_at) >= created_from)
    if created_to:
        base = base.where(func.date(Lead.created_at) <= created_to)
    if q and q.strip():
        term = f"%{q.strip().lower()}%"
        digits = "".join(ch for ch in q if ch.isdigit())
        conds = [func.lower(Lead.firm).like(term), func.lower(Lead.city).like(term),
                 Lead.id.in_(select(Contact.lead_id).where(func.lower(Contact.name).like(term)))]
        if len(digits) >= 3:
            conds.append(Lead.id.in_(select(Contact.lead_id).where(Contact.phone.like(f"%{digits}%"))))
        base = base.where(or_(*conds))

    total = (await session.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = (await session.execute(
        base.order_by(
            Lead.next_followup_on.is_(None), Lead.next_followup_on,   # the soonest follow-up first, hot before the rest
            HOT_FIRST,
            Lead.updated_at.desc(),
            Lead.id,   # leads brought in together share a time: a fixed order keeps each on exactly one page
        ).offset((page - 1) * per_page).limit(per_page)
    )).scalars().all()
    ids = [r.id for r in rows]
    cs, who, said = await contacts_of(ids), await names(), await last_remarks(ids)
    return {"total": total, "page": page, "per_page": per_page,
            "leads": [{**lead_out(r, cs.get(r.id, []), who), "last_remark": said.get(r.id)} for r in rows]}


# ---------- one lead ----------

@router.get("/{lead_id}")
async def lead_page(lead_id: UUID, current: Current = Depends(auth.staff)):
    """The lead, its contacts, and its timeline: activities, quotes and sales with their payments."""
    from . import limits, samples   # they import leads
    lead = await get_lead(lead_id, current)
    who = await names()
    acts = (await session.execute(
        select(Activity).where(Activity.lead_id == lead.id).order_by(Activity.created_at.desc()).limit(300)
    )).scalars().all()
    quotes = (await session.execute(select(Quote).where(Quote.lead_id == lead.id).order_by(Quote.created_at.desc()))).scalars().all()
    sales = (await session.execute(select(Sale).where(Sale.lead_id == lead.id).order_by(Sale.sale_on.desc(), Sale.created_at.desc()))).scalars().all()
    pays = (await session.execute(select(Payment).where(Payment.sale_id.in_([s.id for s in sales]))
                                  .order_by(Payment.received_on))).scalars().all() if sales else []
    fus = (await session.execute(select(Followup).where(Followup.lead_id == lead.id)
                                 .order_by(Followup.due_on.desc(), Followup.set_on.desc()).limit(200))).scalars().all()
    docs = (await session.execute(select(Document).where(Document.lead_id == lead.id).order_by(Document.created_at.desc()).limit(100))).scalars().all()
    given = (await session.execute(select(Sample).where(Sample.lead_id == lead.id).order_by(Sample.created_at.desc()))).scalars().all()
    by_sale: dict = {}
    for p in pays:
        by_sale.setdefault(p.sale_id, []).append({"amount": money_text(p.amount), "received_on": p.received_on.isoformat()})
    return {
        "lead": lead_out(lead, (await contacts_of([lead.id])).get(lead.id, []), who),
        "timeline": [{"id": str(a.id), "kind": a.kind, "state": a.state, "outcome": a.outcome, "remark": a.remark,
                      "by": who.get(a.user_id), "user_id": str(a.user_id) if a.user_id else None,
                      "at": iso(a.created_at), "done_at": iso(a.done_at), "has_location": a.lat is not None, "ref_id": a.ref_id,
                      **({"proof": visits.proof(a, lead)} if a.kind == "visit" else {})} for a in acts],
        "quotes": [{"id": str(qq.id), "title": qq.title, "tier": qq.tier, "unit_price": qq.unit_price, "quantity": qq.quantity,
                    "amount": money_text(qq.amount), "freight": money_text(qq.freight), "by": who.get(qq.user_id),
                    "at": iso(qq.created_at), "hsn": HSN_OF.get(json.loads(qq.request).get("product"), "")} for qq in quotes],
        "documents": [document_out(d, who) for d in docs],
        "sales": [sale_out(s, who, by_sale.get(s.id, [])) for s in sales],
        "followups": [followups.out(f, who) for f in fus],
        "samples": [samples.out(x, who) for x in given],
        "limit": limits.step_out(limits.steps(lead, sales, given)),   # what comes next, and by when
    }


def document_out(d: Document, who: dict) -> dict:
    """A quotation or proforma on the lead's page, with the quotes it was made from (to make the next one from it)."""
    x = json.loads(d.data)
    return {"id": str(d.id), "kind": d.kind, "number": d.number, "total": money_text(d.total), "by": who.get(d.user_id),
            "by_id": str(d.user_id) if d.user_id else None, "at": iso(d.created_at), "freight": x["freight"], "state": x["buyer"].get("state"),
            "approval": d.approval, "decided_by": who.get(d.decided_by), "reject_reason": d.reject_reason,
            "lines": [{"quote_id": l.get("quote_id"), "title": l["title"], "detail": l["detail"], "rate": l["rate"], "unit": l["unit"],
                       "quantity": l["quantity"], "hsn": l["hsn"], "about": " · ".join(v for _, v in l["specs"])} for l in x["lines"]]}


class Missing(BaseModel):
    """What the lead had no record of, asked for while saving a sale or samples."""
    firm: Optional[str] = Field(None, max_length=200)
    name: Optional[str] = Field(None, max_length=100)
    address: Optional[str] = Field(None, max_length=1000)
    city: Optional[str] = Field(None, max_length=100)
    gstin: Optional[str] = Field(None, max_length=30)


async def fill_missing(lead: Lead, m: Optional[Missing]) -> None:
    """Fills only what is empty on the lead: what is already there is changed under Details, never by accident here."""
    if not m:
        return
    for k in ("firm", "address", "city", "gstin"):
        v = clean_gstin(m.gstin) if k == "gstin" else (getattr(m, k) or "").strip()
        # an imported lead often has only its city in the address: that is no address yet
        if v and (not getattr(lead, k) or (k == "address" and lead.address == lead.city)):
            setattr(lead, k, v)
    if (m.name or "").strip():
        c = (await session.execute(select(Contact).where(Contact.lead_id == lead.id, Contact.is_primary.is_(True)))).scalar_one_or_none()
        if c and not c.name:
            c.name = m.name.strip()


async def rate_told(lead: Lead, rate: Optional[str], by) -> None:
    """A rate told to them, when it is not the one already on the lead."""
    told = (rate or "").strip()
    if told and told != lead.price_quoted:
        lead.price_quoted, lead.rate_on = told, today()
        await note(lead.id, by, "rate", f"Rate told: {told}")


def sale_out(s: Sale, who: dict, payments: Optional[list] = None) -> dict:
    out = {"id": str(s.id), "lead_id": str(s.lead_id), "amount": money_text(s.amount), "sale_on": s.sale_on.isoformat(),
           "products": s.products, "items": json.loads(s.items) if s.items else [], "quoted": s.quoted, "source": s.source, "closed_by": who.get(s.closed_by),
           "closed_by_id": str(s.closed_by) if s.closed_by else None,
           "received": money_text(s.received), "balance": money_text(s.amount - s.received),
           "payment_status": s.payment_status, "due_on": s.due_on.isoformat() if s.due_on else None, "note": s.note,
           "followup_on": s.followup_on.isoformat() if s.followup_on else None,
           "approval": s.approval, "decided_by": who.get(s.decided_by), "decided_at": iso(s.decided_at),
           "reject_reason": s.reject_reason, "created_at": iso(s.created_at), "order": order_out(s)}
    if payments is not None:
        out["payments"] = payments
    return out


def order_out(s: Sale) -> Optional[dict]:
    """Where the order is; none for a sale not approved yet, or from before orders were followed."""
    if s.approval != "approved" or not s.stage:
        return None
    day = lambda d: d.isoformat() if d else None
    return {"stage": s.stage, "on": day(s.stage_on), "due": day(s.stage_due), "note": s.stage_note, "ship_by": day(s.ship_by),
            "late_days": max((today() - s.stage_due).days, 0) if s.stage_due else 0,
            "transport": s.transport, "bilty_no": s.bilty_no, "boxes": s.boxes}


class LeadPatch(BaseModel):
    name: Optional[str] = Field(None, max_length=100)     # the main contact's name
    firm: Optional[str] = Field(None, max_length=200)
    industry: Optional[str] = Field(None, max_length=100)
    address: Optional[str] = Field(None, max_length=1000)
    city: Optional[str] = Field(None, max_length=100)
    source: Optional[str] = Field(None, max_length=100)
    product: Optional[str] = Field(None, max_length=200)
    quantity_value: Optional[str] = Field(None, max_length=200)
    price_quoted: Optional[str] = Field(None, max_length=200)   # a price told on the phone; calculator quotes are saved as quotes
    other_products: Optional[str] = Field(None, max_length=2000)
    customer_type: Optional[Literal["retail", "dealer"]] = None
    gstin: Optional[str] = Field(None, max_length=30)
    credit_days: Optional[int] = Field(None, ge=0, le=365)
    temperature: Optional[Literal["hot", "warm", "cold"]] = None
    next_followup_on: Optional[date] = None
    clear_followup: bool = False
    status: Optional[Literal["new", "interested", "followup", "not_interested"]] = None  # won: log a sale; lost: /lost
    assigned_to: Optional[UUID] = None                     # admins only


@router.patch("/{lead_id}")
async def edit_lead(lead_id: UUID, body: LeadPatch, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    changes = body.model_dump(exclude_unset=True)
    given = None
    if "gstin" in changes:
        changes["gstin"] = clean_gstin(body.gstin)
    if "assigned_to" in changes:
        auth.only_admin(current, "Only an admin can give a lead to someone else.")
        target = await session.get(StaffUser, body.assigned_to) if body.assigned_to else None
        if not target or not target.active:
            raise err(422, "Pick an active person to give the lead to.", "bad_person")
        if lead.assigned_to != target.id:
            lead.given_at = utcnow()   # their time to call it starts now
            given = target
            await note(lead.id, current.user.id, "given", f"Given to {target.name}")
        lead.assigned_to = target.id
    if "name" in changes:
        primary = (await session.execute(select(Contact).where(Contact.lead_id == lead.id, Contact.is_primary.is_(True)))).scalar_one_or_none()
        if primary:
            primary.name = (body.name or "").strip() or None
    if body.status and lead.status in followups.CLOSED_STATUSES:   # reopened: it is no longer lost
        lead.lost_reason = lead.lost_note = None
    told = (changes.get("price_quoted") or "").strip()
    if told and told != lead.price_quoted:
        lead.rate_on = today()
        await note(lead.id, current.user.id, "rate", f"Rate told: {told}")
    if "next_followup_on" in changes:
        lead.followup_time = None
    for k in EDITABLE:
        if k in changes:
            v = changes[k]
            setattr(lead, k, (v.strip() or None) if isinstance(v, str) else v)
    if (body.clear_followup or ("next_followup_on" in changes and not body.next_followup_on)) and lead.status in ("interested", "followup"):
        raise err(422, "Pick the next follow-up date, so this lead is not forgotten.", "followup_required")
    if body.clear_followup:
        lead.next_followup_on = None
    lead.updated_at = utcnow()
    await followups.track(lead, current.user.id)
    await audit(current.user.id, "lead_changed", "lead", lead.id,
                **{k: v for k, v in changes.items() if k not in ("name",)})
    cs = (await contacts_of([lead.id])).get(lead.id, [])
    if given and given.id != current.user.id:
        from . import notify
        await notify.tell([given.id], "lead", "A lead was given to you", notify.lead_name(lead, cs), f"/lead/{lead.id}")
    await session.commit()
    return lead_out(lead, cs, await names())


class ContactIn(BaseModel):
    phone: str = Field(..., min_length=1, max_length=40)
    name: Optional[str] = Field(None, max_length=100)


@router.post("/{lead_id}/contacts", status_code=201)
async def add_contact(lead_id: UUID, body: ContactIn, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    phone = clean_or_422(body.phone)
    existing = await find_by_phone(phone)
    if existing:
        cs = (await contacts_of([existing.id])).get(existing.id, [])
        raise err(409, "This number is already a lead." if existing.id != lead.id else "This number is already on this lead.",
                  "exists", match=match_out(existing, cs, await names(), current))
    c = Contact(lead_id=lead.id, name=(body.name or "").strip() or None, phone=phone,
                phone_display=phones.display(body.phone), is_primary=False, created_at=utcnow())
    session.add(c)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise err(409, "This number is already a lead.", "exists")
    await audit(current.user.id, "contact_added", "lead", lead.id)
    await session.commit()
    return contact_out(c)


@router.delete("/{lead_id}/contacts/{contact_id}")
async def remove_contact(lead_id: UUID, contact_id: UUID, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    c = await session.get(Contact, contact_id)
    if not c or c.lead_id != lead.id:
        raise err(404, "No such contact.", "not_found")
    if c.is_primary:
        raise err(409, "The main number cannot be removed. Add another number first and make it the main one.", "primary")
    await session.delete(c)
    await audit(current.user.id, "contact_removed", "lead", lead.id)
    await session.commit()
    return {"ok": True}


# ---------- admins ----------

class MergeIn(BaseModel):
    other_id: UUID


@router.post("/{lead_id}/merge")
async def merge(lead_id: UUID, body: MergeIn, current: Current = Depends(auth.admin)):
    """Two records for one customer: everything of the other one moves here, then the other is removed."""
    keep, other = await get_lead(lead_id, current), await get_lead(body.other_id, current)
    if keep.id == other.id:
        raise err(422, "Pick two different leads.", "same")
    await session.execute(update(Contact).where(Contact.lead_id == other.id).values(lead_id=keep.id, is_primary=False))
    await followups.close_all(other.id, current.user.id)
    for model in (Activity, Quote, Sale, Followup, Document, Sample):
        await session.execute(update(model).where(model.lead_id == other.id).values(lead_id=keep.id))
    for k in ("firm", "industry", "address", "city", "source", "product", "quantity_value", "price_quoted",
              "other_products", "customer_type", "gstin", "credit_days"):
        if getattr(keep, k) in (None, "") and getattr(other, k) not in (None, ""):
            setattr(keep, k, getattr(other, k))
    if other.last_contact_at and (not keep.last_contact_at or other.last_contact_at > keep.last_contact_at):
        keep.last_contact_at, keep.last_contact_by = other.last_contact_at, other.last_contact_by
    await session.delete(other)
    await session.flush()
    await followups.track(keep, current.user.id)
    await note(keep.id, current.user.id, "status", f"Merged with another record ({other.firm or 'no firm name'})")
    keep.updated_at = utcnow()
    await audit(current.user.id, "lead_merged", "lead", keep.id, merged=str(other.id))
    await session.commit()
    return {"ok": True, "id": str(keep.id)}


@router.delete("/{lead_id}")
async def remove_lead(lead_id: UUID, current: Current = Depends(auth.admin)):
    lead = await get_lead(lead_id, current)
    await audit(current.user.id, "lead_deleted", "lead", lead.id, firm=lead.firm)
    await session.delete(lead)
    await session.commit()
    return {"ok": True}


@router.get("/export/csv")
async def export(current: Current = Depends(auth.admin)):
    """Every lead as a spreadsheet, for an admin. Recorded in the audit log."""
    leads = (await session.execute(select(Lead).order_by(Lead.created_at))).scalars().all()
    cs, who = await contacts_of([l.id for l in leads]), await names()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "First Name", "Firm Name", "Phone", "Other Phones", "Industry Type", "Address of Firm", "City",
                "Source", "Sheet Type", "Sheet", "Requirement Product", "Quantity / Order Value", "Price Quoted (INR)", "Status", "Temperature",
                "Next Follow-up", "Lost Reason", "Other Products", "Assigned To", "Last Contact"])
    for l in leads:
        c = cs.get(l.id, [])
        w.writerow([cell(x) for x in (
            l.created_at.date().isoformat(), c[0].name if c else "", l.firm or "", c[0].phone_display if c else "",
            " / ".join(x.phone_display for x in c[1:]), l.industry or "", l.address or "", l.city or "",
            l.source or "", l.sheet_type or "", l.sheet or "", l.product or "", l.quantity_value or "", l.price_quoted or "", l.status,
            l.temperature or "", l.next_followup_on.isoformat() if l.next_followup_on else "", l.lost_reason or "",
            l.other_products or "", who.get(l.assigned_to, ""), iso(l.last_contact_at) or "")])
    await audit(current.user.id, "leads_exported", "lead", None, count=len(leads))
    await session.commit()
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="leads-{today().isoformat()}.csv"'})


async def move_leads(from_user: UUID, to_user: Optional[UUID]) -> int:
    """When a person is archived: their leads go to another person (or to no one, for an admin to assign)."""
    res = await session.execute(update(Lead).where(Lead.assigned_to == from_user).values(assigned_to=to_user, given_at=None, updated_at=utcnow()))
    return res.rowcount or 0
