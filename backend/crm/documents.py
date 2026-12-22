"""Quotations and proforma invoices for a lead, as PDFs.

A line is a quote saved from the calculator: its size, quantity and price come from the server's own numbers, never from
the page. Staff may lower a price, but not below the lowest the office allows; admins may set any price and add lines by
hand. The firm's details and terms are fixed in this file. The bank account comes only from the
environment (BANK_...): never in this code, the database or a page; it is put on a proforma as its PDF is drawn.

Everything else printed is kept with the document (Document.data), so the PDF made later is the one the customer was sent."""
import asyncio
import json
import os
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..database import session
from ..models import PricingSetting
from ..quotes.schemas import QuoteRequest
from ..quotes.service import QuoteService, inr, money, plain
from . import auth, followups
from .auth import Current, audit, utcnow
from .common import err, money_text, parse_money, today
from .leads import contacts_of, document_out, get_lead, names, note
from .models import Document, Lead, Quote
from .options import HSN_OF
from .pdf import plural, render

router = APIRouter(prefix="/crm", tags=["crm"])

NAME = {"quotation": "Quotation", "proforma": "Delivery challan / Proforma invoice"}
SHORT = {"quotation": "Quotation", "proforma": "Proforma invoice"}     # in the CRM and as the file's name
PREFIX = {"quotation": "QT", "proforma": "PI"}
PRODUCT = {"thermal": "Thermal paper rolls", "labels": "Labels", "ribbon": "Wax ribbon", "butter": "Butter paper",
           "computer": "Computer paper"}
FOLLOW_DAYS = 3   # a lead sent a document with no follow-up date gets one this many days on

# GST state codes: the first two digits of a GSTIN
STATES = {
    "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh", "05": "Uttarakhand",
    "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim",
    "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur", "15": "Mizoram", "16": "Tripura", "17": "Meghalaya",
    "18": "Assam", "19": "West Bengal", "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh",
    "24": "Gujarat", "26": "Dadra and Nagar Haveli and Daman and Diu", "27": "Maharashtra", "29": "Karnataka", "30": "Goa",
    "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu", "34": "Puducherry", "35": "Andaman and Nicobar Islands",
    "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh",
}


def good_gstin(g: str) -> bool:
    """15 characters in the GST pattern, with the right last (check) character: a mistyped one is caught."""
    if not re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", g) or g[:2] not in STATES:
        return False
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    total = 0
    for i, ch in enumerate(g[:14]):
        n = chars.index(ch) * (1 + i % 2)
        total += n // 36 + n % 36
    return chars[-total % 36] == g[14]


# ---------- the firm's details (admins) ----------

GSTIN = "03ABMPD5870E1ZW"


def seller() -> dict:
    """Who every quotation and proforma is from. Fixed: no screen changes it. The address and phone may be set in the
    environment; the rest, and what is used without them, is what the website shows."""
    return {"name": "A B Traders", "gstin": GSTIN, "email": "info@thermalpaperlabels.com", "website": "www.thermalpaperlabels.com",
            "address": os.getenv("FIRM_ADDRESS", "").strip() or "Samrala Chowk, Near Perfect Marriage Palace, Ludhiana - 141008, Punjab",
            "phone": os.getenv("FIRM_PHONE", "").strip() or "+91 97793 46288"}


# what every new one says. Fixed here for now; one term on each line of TERMS
INTRO = "Thank you for your valued enquiry. We are pleased to offer the following products as per your requirements."
CLOSING = "We assure you of quality products and reliable service. We look forward to your valued purchase order."
TERMS = [
    "Delivery and payment terms: as mutually agreed.",
]
FOOT = "Subject to Ludhiana jurisdiction"      # at the foot of a proforma
VALID_DAYS: Optional[int] = None               # a number prints "Valid till"


def bank() -> tuple[Optional[dict], str]:
    """The account customers pay to, from the environment, and what is wrong with it, if anything. Details that do not
    look right are never printed: money sent to a mistyped account is hard to get back."""
    env = {k: os.getenv(f"BANK_{k.upper()}", "").strip() for k in ("account_name", "name", "account_no", "ifsc", "upi")}
    no, ifsc = env["account_no"].replace(" ", ""), env["ifsc"].upper().replace(" ", "")
    if not (no or ifsc or env["upi"]):
        return None, "BANK_ACCOUNT_NO and BANK_IFSC are not set."
    if (no or ifsc) and not re.fullmatch(r"\d{9,18}", no):
        return None, "BANK_ACCOUNT_NO must be 9 to 18 digits."
    if (no or ifsc) and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", ifsc):
        return None, "BANK_IFSC must be 11 characters, like ABCD0123456."
    if env["upi"] and not re.fullmatch(r"[\w.\-]+@[\w.\-]+", env["upi"]):
        return None, "BANK_UPI must look like name@bank."
    return {"account_name": env["account_name"], "bank": env["name"], "account_no": no, "ifsc": ifsc, "upi": env["upi"]}, ""


@router.get("/documents/setup")
async def setup(current: Current = Depends(auth.staff)):
    """For the form that makes a document. Admins are told what is wrong with the bank details, never what they are."""
    b, problem = bank()
    return {"states": [{"id": k, "name": v} for k, v in sorted(STATES.items(), key=lambda x: x[1])],
            "has_bank": b is not None, "bank_problem": problem if current.is_admin else ""}


# ---------- making one ----------

class LineIn(BaseModel):
    quote_id: Optional[UUID] = None                                         # a saved quote; or, for admins, by hand:
    title: str = Field("", max_length=200)                                  # what the PDF calls it; empty: the product's name
    detail: str = Field("", max_length=600)                                 # by hand: one a line, "Size: 100 mm × 75 mm"
    unit: str = Field("", max_length=20)
    quantity: Optional[Decimal] = Field(None, gt=0, le=10_000_000, decimal_places=2)
    hsn: Optional[str] = Field(None, max_length=10, pattern=r"^(\d{4,8})?$")    # not sent: the product's own
    rate: Optional[Decimal] = Field(None, gt=0, le=10_000_000, decimal_places=2)   # empty: the quote's own price


class BuyerIn(BaseModel):
    firm: str = Field("", max_length=200)
    name: str = Field("", max_length=100)
    dept: str = Field("", max_length=100)
    address: str = Field("", max_length=500)
    city: str = Field("", max_length=100)
    gstin: str = Field("", max_length=20)
    state: str = Field("", max_length=2)

    @field_validator("*", mode="before")
    @classmethod
    def tidy(cls, v):
        return v.strip() if isinstance(v, str) else v


class DocumentIn(BaseModel):
    kind: Literal["quotation", "proforma"]
    lines: list[LineIn] = Field(..., min_length=1, max_length=25)
    freight: Decimal = Field(Decimal("0"), ge=0, le=10_000_000, decimal_places=2)
    buyer: BuyerIn
    subject: str = Field("", max_length=150)                               # a quotation's; empty: "Quotation for <products>"
    quantities: list[Decimal] = Field(default_factory=list, max_length=3)  # a quotation's prices at each of these, side by side
    note: str = Field("", max_length=1000)                                 # terms for this one document, one a line

    vehicle: str = Field("", max_length=30)                                # on a proforma, when the goods go with it
    mark: str = Field("", max_length=50)                                   # the private mark on the packets

    @field_validator("quantities")
    @classmethod
    def whole(cls, v):
        if any(q <= 0 or q > 10_000_000 or q != q.quantize(Decimal("0.01")) for q in v):
            raise ValueError("bad quantity")
        return sorted(set(v))


def quote_specs(req: QuoteRequest, result: dict) -> list:
    """The size and make of a quoted product, as [what, value] pairs, from the calculator's own title."""
    parts = result["title"].replace(" (custom)", "").split(" · ")
    if req.product == "thermal":
        out = [["Size", parts[0]], ["Roll", parts[1].replace(" roll", "")], ["Paper", parts[2]]]
        return out if req.item_id == "custom" else out + [["Packing", result["unit"]["note"]]]
    if req.product == "labels":
        return [["Label size", parts[0]], ["Material", parts[1]], ["Labels per roll", parts[2].replace(" labels a roll", "")]]
    if req.product == "ribbon":
        return [["Size", parts[0].replace("Wax ribbon ", "")]]
    if req.product == "computer":
        return [["Size", parts[0].replace("Computer paper ", "")], ["Paper", parts[1]], ["Type", parts[2]], ["Packing", result["unit"]["note"]]]
    return [["Item", parts[0]]]


def hand_specs(detail: str) -> list:
    """"Size: 100 mm × 75 mm" on each line -> [["Size", "100 mm × 75 mm"], ...]"""
    rows = [x.strip() for x in detail.splitlines() if x.strip()]
    return [[a.strip(), b.strip()] if (b and len(a) <= 30) else ["Details", r] for r in rows for a, _, b in [r.partition(":")]]


async def quote_line(l: LineIn, lead: Lead, current: Current) -> dict:
    q = await session.get(Quote, l.quote_id)
    if not q or q.lead_id != lead.id:
        raise err(422, "That quote is not on this lead.", "bad_quote")
    req = QuoteRequest.model_validate_json(q.request)
    try:
        result, n = await QuoteService().priced(req)
    except HTTPException:
        raise err(422, f"{q.title}: this size is not on the price list now. Make the quote again in the calculator.", "stale_quote")
    told = parse_money(q.unit_price)                       # the price shown when the quote was saved
    rate = l.rate if l.rate is not None else told
    if not current.is_admin:
        # never under the lowest allowed today; a price already quoted may be kept
        floor = min(told, n["lowest"]) if n["lowest"] is not None else told
        if rate < floor:
            raise err(422, f"{q.title}: the lowest you can offer is {inr(floor)} per {n['unit_name']}. Ask an admin for less.", "below_lowest")
    return {"quote_id": str(q.id), "title": l.title.strip() or PRODUCT[req.product], "detail": "", "specs": quote_specs(req, result), "hsn": HSN_OF.get(req.product, "") if l.hsn is None else l.hsn,
            "quantity": n["qty"], "unit": n["unit_name"], "rate": rate}


def hand_line(l: LineIn, current: Current) -> dict:
    auth.only_admin(current, "Only an admin can add an item by hand. Make the quote in the calculator.")
    title = l.title.strip()
    if not title or l.rate is None:
        raise err(422, "Each item needs a name and a price.", "bad_line")
    return {"quote_id": None, "title": title, "detail": l.detail.strip(), "specs": hand_specs(l.detail), "hsn": l.hsn or "", "quantity": l.quantity, "unit": l.unit.strip() or "pc",
            "rate": l.rate}


def tax(taxable: Decimal, rate: Decimal, home: str, state: str) -> list[dict]:
    """Within the state: CGST and SGST, half each. To another state: IGST. State not known (a quotation): plain GST."""
    if state and state == home:
        half = money(taxable * rate / 2)
        return [{"name": f"{n} {plain(rate * 50)}%", "amount": half} for n in ("CGST", "SGST")]
    return [{"name": f"{'IGST' if state else 'GST'} {plain(rate * 100)}%", "amount": money(taxable * rate)}]


def fiscal_year(d: date) -> str:
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y % 100:02d}-{(y + 1) % 100:02d}"


ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
        "eighteen nineteen").split()
TENS = "x x twenty thirty forty fifty sixty seventy eighty ninety".split()


def words(n: int) -> str:
    """Indian counting: 125000 -> one lakh twenty five thousand."""
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + (f" {ONES[n % 10]}" if n % 10 else "")
    for size, name in ((10_000_000, "crore"), (100_000, "lakh"), (1000, "thousand"), (100, "hundred")):
        if n >= size:
            return f"{words(n // size)} {name}" + (f" {words(n % size)}" if n % size else "")
    return ""


def amount_words(x: Decimal) -> str:
    whole, paise = int(x), int(x * 100) % 100
    text = "Rupees " + words(whole) + (f" and {words(paise)} paise" if paise else "") + " only"
    return text


async def with_number(run, *args) -> dict:
    """Two people taking the same number at the same moment: the second one takes the next."""
    for _ in range(5):
        try:
            return await run(*args)
        except IntegrityError:
            await session.rollback()
    raise err(503, "Could not get a number. Try again.", "busy")


async def issue(d: Document, data: dict) -> None:
    """Gives a document its number and today's date."""
    t = today()
    d.fy = fiscal_year(t)
    d.seq = ((await session.execute(select(func.max(Document.seq)).where(Document.kind == d.kind, Document.fy == d.fy))).scalar_one() or 0) + 1
    d.number = f"{PREFIX[d.kind]}/{d.fy}/{d.seq:03d}"
    data.update(number=d.number, date=t.isoformat(),
                valid_till=(t + timedelta(days=VALID_DAYS)).isoformat() if VALID_DAYS else None)
    d.data = json.dumps(data, ensure_ascii=False)


@router.post("/leads/{lead_id}/documents", status_code=201)
async def make_document(lead_id: UUID, body: DocumentIn, current: Current = Depends(auth.staff)):
    """A quotation, or an admin's proforma, is ready at once. A proforma from staff waits for an admin."""
    return await with_number(_make, lead_id, body, current)


async def _make(lead_id: UUID, body: DocumentIn, current: Current) -> dict:
    lead = await get_lead(lead_id, current)
    b = body.buyer
    b.gstin = b.gstin.upper().replace(" ", "")
    if b.gstin:
        if not good_gstin(b.gstin):
            raise err(422, "Check the customer's GSTIN: it is not a valid number. Leave it empty if you do not have it.", "bad_gstin")
        b.state = b.gstin[:2]
    if b.state and b.state not in STATES:
        raise err(422, "Pick the customer's state from the list.", "bad_state")
    if not (b.firm or b.name):
        raise err(422, "Enter the customer's firm or name.", "buyer_required")
    proforma = body.kind == "proforma"
    if proforma and not b.state:
        raise err(422, "Pick the customer's state: the GST on a proforma invoice depends on it.", "state_required")

    lines = [await quote_line(l, lead, current) if l.quote_id else hand_line(l, current) for l in body.lines]
    if proforma and any(l["quantity"] is None for l in lines):
        raise err(422, "A proforma invoice needs a quantity for every item.", "quantity_required")
    options = [] if proforma else body.quantities
    if options and len({l["unit"] for l in lines}) > 1:
        raise err(422, "To show prices at several quantities, every item must be sold by the same unit.", "mixed_units")
    # a quotation may give rates only, or the amount at several quantities: then there is no one total to add up
    full = not options and all(l["quantity"] is not None for l in lines)
    if not full:
        for l in lines:
            l["quantity"] = None
    for l in lines:
        l["amount"] = money(l["rate"] * l["quantity"]) if l["quantity"] is not None else None
    gst = (await session.execute(select(PricingSetting.value).where(PricingSetting.key == "gst_rate"))).scalar_one_or_none()
    if gst is None:
        raise err(503, "Pricing is not set up: missing gst_rate.", "no_gst")
    goods = sum((l["amount"] for l in lines), Decimal("0")) if full else None
    taxes = tax(goods + body.freight, Decimal(gst), GSTIN[:2], b.state) if full else []
    total = goods + body.freight + sum(t["amount"] for t in taxes) if full else None

    t = today()
    contact = (await contacts_of([lead.id])).get(lead.id, [])
    data = {
        "kind": body.kind, "title": NAME[body.kind], "number": None, "date": t.isoformat(), "valid_till": None,
        "seller": seller(),
        "vehicle": body.vehicle.strip().upper() if proforma else "", "mark": body.mark.strip() if proforma else "",
        "jurisdiction": FOOT if proforma else "",
        "terms": TERMS + [x.strip() for x in body.note.splitlines() if x.strip()],
        "subject": "" if proforma else body.subject.strip() or "Quotation for " + ", ".join(dict.fromkeys(l["title"] for l in lines))[:120],
        "intro": "" if proforma else INTRO, "closing": "" if proforma else CLOSING,
        "options": [{"quantity": plain(q), "amounts": [money_text(money(l["rate"] * q)) for l in lines]} for q in options],
        "buyer": {**b.model_dump(), "state_name": STATES.get(b.state, ""), "phone": contact[0].phone_display if contact else ""},
        "lines": [{**l, "quantity": plain(l["quantity"]) if l["quantity"] is not None else None, "rate": money_text(l["rate"]),
                   "unit_words": l["unit"] if l["quantity"] in (None, 1) else plural(l["unit"]), "amount": money_text(l["amount"])} for l in lines],
        "gst_percent": plain(Decimal(gst) * 100),
        "goods": money_text(goods), "freight": money_text(body.freight), "taxes": [{**x, "amount": money_text(x["amount"])} for x in taxes],
        "total": money_text(total), "words": amount_words(total) if total is not None else None,
        "by": current.user.name,
    }
    now = utcnow()
    ready = current.is_admin or not proforma
    d = Document(lead_id=lead.id, user_id=current.user.id, kind=body.kind, total=total, data=json.dumps(data, ensure_ascii=False),
                 created_at=now, approval="approved" if ready else "pending", decided_by=current.user.id if ready else None,
                 decided_at=now if ready else None)
    if ready:
        await issue(d, data)
    session.add(d)
    await session.flush()

    # keep what was typed for next time; what the lead already has is not overwritten
    for k in ("firm", "address", "city", "gstin"):
        if getattr(b, k) and not getattr(lead, k):
            setattr(lead, k, getattr(b, k))
    # someone was sent a price: they are followed up
    if not lead.next_followup_on and lead.status not in followups.CLOSED_STATUSES:
        lead.next_followup_on = t + timedelta(days=FOLLOW_DAYS)
        await followups.track(lead, current.user.id)
    lead.updated_at = now
    await note(lead.id, current.user.id, "quote", " ".join(x for x in (SHORT[body.kind], d.number) if x)
               + (f", {inr(total)} with GST" if total is not None else ", rates only") + ("" if ready else ", sent for approval"),
               ref_id=d.id)
    await audit(current.user.id, "document_made" if ready else "document_requested", "document", d.id, lead=str(lead.id), number=d.number, total=money_text(total))
    await session.commit()
    return {**document_out(d, await names()), "next_followup_on": lead.next_followup_on.isoformat() if lead.next_followup_on else None}


# ---------- approving a proforma (admins) ----------

async def pending_document(document_id: UUID) -> Document:
    d = await session.get(Document, document_id)
    if not d:
        raise err(404, "No such document.", "not_found")
    if d.approval != "pending":
        raise err(409, "This proforma was already " + ("approved." if d.approval == "approved" else "sent back."), "decided")
    return d


async def _approve(document_id: UUID, current: Current) -> dict:
    d = await pending_document(document_id)
    d.approval, d.decided_by, d.decided_at = "approved", current.user.id, utcnow()
    await issue(d, json.loads(d.data))
    await note(d.lead_id, current.user.id, "quote", f"Proforma invoice {d.number}, {inr(d.total)} with GST, approved", ref_id=d.id)
    await audit(current.user.id, "document_approved", "document", d.id, number=d.number, total=money_text(d.total))
    await session.commit()
    return document_out(d, await names())


@router.post("/documents/{document_id}/approve")
async def approve(document_id: UUID, current: Current = Depends(auth.admin)):
    return await with_number(_approve, document_id, current)


class RejectIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=300)


@router.post("/documents/{document_id}/reject")
async def reject(document_id: UUID, body: RejectIn, current: Current = Depends(auth.admin)):
    d = await pending_document(document_id)
    d.approval, d.decided_by, d.decided_at, d.reject_reason = "rejected", current.user.id, utcnow(), body.reason.strip()
    await note(d.lead_id, current.user.id, "quote", f"Proforma invoice of {inr(d.total)} not approved: {d.reject_reason}", ref_id=d.id)
    await audit(current.user.id, "document_rejected", "document", d.id, reason=d.reject_reason)
    await session.commit()
    return document_out(d, await names())


@router.delete("/documents/{document_id}")
async def withdraw(document_id: UUID, current: Current = Depends(auth.staff)):
    """Take back a request still waiting: by the person who sent it, or an admin."""
    d = await session.get(Document, document_id)
    if not d or not auth.owns(current, d.user_id):
        raise err(404, "No such document.", "not_found")
    d = await pending_document(document_id)
    await note(d.lead_id, current.user.id, "quote", f"Proforma invoice request of {inr(d.total)} taken back")
    await audit(current.user.id, "document_withdrawn", "document", d.id, total=money_text(d.total))
    await session.delete(d)
    await session.commit()
    return {"ok": True}


@router.get("/documents/{document_id}/pdf")
async def document_pdf(document_id: UUID, current: Current = Depends(auth.staff)):
    d = await session.get(Document, document_id)
    if not d:
        raise err(404, "No such document.", "not_found")
    await get_lead(d.lead_id, current)   # staff: only their own leads' documents
    if d.approval != "approved" and not current.is_admin:   # an admin can look at the draft before deciding
        raise err(409, "An admin has not approved this proforma yet.", "not_approved")
    # the bank account is today's, not a copy kept with the document; a draft or a quotation has none
    pay_to = bank()[0] if d.kind == "proforma" and d.approval == "approved" else None
    pdf = await asyncio.to_thread(render, {**json.loads(d.data), "bank": pay_to})
    name = f"{SHORT[d.kind]} {d.number or 'draft'}".replace("/", "-")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}.pdf"', "Cache-Control": "private, no-store"})
