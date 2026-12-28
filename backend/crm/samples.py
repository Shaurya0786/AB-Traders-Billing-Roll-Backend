"""Samples: what was sent, whether it came, and how it printed. Each has a day to ask about it, which is also the
lead's next follow-up."""
from datetime import date, timedelta
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..database import session
from . import auth, followups
from .auth import Current, audit, utcnow
from .common import err, today
from .leads import Missing, fill_missing, get_lead, names, note, rate_told
from .models import Lead, Sample

router = APIRouter(prefix="/crm", tags=["crm"])

ARRIVE_DAYS = 3    # ask whether it came
TRY_DAYS = 5       # then ask how it printed
AGAIN_DAYS = 2     # not come yet: ask again


def out(x: Sample, who: dict) -> dict:
    day = lambda d: d.isoformat() if d else None
    return {"id": str(x.id), "what": x.what, "how": x.how, "rate": x.rate, "sent_on": day(x.sent_on), "state": x.state, "due_on": day(x.due_on),
            "late_days": max((today() - x.due_on).days, 0) if x.due_on and x.state != "done" else 0,
            "arrived_on": day(x.arrived_on), "result": x.result, "note": x.note, "by": who.get(x.user_id)}


def good_day(d: Optional[date], default: int) -> date:
    t = today()
    if d and not t <= d <= t + timedelta(days=90):
        raise err(422, "Pick a date from today on, within 3 months.", "bad_date")
    return d or t + timedelta(days=default)


async def next_date(lead: Lead, on: date, by) -> None:
    if lead.status == "new":      # they asked for samples: no longer an uncalled lead
        lead.status = "interested"
    lead.next_followup_on, lead.followup_time, lead.updated_at = on, None, utcnow()
    await followups.track(lead, by, close_as="closed")


class SampleIn(BaseModel):
    what: str = Field(..., min_length=1, max_length=200)
    how: Optional[str] = Field(None, max_length=100)
    by_hand: bool = False            # given in person: it has arrived
    ask_on: Optional[date] = None
    rate: Optional[str] = Field(None, max_length=200)   # the rate told with them
    missing: Optional[Missing] = None


@router.post("/leads/{lead_id}/samples", status_code=201)
async def add_sample(lead_id: UUID, body: SampleIn, current: Current = Depends(auth.staff)):
    lead = await get_lead(lead_id, current)
    if not body.what.strip():
        raise err(422, "Say which samples.", "what_required")
    t = today()
    await fill_missing(lead, body.missing)
    await rate_told(lead, body.rate, current.user.id)
    x = Sample(lead_id=lead.id, user_id=current.user.id, what=body.what.strip(), rate=(body.rate or "").strip() or None, how="By hand" if body.by_hand else (body.how or "").strip() or None,
               sent_on=t, state="arrived" if body.by_hand else "sent", arrived_on=t if body.by_hand else None,
               due_on=good_day(body.ask_on, TRY_DAYS if body.by_hand else ARRIVE_DAYS), created_at=utcnow())
    session.add(x)
    await session.flush()
    await next_date(lead, x.due_on, current.user.id)
    await note(lead.id, current.user.id, "sample", f"Samples {'given' if body.by_hand else 'sent'}: {x.what}" + (f" ({x.how})" if x.how and not body.by_hand else ""), ref_id=x.id)
    await audit(current.user.id, "sample_sent", "lead", lead.id)
    await session.commit()
    return out(x, await names())


class SampleStep(BaseModel):
    step: Literal["arrived", "not_arrived", "good", "bad"]
    note: Optional[str] = Field(None, max_length=300)
    ask_on: Optional[date] = None


@router.post("/samples/{sample_id}")
async def move_sample(sample_id: UUID, body: SampleStep, current: Current = Depends(auth.staff)):
    x = await session.get(Sample, sample_id)
    if not x:
        raise err(404, "No such samples.", "not_found")
    lead = await get_lead(x.lead_id, current)
    if x.state == "done":
        raise err(409, "The result is already saved.", "done")
    t, text = today(), (body.note or "").strip() or None
    if body.step == "arrived":
        x.state, x.arrived_on, x.due_on = "arrived", t, good_day(body.ask_on, TRY_DAYS)
        said, on = "Samples arrived", x.due_on
    elif body.step == "not_arrived":
        x.due_on = good_day(body.ask_on, AGAIN_DAYS)
        said, on = "Samples not arrived yet", x.due_on
    else:
        if body.step == "bad" and not text:
            raise err(422, "Say what was wrong with them, in one line.", "note_required")
        x.state, x.result, x.arrived_on, x.due_on = "done", body.step, x.arrived_on or t, None
        said = "Samples liked" if body.step == "good" else "Samples not liked"
        on = good_day(body.ask_on, 1)         # ask for the order, or offer another
        if body.step == "good" and lead.status != "won":
            lead.temperature = "hot"
    x.note = text or x.note
    await next_date(lead, on, current.user.id)
    await note(lead.id, current.user.id, "sample", said + (f". {text}" if text else ""), ref_id=x.id)
    await audit(current.user.id, "sample_" + body.step, "lead", lead.id)
    await session.commit()
    return out(x, await names())
