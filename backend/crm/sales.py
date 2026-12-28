"""Money: calculator quotes saved to a lead, sales closed (amount before GST), payments received against them, the
pending list by age, a lead marked lost with its reason, and the admins' reports."""
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from ..database import session
from ..quotes.schemas import QuoteRequest
from ..quotes.service import QuoteService, inr
from . import auth, followups, notify, options, orders
from .auth import Current, audit, utcnow
from .common import IST, err, iso, money_text, parse_money, today
from .leads import Missing, contacts_of, fill_missing, get_lead, lead_out, names, note, sale_out
from .models import Activity, Lead, Payment, Quote, Sale, StaffUser

router = APIRouter(prefix="/crm", tags=["crm"])


def rs(x) -> str:
    """An amount for a note or message: ₹1,200, or ₹1,200.50 when there are paise."""
    t = inr(x)
    return t[:-3] if t.endswith(".00") else t


PAISA = Decimal("0.01")


# ---------- quotes ----------

@router.post("/leads/{lead_id}/quotes", status_code=201)
async def save_quote(lead_id: UUID, body: QuoteRequest, current: Current = Depends(auth.staff)):
    """Work the quote out again on the server (never trust a price sent by the page) and keep it on the lead."""
    lead = await get_lead(lead_id, current)
    result = await QuoteService().quote(body)
    total = result.get("total") or {}
    q = Quote(lead_id=lead.id, user_id=current.user.id, title=result["title"][:255], tier=result["tier"][:20],
              unit_price=f"{result['unit']['price']} per {result['unit']['name']}"[:40],
              quantity=(total.get("quantity") or None) and total["quantity"][:255],
              amount=parse_money(total.get("goods")), freight=parse_money(total.get("freight")),
              request=body.model_dump_json(), created_at=utcnow())
    session.add(q)
    await session.flush()
    lead.price_quoted, lead.rate_on = q.unit_price, today()
    lead.updated_at = utcnow()
    await note(lead.id, current.user.id, "quote", q.title, ref_id=q.id)
    await audit(current.user.id, "quote_saved", "lead", lead.id, quote=str(q.id))
    await session.commit()
    return {"quote": {"id": str(q.id), "title": q.title, "tier": q.tier, "unit_price": q.unit_price, "quantity": q.quantity,
                      "amount": money_text(q.amount), "freight": money_text(q.freight)}, "result": result}


# ---------- sales ----------

def status_of(amount: Decimal, received: Decimal) -> str:
    return "received" if received >= amount else "part" if received > 0 else "pending"


class ItemIn(BaseModel):
    what: str = Field(..., min_length=1, max_length=200)                      # "57 mm x 15 m, 55 gsm"
    quantity: Decimal = Field(..., gt=0, le=Decimal("10000000"), decimal_places=2)
    unit: str = Field("roll", max_length=20)
    rate: Decimal = Field(..., gt=0, le=Decimal("10000000"), decimal_places=2)   # before GST
    quote_id: Optional[UUID] = None                                          # the saved quote it came from


async def ordered(items: list[ItemIn], lead: Lead) -> list[dict]:
    """What was ordered, each line with the price quoted for it (read from the saved quote, not from the page)."""
    ids = [i.quote_id for i in items if i.quote_id]
    quotes = {q.id: q for q in (await session.execute(select(Quote).where(Quote.id.in_(ids), Quote.lead_id == lead.id))).scalars()} if ids else {}
    if set(ids) - set(quotes):
        raise err(422, "That quote is not on this lead.", "bad_quote")
    out = []
    for i in items:
        if not i.what.strip():
            raise err(422, "Say what was ordered on each line.", "what_required")
        out.append({"what": i.what.strip(), "quantity": f"{i.quantity.normalize():f}", "unit": i.unit.strip() or "roll", "rate": money_text(i.rate),
                    "amount": money_text((i.rate * i.quantity).quantize(PAISA)), "quoted": quotes[i.quote_id].unit_price if i.quote_id else None})
    return out


class SaleIn(BaseModel):
    amount: Optional[Decimal] = Field(None, gt=0, le=Decimal("100000000"))   # before GST; or the items added up, or from the quote
    items: list[ItemIn] = Field(default_factory=list, max_length=15)
    missing: Optional[Missing] = None
    quote_id: Optional[UUID] = None
    sale_on: Optional[date] = None                                           # default today
    products: Optional[str] = Field(None, max_length=255)
    payment: Literal["received", "part", "pending"] = "pending"
    received: Optional[Decimal] = Field(None, ge=0, le=Decimal("100000000"))  # with "part"
    credit_days: Optional[int] = Field(None, ge=0, le=365)                     # saved on the lead for next time
    note: Optional[str] = Field(None, max_length=2000)
    followup_on: Optional[date] = None                                       # the after-sale call; default a week on
    ship_by: Optional[date] = None                                           # the day promised to the customer


@router.post("/leads/{lead_id}/sales", status_code=201)
async def add_sale(lead_id: UUID, body: SaleIn, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    quote = None
    if body.quote_id:
        quote = await session.get(Quote, body.quote_id)
        if not quote or quote.lead_id != lead.id:
            raise err(422, "That quote is not on this lead.", "bad_quote")
    items = await ordered(body.items, lead)
    amount = body.amount or sum((Decimal(i["amount"]) for i in items), Decimal("0")) or (quote.amount if quote else None)
    if not amount:
        raise err(422, "Enter the sale amount before GST.", "amount_required")
    if amount > 100_000_000:
        raise err(422, "That amount is too big. Check the quantity and rate.", "too_big")
    amount = Decimal(amount).quantize(PAISA)
    sale_on = body.sale_on or today()
    if sale_on > today():
        raise err(422, "The sale date is in the future.", "bad_date")
    if body.followup_on and not today() < body.followup_on <= today() + timedelta(days=366):
        raise err(422, "Pick an after-sale follow-up date after today.", "bad_date")
    if body.ship_by and not sale_on <= body.ship_by <= today() + timedelta(days=366):
        raise err(422, "The day promised for shipping cannot be before the sale.", "bad_date")
    if body.payment == "received":
        received = amount
    elif body.payment == "part":
        received = Decimal(body.received or 0).quantize(PAISA)
        if not 0 < received < amount:
            raise err(422, "For a part payment, enter how much was received (less than the amount).", "bad_received")
    else:
        received = Decimal("0")
    await fill_missing(lead, body.missing)
    if body.credit_days is not None:
        lead.credit_days = body.credit_days
    credit = lead.credit_days or 0
    approved = current.is_admin
    now = utcnow()
    s = Sale(lead_id=lead.id, closed_by=current.user.id, amount=amount, sale_on=sale_on,
             products=(body.products or "").strip() or ", ".join(i["what"] for i in items)[:255] or (quote.title[:255] if quote else lead.product),
             items=json.dumps(items, ensure_ascii=False) if items else None, quoted=lead.price_quoted,
             source=lead.source, quote_id=quote.id if quote else None, received=received,
             payment_status=status_of(amount, received),
             due_on=None if received >= amount else sale_on + timedelta(days=credit),
             note=(body.note or "").strip() or None, created_at=now, followup_on=body.followup_on, ship_by=body.ship_by,
             approval="approved" if approved else "pending",
             decided_by=current.user.id if approved else None, decided_at=now if approved else None)
    session.add(s)
    await session.flush()
    if received > 0:
        session.add(Payment(sale_id=s.id, user_id=current.user.id, amount=received, received_on=sale_on, created_at=now))
    lead.no_answer_count = 0
    lead.last_contact_at, lead.last_contact_by = now, current.user.id
    lead.updated_at = now
    if approved:
        await won(lead, s)
    await followups.track(lead, current.user.id, contact=True)   # the sale is contact: the open follow-up is done
    if approved:
        await note(lead.id, current.user.id, "sale", f"Sale {rs(amount)} before GST", ref_id=s.id)
    else:
        await note(lead.id, current.user.id, "sale", f"Sale {rs(amount)} before GST, sent for approval", ref_id=s.id)
    await audit(current.user.id, "sale_added" if approved else "sale_requested", "sale", s.id, lead=str(lead.id),
                amount=str(amount), payment=s.payment_status)
    if not approved:
        await notify.tell(await notify.admins(), "approve", f"Sale to approve: {rs(amount)}",
                          f"{notify.lead_name(lead, (await contacts_of([lead.id])).get(lead.id, []))}, by {current.user.name}", f"/lead/{lead.id}")
    await session.commit()
    return sale_out(s, await names())


async def won(lead: Lead, s: Sale) -> None:
    """An approved sale makes the lead a customer, with an after-sale follow-up (a week on, or the date picked).
    Money still owed shows under Payments pending with its due date."""
    lead.lost_reason = lead.lost_note = None
    lead.status, lead.temperature = "won", "hot"
    lead.next_followup_on, lead.followup_time = followups.after_sale_date(s.sale_on, s.followup_on), None
    orders.start(s)
    await orders.finish_earlier(s)
    lead.updated_at = utcnow()


# ---------- approving sales (admins) ----------

async def pending_sale(sale_id: UUID) -> Sale:
    s = await session.get(Sale, sale_id)
    if not s:
        raise err(404, "No such sale.", "not_found")
    if s.approval != "pending":
        raise err(409, "This sale was already " + ("approved." if s.approval == "approved" else "rejected."), "decided")
    return s


class ApproveIn(BaseModel):
    amount: Optional[Decimal] = Field(None, gt=0, le=Decimal("100000000"))   # to correct the amount before approving


@router.post("/sales/{sale_id}/approve")
async def approve(sale_id: UUID, body: ApproveIn, current: Current = Depends(auth.admin)):
    s = await pending_sale(sale_id)
    lead = await session.get(Lead, s.lead_id)
    old = s.amount
    if body.amount is not None:
        amount = Decimal(body.amount).quantize(PAISA)
        if amount < s.received:
            raise err(422, f"{rs(s.received)} is already received; the amount cannot be less.", "below_received")
        s.amount = amount
        s.payment_status = status_of(s.amount, s.received)
        s.due_on = None if s.received >= s.amount else s.sale_on + timedelta(days=lead.credit_days or 0)
    s.approval, s.decided_by, s.decided_at = "approved", current.user.id, utcnow()
    await won(lead, s)
    await followups.track(lead, current.user.id, close_as="closed")
    changed = f" (amount changed from {rs(old)})" if s.amount != old else ""
    await note(lead.id, current.user.id, "sale", f"Sale {rs(s.amount)} approved{changed}", ref_id=s.id)
    await audit(current.user.id, "sale_approved", "sale", s.id, amount=str(s.amount), **({"was": str(old)} if changed else {}))
    await decided(s, lead, current, f"Sale approved: {rs(s.amount)}", None)
    await session.commit()
    return sale_out(s, await names())


async def decided(s: Sale, lead: Lead, current: Current, title: str, why: Optional[str]) -> None:
    """Tell whoever sent the sale."""
    if s.closed_by and s.closed_by != current.user.id:
        name = notify.lead_name(lead, (await contacts_of([lead.id])).get(lead.id, []))
        await notify.tell([s.closed_by], "decided", title, f"{name}. {why}" if why else name, f"/lead/{lead.id}")


class RejectIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=300)


@router.post("/sales/{sale_id}/reject")
async def reject(sale_id: UUID, body: RejectIn, current: Current = Depends(auth.admin)):
    s = await pending_sale(sale_id)
    s.approval, s.decided_by, s.decided_at = "rejected", current.user.id, utcnow()
    s.reject_reason = body.reason.strip()
    await note(s.lead_id, current.user.id, "sale", f"Sale {rs(s.amount)} not approved: {s.reject_reason}", ref_id=s.id)
    await audit(current.user.id, "sale_rejected", "sale", s.id, reason=s.reject_reason)
    await decided(s, await session.get(Lead, s.lead_id), current, f"Sale not approved: {rs(s.amount)}", s.reject_reason)
    await session.commit()
    return sale_out(s, await names())


@router.delete("/sales/{sale_id}")
async def withdraw(sale_id: UUID, current: Current = Depends(auth.staff)):
    """Take back a request still waiting (entered by mistake): by the person who sent it, or an admin."""
    s = await pending_sale(sale_id)
    if not auth.owns(current, s.closed_by):
        raise err(404, "No such sale.", "not_found")
    await note(s.lead_id, current.user.id, "sale", f"Sale request of {rs(s.amount)} withdrawn")
    await audit(current.user.id, "sale_withdrawn", "sale", s.id, amount=str(s.amount))
    await session.delete(s)
    await session.commit()
    return {"ok": True}


def customer(l: Lead, cs: dict) -> dict:
    """Who bought and where it goes: the firm, the first contact's name and phone (a sale with no firm still names someone), the address."""
    c = cs.get(l.id, [])
    return {"firm": l.firm, "name": c[0].name if c else None, "phone": c[0].phone if c else None, "address": l.address, "city": l.city}


@router.get("/sales/requests")
async def requests(current: Current = Depends(auth.staff)):
    """Admins: every request waiting. Staff: their own waiting, and those decided in the last 30 days."""
    q = select(Sale, Lead).join(Lead, Lead.id == Sale.lead_id)
    q = auth.own_rows(q, Sale.closed_by, current)
    if current.is_admin:
        q = q.where(Sale.approval == "pending")
    else:
        since = utcnow() - timedelta(days=30)
        q = q.where((Sale.approval == "pending") | ((Sale.approval != "pending") & (Sale.decided_at >= since)))
    rows = (await session.execute(q.order_by(Sale.created_at))).all()
    who = await names()
    cs = await contacts_of(list({l.id for _, l in rows}))
    return {"sales": [{**sale_out(s, who), **customer(l, cs)} for s, l in rows]}


class PaymentIn(BaseModel):
    amount: Optional[Decimal] = Field(None, gt=0, le=Decimal("100000000"))   # empty: the whole balance
    received_on: Optional[date] = None


async def sale_for(sale_id: UUID, current: Current) -> Sale:
    s = await session.get(Sale, sale_id)
    if not s:
        raise err(404, "No such sale.", "not_found")
    await get_lead(s.lead_id, current)   # staff: only sales of their own leads
    return s


@router.post("/sales/{sale_id}/payments", status_code=201)
async def add_payment(sale_id: UUID, body: PaymentIn, current: Current = Depends(auth.staff)):
    s = await sale_for(sale_id, current)
    if s.approval != "approved":
        raise err(409, "Payments are added once the sale is approved.", "not_approved")
    balance = s.amount - s.received
    if balance <= 0:
        raise err(409, "This sale is fully paid.", "paid")
    amount = Decimal(body.amount or balance).quantize(PAISA)
    if amount > balance:
        raise err(422, f"That is more than the balance of {rs(balance)}.", "too_much")
    on = body.received_on or today()
    if on > today():
        raise err(422, "The date is in the future.", "bad_date")
    session.add(Payment(sale_id=s.id, user_id=current.user.id, amount=amount, received_on=on, created_at=utcnow()))
    s.received += amount
    s.payment_status = status_of(s.amount, s.received)
    if s.payment_status == "received":
        s.due_on = None
    await note(s.lead_id, current.user.id, "payment", f"Payment {rs(amount)} received", ref_id=s.id)
    await audit(current.user.id, "payment_added", "sale", s.id, amount=str(amount))
    await session.commit()
    return sale_out(s, await names())


def scoped(q, current: Current):
    return auth.own_rows(q, Lead.assigned_to, current)


@router.get("/sales")
async def list_sales(current: Current = Depends(auth.staff), month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$")):
    """Sales of a month (default this month, by the Indian date)."""
    t = today()
    start = date(int(month[:4]), int(month[5:]), 1) if month else t.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    q = scoped(select(Sale, Lead).join(Lead, Lead.id == Sale.lead_id), current).where(Sale.sale_on >= start, Sale.sale_on < end, Sale.approval == "approved")
    rows = (await session.execute(q.order_by(Sale.sale_on.desc(), Sale.created_at.desc()))).all()
    who = await names()
    cs = await contacts_of(list({l.id for _, l in rows}))
    total = sum((s.amount for s, _ in rows), Decimal("0"))
    return {"month": start.strftime("%Y-%m"), "amount": money_text(total), "count": len(rows),
            "sales": [{**sale_out(s, who), **customer(l, cs)} for s, l in rows]}


@router.get("/payments/pending")
async def pending(current: Current = Depends(auth.staff)):
    """Unpaid balances, oldest first, in age buckets from the sale date: 0-30, 31-60 and over 60 days."""
    q = scoped(select(Sale, Lead).join(Lead, Lead.id == Sale.lead_id), current).where(Sale.payment_status != "received", Sale.approval == "approved")
    rows = (await session.execute(q.order_by(Sale.sale_on))).all()
    t, who = today(), await names()
    cs = await contacts_of(list({l.id for _, l in rows}))
    buckets = {"0_30": Decimal("0"), "31_60": Decimal("0"), "60_plus": Decimal("0")}
    out = []
    for s, l in rows:
        age = (t - s.sale_on).days
        key = "0_30" if age <= 30 else "31_60" if age <= 60 else "60_plus"
        bal = s.amount - s.received
        buckets[key] += bal
        out.append({**sale_out(s, who), **customer(l, cs), "age_days": age, "bucket": key,
                    "overdue": bool(s.due_on and s.due_on < t)})
    return {"total": money_text(sum(buckets.values(), Decimal("0"))),
            "buckets": {k: money_text(v) for k, v in buckets.items()}, "sales": out}


# ---------- lost ----------

class LostIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=100)
    note: Optional[str] = Field(None, max_length=2000)


@router.post("/leads/{lead_id}/lost")
async def mark_lost(lead_id: UUID, body: LostIn, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    if body.reason not in await options.values("lost_reason"):
        raise err(422, "Pick a reason from the list.", "bad_reason")
    lead.status, lead.lost_reason = "lost", body.reason
    lead.lost_note = (body.note or "").strip() or None
    lead.temperature, lead.next_followup_on, lead.followup_time = "cold", None, None
    lead.updated_at = utcnow()
    await followups.track(lead, current.user.id)
    await note(lead.id, current.user.id, "status", f"Lost: {body.reason}" + (f". {lead.lost_note}" if lead.lost_note else ""))
    await audit(current.user.id, "lead_lost", "lead", lead.id, reason=body.reason)
    await session.commit()
    return lead_out(lead, (await contacts_of([lead.id])).get(lead.id, []), await names())


# ---------- reports (admins) ----------

def month_of(raw: Optional[str], t: date) -> date:
    """The first day of the month asked for (YYYY-MM), or of this month. Not after this month."""
    if not raw:
        return t.replace(day=1)
    try:
        m = date(int(raw[:4]), int(raw[5:7]), 1)
    except ValueError:
        raise err(422, "Pick a month.", "bad_month")
    if m > t.replace(day=1):
        raise err(422, "That month has not started yet.", "bad_month")
    return m


def month_range(month0: date):
    """The month's first and next month's first day, and the same two moments in UTC (times are stored in UTC)."""
    nxt = (month0 + timedelta(days=32)).replace(day=1)
    utc = lambda d: datetime.combine(d, time(0, 0), tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)
    return month0, nxt, utc(month0), utc(nxt)


COUNTED = ("call", "visit", "whatsapp", "meeting")


async def team_month(month0: date, t: date, staff: list, all_sales: list) -> dict:
    """What each person did in a month (Indian dates): calls, visits, WhatsApps and meetings logged, leads added and
    sales approved in that month; and, as of now, sales waiting for approval and follow-ups late. With a total.
    staff: every staff row; all_sales: approved sales of the month and every pending one (the caller loads them)."""
    d0, d1, since, until = month_range(month0)
    people = sorted((u for u in staff if u.active), key=lambda u: u.name)
    blank = lambda: {"call": 0, "visit": 0, "whatsapp": 0, "meeting": 0, "leads_added": 0, "sales_amount": Decimal("0"),
                     "sales_count": 0, "waiting": 0, "late_followups": 0}
    rows = {u.id: {"id": str(u.id), "name": u.name, "kind": u.kind, **blank()} for u in people}
    acts = await session.execute(select(Activity.user_id, Activity.kind, func.count()).where(
        Activity.state == "done", Activity.done_at >= since, Activity.done_at < until, Activity.kind.in_(COUNTED)
    ).group_by(Activity.user_id, Activity.kind))
    for uid, kind, n in acts.all():
        if uid in rows:
            rows[uid][kind] = n
    for uid, n in (await session.execute(select(Lead.created_by, func.count()).where(Lead.created_at >= since, Lead.created_at < until)
                                         .group_by(Lead.created_by))).all():
        if uid in rows:
            rows[uid]["leads_added"] = n
    for s in all_sales:
        if s.closed_by not in rows:
            continue
        if s.approval == "approved" and d0 <= s.sale_on < d1:
            rows[s.closed_by]["sales_amount"] += s.amount
            rows[s.closed_by]["sales_count"] += 1
        elif s.approval == "pending":
            rows[s.closed_by]["waiting"] += 1
    for uid, n in (await session.execute(select(Lead.assigned_to, func.count()).where(
            Lead.next_followup_on < t, Lead.status.not_in(("lost", "not_interested"))).group_by(Lead.assigned_to))).all():
        if uid in rows:
            rows[uid]["late_followups"] = n
    fu = await followups.stats(d0, d1)
    out = sorted(rows.values(), key=lambda r: (-r["sales_amount"], r["name"]))
    total = blank()
    for r in out:
        for k in total:
            total[k] += r[k]
        r["sales_amount"] = money_text(r["sales_amount"])
        r["followups"] = fu.get(UUID(r["id"]), followups.blank())
    total["sales_amount"] = money_text(total["sales_amount"])
    total["followups"] = followups.blank()
    for c in fu.values():   # everyone's, archived people and leads with no owner included
        for k in c:
            total["followups"][k] += c[k]
    return {"month": month0.strftime("%Y-%m"), "people": out, "total": total}


@router.get("/reports")
async def reports(current: Current = Depends(auth.admin), months: int = Query(6, ge=1, le=24),
                  month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$")):
    """Sales by person, by source and by month; leads lost by reason; what is pending."""
    t = today()
    start = t.replace(day=1)
    for _ in range(months - 1):
        start = (start - timedelta(days=1)).replace(day=1)
    staff = (await session.execute(select(StaffUser))).scalars().all()
    who = {u.id: u.name for u in staff}
    month0 = month_of(month, t)
    d0, d1, _, _ = month_range(month0)
    # one trip for every sale the page needs: approved ones in the range or the chosen month, unpaid ones, pending ones
    loaded = (await session.execute(select(Sale).where(or_(
        and_(Sale.approval == "approved", or_(Sale.sale_on >= min(start, d0), Sale.payment_status != "received")),
        Sale.approval == "pending")))).scalars().all()
    sales = [s for s in loaded if s.approval == "approved" and s.sale_on >= start]

    def add(d: dict, key, amount):
        e = d.setdefault(key, {"amount": Decimal("0"), "count": 0})
        e["amount"] += amount
        e["count"] += 1

    by_person, by_source, by_month = {}, {}, {}
    for s in sales:
        add(by_person, who.get(s.closed_by, "—"), s.amount)
        add(by_source, s.source or "Not set", s.amount)
        add(by_month, s.sale_on.strftime("%Y-%m"), s.amount)
    lost, statuses = {}, {}
    for st, reason, n in (await session.execute(select(Lead.status, Lead.lost_reason, func.count())
                                                .group_by(Lead.status, Lead.lost_reason))).all():
        statuses[st] = statuses.get(st, 0) + n
        if st in followups.CLOSED_STATUSES:
            lost[reason or "Not set"] = lost.get(reason or "Not set", 0) + n
    owed = [(s.amount, s.received) for s in loaded if s.approval == "approved" and s.payment_status != "received"]

    def rows(d: dict, sort_key=None):
        items = sorted(d.items(), key=sort_key or (lambda kv: -kv[1]["amount"]))
        return [{"key": k, "amount": money_text(v["amount"]), "count": v["count"]} for k, v in items]

    team = await team_month(month0, t, staff, loaded)
    return {"from": start.isoformat(), "to": t.isoformat(), "team": team,
            "sales_total": money_text(sum((s.amount for s in sales), Decimal("0"))), "sales_count": len(sales),
            "by_person": rows(by_person), "by_source": rows(by_source), "by_month": rows(by_month, lambda kv: kv[0]),
            "lost_by_reason": [{"key": k, "count": v} for k, v in sorted(lost.items(), key=lambda kv: -kv[1])],
            "leads_by_status": statuses,
            "pending_total": money_text(sum((a - r for a, r in owed), Decimal("0")))}


@router.get("/reports/person/{staff_id}")
async def person_report(staff_id: UUID, current: Current = Depends(auth.admin),
                        month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$")):
    """One person in one month: what they logged and how it went, their leads, their sales and payments, the last six
    months of their sales, and their latest calls and visits."""
    u = await session.get(StaffUser, staff_id)
    if not u:
        raise err(404, "No such person.", "not_found")
    t = today()
    month0 = month_of(month, t)
    d0, d1, since, until = month_range(month0)
    in_month = (Activity.user_id == u.id, Activity.state == "done", Activity.done_at >= since, Activity.done_at < until)

    kinds = {k: 0 for k in COUNTED}
    outcomes: dict = {}
    days: dict = {}
    located = 0
    for a in (await session.execute(select(Activity).where(*in_month, Activity.kind.in_(COUNTED)))).scalars():
        kinds[a.kind] = kinds.get(a.kind, 0) + 1
        if a.outcome:
            outcomes[a.outcome] = outcomes.get(a.outcome, 0) + 1
        if a.lat is not None:
            located += 1
        day = a.done_at.replace(tzinfo=timezone.utc).astimezone(IST).date().isoformat()
        days[day] = days.get(day, 0) + 1
    lost: dict = {}
    for remark, in (await session.execute(select(Activity.remark).where(*in_month, Activity.kind == "status",
                                                                         Activity.remark.like("Lost:%")))).all():
        reason = remark[5:].split(".")[0].strip() or "Not set"
        lost[reason] = lost.get(reason, 0) + 1

    statuses: dict = {}
    for st, n in (await session.execute(select(Lead.status, func.count()).where(Lead.assigned_to == u.id)
                                        .group_by(Lead.status))).all():
        statuses[st] = n
    open_q = (Lead.assigned_to == u.id, Lead.status.not_in(("lost", "not_interested")))
    late = (await session.execute(select(func.count()).select_from(Lead).where(*open_q, Lead.next_followup_on < t))).scalar_one()
    due = (await session.execute(select(func.count()).select_from(Lead).where(*open_q, Lead.next_followup_on == t))).scalar_one()
    added = (await session.execute(select(func.count()).select_from(Lead).where(
        Lead.created_by == u.id, Lead.created_at >= since, Lead.created_at < until))).scalar_one()

    mine = (await session.execute(select(Sale).where(Sale.closed_by == u.id))).scalars().all()
    month_sales = [x for x in mine if x.approval == "approved" and d0 <= x.sale_on < d1]
    amount = sum((x.amount for x in month_sales), Decimal("0"))
    waiting = [x for x in mine if x.approval == "pending"]
    rejected = [x for x in mine if x.approval == "rejected" and x.decided_at and since <= x.decided_at < until]
    owed = sum((x.amount - x.received for x in mine if x.approval == "approved" and x.payment_status != "received"), Decimal("0"))
    received = (await session.execute(select(func.coalesce(func.sum(Payment.amount), 0)).join(Sale, Sale.id == Payment.sale_id).where(
        Sale.closed_by == u.id, Payment.received_on >= d0, Payment.received_on < d1))).scalar_one()

    trend = []
    m = month0
    for _ in range(6):
        a0, a1, _s, _u = month_range(m)
        got = [x for x in mine if x.approval == "approved" and a0 <= x.sale_on < a1]
        trend.append({"month": m.strftime("%Y-%m"), "amount": money_text(sum((x.amount for x in got), Decimal("0"))), "count": len(got)})
        m = (m - timedelta(days=1)).replace(day=1)
    trend.reverse()

    recent_rows = (await session.execute(select(Activity, Lead).join(Lead, Lead.id == Activity.lead_id).where(
        Activity.user_id == u.id, Activity.state == "done", Activity.kind.in_(COUNTED)
    ).order_by(Activity.done_at.desc()).limit(15))).all()
    cs = await contacts_of(list({l.id for _a, l in recent_rows}))

    def lead_name(l: Lead) -> str:
        c = cs.get(l.id) or []
        return l.firm or (c[0].name if c and c[0].name else None) or (c[0].phone if c else "No name")

    return {
        "person": {"id": str(u.id), "name": u.name, "kind": u.kind, "login": u.login, "email": u.email, "active": u.active},
        "month": month0.strftime("%Y-%m"),
        "activity": {**kinds, "total": sum(kinds.values()), "outcomes": outcomes, "with_location": located,
                     "active_days": len(days), "by_day": [{"day": k, "count": v} for k, v in sorted(days.items())]},
        "leads": {"added": added, "by_status": statuses, "total": sum(statuses.values()), "late_followups": late,
                  "due_today": due, "lost": [{"key": k, "count": v} for k, v in sorted(lost.items(), key=lambda kv: -kv[1])]},
        "sales": {"amount": money_text(amount), "count": len(month_sales),
                  "average": money_text(amount / len(month_sales)) if month_sales else money_text(0),
                  "waiting_amount": money_text(sum((x.amount for x in waiting), Decimal("0"))), "waiting_count": len(waiting),
                  "rejected_count": len(rejected), "received_in_month": money_text(Decimal(str(received))), "owed": money_text(owed)},
        "followups": (await followups.stats(d0, d1, owner=u.id)).get(u.id, followups.blank()),
        "trend": trend,
        "recent": [{"id": str(a.id), "lead_id": str(l.id), "lead": lead_name(l),
                    "kind": a.kind, "outcome": a.outcome, "remark": a.remark, "at": iso(a.done_at)} for a, l in recent_rows],
    }
