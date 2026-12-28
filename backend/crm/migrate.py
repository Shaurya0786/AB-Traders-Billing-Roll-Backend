"""Columns added after the tables were first made. create_all makes missing tables, not missing columns, so each
start adds any of these that are missing (cheap when they are all there)."""
import re
from collections import defaultdict

from sqlalchemy import inspect, select, update

from .models import Activity, Lead

NEW_COLUMNS = [
    ("crm_leads", "sheet_type", "VARCHAR(100)"),
    ("crm_leads", "sheet", "VARCHAR(200)"),
    ("staff_users", "daily_sheet_type", "VARCHAR(100)"),
    ("staff_users", "takes_enquiries", "BOOLEAN"),
    ("crm_leads", "followup_time", "VARCHAR(5)"),
    ("crm_leads", "rate_on", "DATE"),
    ("crm_leads", "shop_lat", "FLOAT"),
    ("crm_leads", "shop_lng", "FLOAT"),
    ("crm_leads", "shop_visit", "VARCHAR(36)"),
    ("crm_activities", "checked", "VARCHAR(3)"),
    ("crm_sales", "stage", "VARCHAR(12)"),
    ("crm_sales", "stage_on", "DATE"),
    ("crm_sales", "stage_due", "DATE"),
    ("crm_sales", "stage_note", "VARCHAR(300)"),
    ("crm_sales", "ship_by", "DATE"),
    ("crm_sales", "transport", "VARCHAR(100)"),
    ("crm_sales", "bilty_no", "VARCHAR(60)"),
    ("crm_sales", "boxes", "INTEGER"),
    ("crm_sales", "items", "TEXT"),
    ("crm_sales", "quoted", "VARCHAR(200)"),
]


async def add_columns(conn) -> set:
    """Add the missing columns; returns the (table, column) pairs added."""
    tables = {t for t, _, _ in NEW_COLUMNS}
    have = await conn.run_sync(lambda c: {t: {x["name"] for x in inspect(c).get_columns(t)} for t in tables})
    added = set()
    for table, col, kind in NEW_COLUMNS:
        if col not in have[table]:
            # IF NOT EXISTS: two cold starts at once must not trip over each other
            guard = "IF NOT EXISTS " if conn.dialect.name == "postgresql" else ""
            await conn.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN {guard}"{col}" {kind}')
            added.add((table, col))
    return added


def sheet_name(filename: str) -> str:
    """The name a list goes by: its file name without .xlsx or .csv."""
    return re.sub(r"\.(xlsx|csv)$", "", filename.strip(), flags=re.I).strip()[:200]


async def backfill_sheets(db) -> int:
    """Leads imported before leads had a sheet: the file named in their first import entry ("From <file>[: remark]")."""
    rows = (await db.execute(select(Activity.lead_id, Activity.remark).where(Activity.kind == "import")
                             .order_by(Activity.created_at))).all()
    first: dict = {}
    for lead_id, remark in rows:
        if lead_id in first or not (remark or "").startswith("From "):
            continue
        rest = remark[5:]
        m = re.match(r"(.+?\.(?:xlsx|csv))(?::|$)", rest, re.I)
        name = sheet_name(m.group(1) if m else rest.split(": ")[0])
        if name:
            first[lead_id] = name
    by_sheet = defaultdict(list)
    for lead_id, name in first.items():
        by_sheet[name].append(lead_id)
    for name, ids in by_sheet.items():
        for i in range(0, len(ids), 500):
            await db.execute(update(Lead).where(Lead.id.in_(ids[i:i + 500]), Lead.sheet.is_(None)).values(sheet=name))
    await db.commit()
    return len(first)
