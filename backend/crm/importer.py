"""Bringing the current lead sheet in (Excel .xlsx or .csv), by an admin.

Columns are found by their heading, as on the owner's sheet: Date, First Name, Firm Name, Phone, Industry Type,
Address of Firm, Source, Requirement Product, Quantity / Order Value, Price Quoted (INR), Status, Next Follow-up,
Sale Closed, Remarks, Any Other Product Required?, Remarks for Other Products; and, if the sheet has one, a staff
column (Staff, Assigned To, Owner, Employee) matched to a person's name or login.

A row is matched by phone number: a number already in the CRM fills that lead's empty fields instead of making a
second lead, and two rows with the same number in the file become one lead. More than one number in a cell is
fine. A preview shows what would happen; nothing is saved until the admin confirms."""
import base64
import csv
import io
import re
from datetime import date, datetime, time
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..database import session
from . import auth, followups, options, phones
from .auth import Current, audit, utcnow
from .common import err
from .leads import create_lead, find_by_phone
from .migrate import sheet_name
from .models import Activity, Contact, StaffUser

router = APIRouter(prefix="/crm/import", tags=["crm"])

MAX_BYTES = 3 * 1024 * 1024   # Vercel takes a request of up to about 4.5 MB; base64 adds a third
MAX_ROWS = 5000

# heading on the sheet (lower case, spaces and punctuation squeezed) -> field
HEADINGS = {
    "date": "date", "firstname": "name", "name": "name", "contactname": "name", "contactperson": "name",
    "firmname": "firm", "firm": "firm", "company": "firm", "companyname": "firm",
    "phone": "phone", "phonenumber": "phone", "mobile": "phone", "mobilenumber": "phone", "contactnumber": "phone",
    "industrytype": "industry", "industry": "industry",
    "addressoffirm": "address", "address": "address", "city": "city",
    "source": "source", "leadsource": "source",
    "requirementproduct": "product", "product": "product", "requirement": "product",
    "quantityordervalue": "quantity_value", "quantity": "quantity_value", "ordervalue": "quantity_value",
    "pricequotedinr": "price_quoted", "pricequoted": "price_quoted", "price": "price_quoted",
    "status": "status", "nextfollowup": "next_followup", "followup": "next_followup", "followupdate": "next_followup",
    "saleclosed": "sale_closed", "remarks": "remarks", "remark": "remarks",
    "anyotherproductrequired": "other_required", "otherproductrequired": "other_required",
    "remarksforotherproducts": "other_remarks",
    "staff": "staff", "assignedto": "staff", "owner": "staff", "employee": "staff", "salesperson": "staff",
}
FILL = ("firm", "industry", "address", "city", "source", "product", "quantity_value", "price_quoted", "other_products")


def squeeze(h) -> str:
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def text(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)   # a phone typed as a number comes back as 9000012345.0
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s or None


def when(v) -> Optional[date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = re.sub(r"\s*([-/.])\s*", r"\1", str(v).strip())   # "02 - Dec - 2026" -> "02-Dec-2026"
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y",
                "%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def read_rows(filename: str, data: bytes) -> list[dict]:
    """The sheet as a list of {heading: value}, from the first sheet of a workbook or a CSV file."""
    name = filename.lower()
    if name.endswith(".csv"):
        for enc in ("utf-8-sig", "cp1252"):
            try:
                body = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise err(422, "The CSV file could not be read.", "bad_file")
        grid = list(csv.reader(io.StringIO(body)))
    elif name.endswith(".xlsx"):
        try:
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            ws = wb.worksheets[0]
            grid = [list(r) for r in ws.iter_rows(values_only=True)]
            wb.close()
        except Exception:
            raise err(422, "The Excel file could not be read. Save it as .xlsx and try again.", "bad_file")
    else:
        raise err(422, "Upload the sheet as .xlsx or .csv.", "bad_file")
    # the heading row is the first row that has a phone column
    for i, row in enumerate(grid[:20]):
        cols = {n: HEADINGS.get(squeeze(h)) for n, h in enumerate(row)}
        if "phone" in cols.values():
            out = []
            for r in grid[i + 1:]:
                rec: dict = {}
                for n, field in cols.items():
                    if field and n < len(r) and r[n] not in (None, ""):
                        rec.setdefault(field, r[n])
                if rec:
                    out.append(rec)
            if len(out) > MAX_ROWS:
                raise err(422, f"The sheet has more than {MAX_ROWS} rows. Split it into smaller files.", "too_many")
            return out
    raise err(422, "No Phone column was found in the first rows of the sheet.", "no_phone_column")


def to_lead(rec: dict) -> dict:
    """One sheet row as lead fields."""
    status = (text(rec.get("status")) or "").lower()
    closed = (text(rec.get("sale_closed")) or "").lower()
    # the Status column decides first: on the sheet, "Closed" next to Not Interested means the lead is finished, not sold
    if "not" in status:
        st = "not_interested"
    elif closed in ("closed", "yes", "won", "sold"):
        st = "won"
    elif "interest" in status:
        st = "interested"
    else:
        st = None
    other = text(rec.get("other_required"))
    other_rem = text(rec.get("other_remarks"))
    if other and other.lower() in ("no", "n", "-", "na", "nil"):
        other = None
    elif other and other.lower() in ("yes", "y") and other_rem:
        other = None   # "Yes" with the products named next to it: the names say it
    other_products = " · ".join(x for x in (other, other_rem) if x) or None
    address, city = text(rec.get("address")), text(rec.get("city"))
    if not city and address and address.count(",") <= 1 and len(address) <= 60:   # "Test Town, Punjab": city, state
        city = address.split(",")[0].strip() or None
    return {
        "firm": text(rec.get("firm")), "industry": text(rec.get("industry")), "address": address,
        "city": city, "source": text(rec.get("source")), "product": text(rec.get("product")),
        "quantity_value": text(rec.get("quantity_value")), "price_quoted": text(rec.get("price_quoted")),
        "other_products": other_products, "status": st,
        "next_followup_on": when(rec.get("next_followup")), "date": when(rec.get("date")),
        "remarks": text(rec.get("remarks")), "name": text(rec.get("name")), "staff": text(rec.get("staff")),
    }


def clip(fields: dict) -> dict:
    limits = {"firm": 200, "industry": 100, "city": 100, "source": 100, "product": 200, "quantity_value": 200,
              "price_quoted": 200}
    return {k: (v[:limits[k]] if isinstance(v, str) and k in limits else v) for k, v in fields.items()}


class ImportIn(BaseModel):
    filename: str = Field(..., min_length=1, max_length=200)
    content_base64: str = Field(..., min_length=1, max_length=MAX_BYTES * 4 // 3 + 8)
    assign_to: Optional[UUID] = None   # rows without a staff column go to this person (or stay unassigned)
    sheet: Optional[str] = Field(None, max_length=200)        # the list's name; the file name when not given
    sheet_type: Optional[str] = Field(None, max_length=100)   # IndiaMART, JustDial, ...: the admins' own list


def sheet_of(body: ImportIn) -> tuple:
    return sheet_name(body.sheet or "") or sheet_name(body.filename), (body.sheet_type or "").strip() or None


async def plan(body: ImportIn):
    try:
        data = base64.b64decode(body.content_base64, validate=True)
    except ValueError:
        raise err(422, "The file did not arrive whole. Try again.", "bad_file")
    rows = read_rows(body.filename, data)
    staff = (await session.execute(select(StaffUser).where(StaffUser.active.is_(True)))).scalars().all()
    by_name = {}
    for u in staff:
        by_name[u.login.lower()] = u.id
        by_name.setdefault(u.name.strip().lower(), u.id)
    default_owner = None
    if body.assign_to:
        if body.assign_to not in {u.id for u in staff}:
            raise err(422, "Pick an active person to give the leads to.", "bad_person")
        default_owner = body.assign_to

    seen: dict = {}       # cleaned phone -> index in groups
    groups: list = []     # one per lead to make or fill: {"phones": [(clean, raw)], "fields": {...}, "rows": [n]}
    problems = []
    for n, rec in enumerate(rows, start=2):   # row 1 is the heading, as Excel numbers it (near enough)
        raw_phones = phones.split(text(rec.get("phone")))
        nums = [(phones.clean(p), p) for p in raw_phones]
        good = [(c, p) for c, p in nums if c]
        if not good:
            problems.append({"row": n, "problem": "No phone number that can be called", "value": text(rec.get("phone"))})
            continue
        f = to_lead(rec)
        idx = next((seen[c] for c, _ in good if c in seen), None)
        if idx is None:
            idx = len(groups)
            groups.append({"phones": [], "fields": f, "rows": [], "remarks": []})
        g = groups[idx]
        for c, p in good:
            if c not in seen:
                seen[c] = idx
                g["phones"].append((c, p))
        for k, v in f.items():   # a later row fills what an earlier one left empty; a later status wins
            if v and (not g["fields"].get(k) or k in ("status", "next_followup_on")):
                g["fields"][k] = v
        if f["remarks"]:
            g["remarks"].append(f["remarks"])
        g["rows"].append(n)
        if f["staff"] and f["staff"].lower() not in by_name:
            problems.append({"row": n, "problem": "Staff name not found; the lead goes to the chosen person", "value": f["staff"]})

    # which groups already exist in the CRM
    for g in groups:
        g["existing"] = None
        for c, _ in g["phones"]:
            lead = await find_by_phone(c)
            if lead:
                g["existing"] = lead
                break
        s = g["fields"].get("staff")
        g["owner"] = by_name.get(s.lower()) if s else None
        g["owner"] = g["owner"] or default_owner
    return rows, groups, problems


def summary(rows, groups, problems) -> dict:
    new = [g for g in groups if not g["existing"]]
    merge = [g for g in groups if g["existing"]]
    sample = [{"rows": g["rows"], "phone": g["phones"][0][0], "firm": g["fields"].get("firm"), "name": g["fields"].get("name"),
               "action": "fill existing lead" if g["existing"] else "new lead", "status": g["fields"].get("status") or "new"}
              for g in groups[:50]]
    return {"rows": len(rows), "new_leads": len(new), "existing_leads": len(merge),
            "merged_rows": sum(len(g["rows"]) for g in groups) - len(groups), "skipped": len(problems_rows(problems)),
            "problems": problems[:200], "sample": sample}


def problems_rows(problems) -> set:
    return {p["row"] for p in problems if p["problem"].startswith("No phone")}


@router.post("/preview")
async def preview(body: ImportIn, current: Current = Depends(auth.admin)):
    rows, groups, problems = await plan(body)
    sheet, sheet_type = sheet_of(body)
    return {**summary(rows, groups, problems), "sheet": sheet, "sheet_type": sheet_type}


@router.post("/commit")
async def commit(body: ImportIn, current: Current = Depends(auth.admin)):
    rows, groups, problems = await plan(body)
    sheet, sheet_type = sheet_of(body)
    if sheet_type:
        await options.ensure("sheet_type", sheet_type)
    now = utcnow()
    made = filled = 0
    for g in groups:
        f = clip(g["fields"])
        remark = " | ".join(g["remarks"])[:4000] or None
        if g["existing"]:
            lead = g["existing"]
            for k in FILL:
                if f.get(k) and not getattr(lead, k):
                    setattr(lead, k, f[k])
            if f.get("next_followup_on") and not lead.next_followup_on:
                lead.next_followup_on = f["next_followup_on"]
            if not lead.sheet:   # a lead already in the CRM keeps the list it first came in on
                lead.sheet, lead.sheet_type = sheet, sheet_type
            have = set((await session.execute(select(Contact.phone).where(Contact.lead_id == lead.id))).scalars())
            for c, p in g["phones"]:
                if c not in have and not await find_by_phone(c):
                    session.add(Contact(lead_id=lead.id, phone=c, phone_display=phones.display(p), is_primary=False, created_at=now))
            lead.updated_at = now
            filled += 1
        else:
            fields = {k: f.get(k) for k in FILL}
            fields["status"] = f.get("status") or "new"
            fields["next_followup_on"] = f.get("next_followup_on")
            fields["sheet"], fields["sheet_type"] = sheet, sheet_type
            if f.get("date"):
                fields["created_at"] = datetime.combine(f["date"], time(6, 30))   # noon in India, as UTC
            first_c, first_p = g["phones"][0]
            lead = await create_lead(fields, first_c, first_p, f.get("name"), g["owner"], current.user.id)
            for c, p in g["phones"][1:]:
                session.add(Contact(lead_id=lead.id, phone=c, phone_display=phones.display(p), is_primary=False, created_at=now))
            made += 1
        await followups.track(lead, current.user.id)
        session.add(Activity(lead_id=lead.id, user_id=current.user.id, kind="import", state="done",
                             remark=(f"From {body.filename[:100]}" + (f": {remark}" if remark else "")),
                             created_at=now, done_at=now))
        await session.flush()
    await audit(current.user.id, "leads_imported", "lead", None, file=body.filename[:100], sheet=sheet, sheet_type=sheet_type, new=made, filled=filled,
                skipped=len(problems_rows(problems)))
    await session.commit()
    return {**summary(rows, groups, problems), "done": True, "created": made, "filled": filled, "sheet": sheet,
            "sheet_type": sheet_type}
