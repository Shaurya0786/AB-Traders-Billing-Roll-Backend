"""Customer prices on the website (/quote).

A customer types their mobile number. A number already in the CRM opens the prices straight away; a new number also
gives a name (firm and city optional) and becomes a new lead in the lead bank, with a follow-up today.

There is no OTP yet (a WhatsApp login comes later), so nothing proves the number is theirs. So this never shows
anything about the lead: no name, history or past quotes, only retail prices, which anyone may ask for. Prices are
retail only, never the lowest price; freight is confirmed on a call. "Ask for this order" keeps the quote on the lead
for the team, marks the lead hot and puts a follow-up on today."""
import secrets
from datetime import timedelta
from typing import Literal, Optional
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from ..database import session
from ..quotes.schemas import QuoteRequest
from ..quotes.service import QuoteService
from . import followups
from .auth import client_ip, token_hash, utcnow
from .common import err, parse_money, today
from .leads import clean_or_422, create_lead, find_by_phone
from .models import Activity, CustomerSession, Lead, LoginAttempt, Quote

router = APIRouter(prefix="/customer", tags=["customer"])

SESSION_DAYS = 30
STARTS_AN_HOUR = 30       # number entries from one address in an hour
NEW_A_DAY = 5             # new leads from one address in a day
ASKS_A_DAY = 10           # "ask for this order" per lead in a day


async def _limit(ip: str, kind: str, most: int, hours: int, message: str) -> None:
    """Counted in the database (login attempts table, login = kind), so the limit holds on Vercel."""
    n = (await session.execute(select(func.count()).select_from(LoginAttempt).where(
        LoginAttempt.login == kind, LoginAttempt.ip == ip, LoginAttempt.at >= utcnow() - timedelta(hours=hours)))).scalar()
    if n >= most:
        raise err(429, message, "too_many")
    session.add(LoginAttempt(login=kind, ip=ip, ok=True, at=utcnow()))


class StartIn(BaseModel):
    phone: str = Field(..., min_length=1, max_length=40)
    name: Optional[str] = Field(None, max_length=100)
    firm: Optional[str] = Field(None, max_length=200)
    city: Optional[str] = Field(None, max_length=100)


@router.post("/start")
async def start(body: StartIn, request: Request):
    """{need_details: true} for a new number without a name; otherwise a session code (and new: whether a lead was
    made). Says nothing else about a number that is already in the CRM."""
    ip = client_ip(request)
    await _limit(ip, "customer", STARTS_AN_HOUR, 1, "Too many tries from here. Try again in an hour, or call us.")
    phone = clean_or_422(body.phone)
    lead = await find_by_phone(phone)
    made = False
    if not lead:
        name = (body.name or "").strip()
        if not name:
            await session.commit()
            return {"need_details": True}
        await _limit(ip, "customer_new", NEW_A_DAY, 24, "Too many new numbers from here today. Call us for prices.")
        lead = await create_lead({"firm": (body.firm or "").strip() or None, "city": (body.city or "").strip() or None,
                                  "source": "Website", "status": "new", "temperature": "warm"},
                                 phone, body.phone, name, None, None)
        lead.next_followup_on = today()
        await followups.track(lead)
        now = utcnow()
        session.add(Activity(lead_id=lead.id, user_id=None, kind="enquiry", state="done",
                             remark="Signed up on the website price page.", created_at=now, done_at=now))
        made = True
    token = secrets.token_urlsafe(32)
    now = utcnow()
    session.add(CustomerSession(token_hash=token_hash(token), lead_id=lead.id, created_at=now,
                                expires_at=now + timedelta(days=SESSION_DAYS), ip=ip))
    await session.commit()
    return {"token": token, "new": made}


async def customer(authorization: Optional[str] = Header(default=None)) -> CustomerSession:
    if not authorization or not authorization.startswith("Bearer ") or len(authorization) > 200:
        raise err(401, "Enter your mobile number to see prices.", "no_session")
    row = (await session.execute(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash(authorization[7:].strip()), CustomerSession.expires_at > utcnow()))).scalars().first()
    if not row:
        raise err(401, "Enter your mobile number again to see prices.", "no_session")
    return row


@router.post("/logout")
async def logout(c: CustomerSession = Depends(customer)):
    await session.execute(delete(CustomerSession).where(CustomerSession.id == c.id))
    await session.commit()
    return {"ok": True}


@router.get("/options")
async def options(c: CustomerSession = Depends(customer)):
    """The staff choices without the price tiers and the dealer minimums."""
    o = await QuoteService().options()
    o.pop("tiers", None)
    o.pop("moq", None)
    return o


class CustomerQuote(QuoteRequest):
    """The staff quote's choices, always at the retail price and without freight."""
    tier: Literal["retail"] = "retail"
    freight: Decimal = Field(Decimal("0"), ge=0, le=0)


def retail_only(r: dict) -> dict:
    """What a customer sees: the retail price and the amount for the quantity, never the lowest price."""
    total = r.get("total")
    return {"title": r["title"], "gst_percent": r["gst_percent"],
            "unit": {"name": r["unit"]["name"], "price": r["unit"]["price"], "note": r["unit"]["note"]},
            "total": {"quantity": total["quantity"], "goods": total["goods"]} if total else None}


@router.post("/quote")
async def quote(body: CustomerQuote, c: CustomerSession = Depends(customer)):
    return retail_only(await QuoteService().quote(body))


@router.post("/quote/send", status_code=201)
async def send(body: CustomerQuote, c: CustomerSession = Depends(customer)):
    """Ask for this order: the price is worked out again here and kept on the lead for the team to call."""
    lead = await session.get(Lead, c.lead_id)
    day0 = utcnow() - timedelta(hours=24)
    asked = (await session.execute(select(func.count()).select_from(Quote).where(
        Quote.lead_id == lead.id, Quote.user_id.is_(None), Quote.created_at >= day0))).scalar()
    if asked >= ASKS_A_DAY:
        raise err(429, "We have your requests for today. We will call you.", "too_many")
    result = retail_only(await QuoteService().quote(body))
    total = result["total"]
    if not total:
        raise err(422, "Enter the quantity first.", "no_quantity")
    now = utcnow()
    q = Quote(lead_id=lead.id, user_id=None, title=result["title"][:255], tier="Retail",
              unit_price=f"{result['unit']['price']} per {result['unit']['name']}"[:40],
              quantity=total["quantity"][:255], amount=parse_money(total["goods"]), freight=None,
              request=body.model_dump_json(), created_at=now)
    session.add(q)
    await session.flush()
    if lead.status in ("not_interested", "lost"):
        lead.status = "followup"          # they came back
        lead.lost_reason = lead.lost_note = None
    lead.temperature = "hot"
    if not lead.next_followup_on or lead.next_followup_on > today():
        lead.next_followup_on = today()
    lead.updated_at = now
    await followups.track(lead)
    session.add(Activity(lead_id=lead.id, user_id=None, kind="enquiry", state="done", ref_id=str(q.id),
                         remark=f"Asked for this order on the website price page: {q.title} · {q.quantity} · "
                                f"{total['goods']} + {result['gst_percent']:g}% GST, freight to confirm."[:4000],
                         created_at=now, done_at=now))
    await session.commit()
    return {"ok": True}
