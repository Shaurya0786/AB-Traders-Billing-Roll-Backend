"""An order from approval to the next one, so nobody forgets to ship it, to ask whether it came, or to ask for more.

approved -> packing -> shipped -> received -> feedback -> reorder -> done (a new order came)
and problem, from any step once it has shipped. Each step has a day by which the next one must be done (stage_due);
past that day it shows as past its limit (limits.py)."""
from datetime import date, timedelta
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..database import session
from . import auth, followups
from .auth import Current, audit, utcnow
from .common import err, today
from .leads import contacts_of, get_lead, names, note, sale_out
from .models import Lead, Sale

router = APIRouter(prefix="/crm", tags=["crm"])

STAGES = ("approved", "packing", "shipped", "received", "problem", "feedback", "reorder")
WORDS = {"approved": "Approved", "packing": "Packing", "shipped": "Shipped", "received": "Received", "problem": "Problem",
         "feedback": "Feedback taken", "reorder": "Reorder date set", "done": "Ordered again"}
DUE_DAYS = {"approved": 1, "packing": 2, "shipped": 3, "received": 7, "problem": 1, "feedback": 3}   # reorder: the day they said
NEXT = {   # what staff may do from each step; an admin can put an order at any step, to correct one
    "approved": ("packing", "shipped", "received"),       # received straight away: collected from us
    "packing": ("shipped", "received"),
    "shipped": ("shipped", "received", "problem"),        # shipped again: to add the bilty number
    "received": ("feedback", "reorder", "problem"),
    "feedback": ("reorder", "problem"),
    "reorder": ("reorder", "problem"),
    "problem": ("shipped", "received"),                   # sent again, or sorted out
}
CONTACT = ("shipped", "received", "feedback", "reorder", "problem")   # from here the customer's next date is the order's


def start(s: Sale) -> None:
    """The sale is approved: the order begins."""
    s.stage, s.stage_on = "approved", today()
    s.stage_due = today() + timedelta(days=DUE_DAYS["approved"])


async def finish_earlier(s: Sale) -> None:
    """They ordered again: earlier orders waiting only for that are done."""
    for old in (await session.execute(select(Sale).where(
            Sale.lead_id == s.lead_id, Sale.id != s.id, Sale.stage.in_(("feedback", "reorder"))))).scalars():
        old.stage, old.stage_on, old.stage_due = "done", today(), None


class StageIn(BaseModel):
    stage: Literal["approved", "packing", "shipped", "received", "problem", "feedback", "reorder"]
    due_on: Optional[date] = None                      # packing: promised for; reorder: when they will need more
    transport: Optional[str] = Field(None, max_length=100)
    bilty_no: Optional[str] = Field(None, max_length=60)
    boxes: Optional[int] = Field(None, ge=1, le=100000)
    note: Optional[str] = Field(None, max_length=300)


@router.post("/sales/{sale_id}/stage")
async def set_stage(sale_id: UUID, body: StageIn, current: Current = Depends(auth.staff)):
    s = await session.get(Sale, sale_id)
    if not s:
        raise err(404, "No such order.", "not_found")
    lead = await get_lead(s.lead_id, current)          # staff: only orders of their own customers
    if s.approval != "approved":
        raise err(409, "The order starts once the sale is approved.", "not_approved")
    if s.stage and not current.is_admin and body.stage not in NEXT.get(s.stage, ()):
        raise err(409, f"This order is at {WORDS[s.stage]}. Open it again to see the next step.", "bad_stage")
    t = today()
    text = (body.note or "").strip() or None
    if body.due_on and not t <= body.due_on <= t + timedelta(days=366):
        raise err(422, "Pick a date from today on.", "bad_date")
    if body.stage == "shipped" and not (body.transport or "").strip():
        raise err(422, "Say how it went: the transport's name, or own delivery.", "transport_required")
    if body.stage == "problem" and not text:
        raise err(422, "Say what is wrong, in one line.", "note_required")
    if body.stage == "feedback" and not text:
        raise err(422, "Say what they told you, in one line.", "note_required")
    if body.stage == "reorder" and not body.due_on:
        raise err(422, "Pick the day to ask for the next order.", "bad_date")

    said = WORDS[body.stage]
    if body.stage == "shipped":
        s.transport, s.bilty_no = body.transport.strip(), (body.bilty_no or "").strip() or None
        s.boxes = body.boxes or s.boxes
        said += f" by {s.transport}" + (f", bilty {s.bilty_no}" if s.bilty_no else ", no bilty number yet") + (f", {s.boxes} boxes" if s.boxes else "")
    elif body.stage == "packing" and body.due_on:
        s.ship_by = body.due_on
    elif body.stage == "reorder":
        said = f"Ask for the next order on {body.due_on:%d %b %Y}"
    was = s.stage
    s.stage, s.stage_on, s.stage_note = body.stage, t, text
    s.stage_due = body.due_on if body.stage == "reorder" else (s.ship_by if body.stage == "packing" and s.ship_by else t + timedelta(days=DUE_DAYS[body.stage]))
    if body.stage in CONTACT:
        lead.next_followup_on, lead.followup_time = s.stage_due, None
        # hearing from the customer is a follow-up done; sending the goods only changes its date
        await followups.track(lead, current.user.id, contact=body.stage != "shipped", close_as="closed")
    lead.updated_at = utcnow()
    await note(lead.id, current.user.id, "order", f"Order: {said}" + (f". {text}" if text else ""), ref_id=s.id)
    await audit(current.user.id, "order_stage", "sale", s.id, stage=body.stage, was=was)
    if body.stage == "problem":
        from . import notify
        cs = (await contacts_of([lead.id])).get(lead.id, [])
        admins = [i for i in await notify.admins() if i != current.user.id]
        await notify.tell(admins, "problem", f"Order problem: {notify.lead_name(lead, cs)}", text, f"/lead/{lead.id}")
    await session.commit()
    return sale_out(s, await names())


@router.get("/orders")
async def orders(current: Current = Depends(auth.staff)):
    """Every order still open, the one due first at the top; and older sales whose order was never followed."""
    q = select(Sale, Lead).join(Lead, Lead.id == Sale.lead_id).where(Sale.approval == "approved", Sale.stage.is_distinct_from("done"))
    rows = (await session.execute(auth.own_rows(q, Lead.assigned_to, current)
                                  .order_by(Sale.stage_due.is_(None), Sale.stage_due, Sale.sale_on.desc()).limit(500))).all()
    who, cs = await names(), await contacts_of(list({l.id for _, l in rows}))

    def one(s: Sale, l: Lead) -> dict:
        c = cs.get(l.id, [])
        return {**sale_out(s, who), "firm": l.firm, "name": c[0].name if c else None, "phone": c[0].phone if c else None,
                "address": l.address, "city": l.city, "assigned_name": who.get(l.assigned_to)}
    return {"orders": [one(s, l) for s, l in rows if s.stage], "not_set": [one(s, l) for s, l in rows if not s.stage]}
