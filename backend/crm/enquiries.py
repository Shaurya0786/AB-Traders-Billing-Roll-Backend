"""A website enquiry becomes a lead (or, for a number already in the CRM, a new entry on that lead's timeline).
New leads from the website are unassigned until an admin gives them to someone. This never stops an enquiry from
being saved: any problem here is logged and skipped."""
import logging

from sqlalchemy import func, select

from ..database import session
from . import followups, notify, phones
from .auth import utcnow
from .common import today
from .leads import create_lead, find_by_phone
from .models import Activity, Lead, StaffUser

log = logging.getLogger("uvicorn")


def _describe(inq: dict) -> str:
    bits = []
    items = inq.get("items") or []
    if items:
        bits.append(", ".join(f"{i['product_name']} ({i['boxes']} boxes)" if i.get("boxes") else i["product_name"] for i in items))
    if inq.get("is_custom_quote"):
        size = " ".join(x for x in (inq.get("roll_width") and f"{inq['roll_width']} wide",
                                    inq.get("roll_diameter") and f"{inq['roll_diameter']} mm across") if x)
        bits.append("Custom rolls" + (f" {size}" if size else "") +
                    (f", {inq['exact_quantity']} rolls" if inq.get("exact_quantity") else ""))
    for k in ("product_type", "estimated_quantity"):
        if inq.get(k):
            bits.append(str(inq[k]))
    if inq.get("message"):
        bits.append(str(inq["message"]))
    return "Website enquiry: " + (" · ".join(bits) if bits else "no details")


async def next_person():
    """Whose turn it is: of the people an admin picked for website enquiries, the one who got one longest ago."""
    last = select(func.max(Lead.given_at)).where(Lead.assigned_to == StaffUser.id, Lead.source == "Website").scalar_subquery()
    return (await session.execute(select(StaffUser).where(StaffUser.active.is_(True), StaffUser.takes_enquiries.is_(True))
                                  .order_by(last.is_not(None), last, StaffUser.name).limit(1))).scalar_one_or_none()


async def same_firm(name, lead_id):
    """Another lead of the same firm under a different number: said on the lead, for a person to look at."""
    if not name or len(name.strip()) < 4:
        return None
    return (await session.execute(select(Lead).where(func.lower(Lead.firm) == name.strip().lower(), Lead.id != lead_id).limit(1))).scalar_one_or_none()


async def enquiry_to_lead(inq: dict) -> None:
    try:
        if not (await session.execute(select(StaffUser.id).limit(1))).first():
            return   # the CRM is not set up yet
        phone = phones.clean(inq.get("phone_number"))
        if not phone:
            return
        now = utcnow()
        lead = await find_by_phone(phone)
        if lead:
            if lead.status in ("not_interested", "lost"):
                lead.status = "followup"          # they came back
                lead.lost_reason = lead.lost_note = None
            lead.temperature = "hot"
            lead.updated_at = now
        else:
            items = inq.get("items") or []
            lead = await create_lead(
                {"firm": (inq.get("company_name") or None) and inq["company_name"][:200], "source": "Website",
                 "product": (", ".join(i["product_name"] for i in items)[:200] if items else
                             (inq.get("product_type") or ("Custom thermal rolls" if inq.get("is_custom_quote") else None))),
                 "quantity_value": (inq.get("estimated_quantity") or None), "temperature": "hot", "status": "new"},
                phone, inq.get("phone_number"), (inq.get("full_name") or "")[:100], None, None)
        # they are waiting: call today, even if a later date was set
        lead.next_followup_on, lead.followup_time = min(lead.next_followup_on or today(), today()), None
        twin = await same_firm(lead.firm, lead.id)
        person = None
        if lead.assigned_to is None:
            # someone already looking after the same firm gets it; otherwise the next in turn
            owner = await session.get(StaffUser, twin.assigned_to) if twin and twin.assigned_to else None
            person = owner if owner and owner.active else await next_person()
            if person:
                lead.assigned_to, lead.given_at = person.id, now
                session.add(Activity(lead_id=lead.id, user_id=None, kind="given", state="done", remark=f"Given to {person.name} by the CRM", created_at=now, done_at=now))
        if twin:
            session.add(Activity(lead_id=lead.id, user_id=None, kind="status", state="done", created_at=now, done_at=now,
                                 remark="Another lead has the same firm name: check whether it is the same customer, and merge them"))
        await followups.track(lead)
        session.add(Activity(lead_id=lead.id, user_id=None, kind="enquiry", state="done", remark=_describe(inq)[:4000],
                             ref_id=str(inq.get("id")) if inq.get("id") else None, created_at=now, done_at=now))
        await notify.tell({*([lead.assigned_to] if lead.assigned_to else []), *await notify.admins()}, "enquiry", "New website enquiry",
                          (lead.firm or inq.get("full_name") or "No name") + ("" if lead.assigned_to else ". Nobody has it yet"), f"/lead/{lead.id}")
        await session.commit()
    except Exception as e:  # the kind of error only: its text can hold the customer's details
        log.error("Could not add the enquiry to the CRM (%s)", type(e).__name__)
        try:
            await session.rollback()
        except Exception:
            pass
