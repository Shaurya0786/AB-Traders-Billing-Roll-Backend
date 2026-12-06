"""A website enquiry becomes a lead (or, for a number already in the CRM, a new entry on that lead's timeline).
New leads from the website are unassigned until an admin gives them to someone. This never stops an enquiry from
being saved: any problem here is logged and skipped."""
import logging

from sqlalchemy import select

from ..database import session
from . import followups, phones
from .auth import utcnow
from .common import today
from .leads import create_lead, find_by_phone
from .models import Activity, StaffUser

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
        lead.next_followup_on = lead.next_followup_on or today()
        await followups.track(lead)
        session.add(Activity(lead_id=lead.id, user_id=None, kind="enquiry", state="done", remark=_describe(inq)[:4000],
                             ref_id=str(inq.get("id")) if inq.get("id") else None, created_at=now, done_at=now))
        await session.commit()
    except Exception as e:  # the kind of error only: its text can hold the customer's details
        log.error("Could not add the enquiry to the CRM (%s)", type(e).__name__)
        try:
            await session.rollback()
        except Exception:
            pass
