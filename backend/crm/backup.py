"""A copy of the CRM's data once a week, by itself: a zip with one JSON file a table, the last 8 kept in the database.
They undo a mistake (leads deleted, a wrong import). For a copy that survives losing the database itself, an admin
downloads one. Passwords, logins and phone addresses are left out. To bring one back: scripts/restore_backup.py."""
import io
import json
import zipfile
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy import delete, func, select

from ..database import Base, session
from . import auth
from .auth import Current, audit, utcnow
from .common import err, iso
from .models import CRM_TABLES, Backup

router = APIRouter(prefix="/crm", tags=["crm"])

KEEP, EVERY_DAYS = 8, 7
LEAVE_OUT = {"staff_sessions", "crm_push_devices", "crm_notifications", "crm_backups"}
HIDE = {"staff_users": {"password_hash"}}


def tables() -> list:
    """Parents before children, so they can be put back in this order."""
    return [t for t in Base.metadata.sorted_tables if t.name in CRM_TABLES and t.name not in LEAVE_OUT and "login_attempt" not in t.name]


async def make(auto: bool) -> Backup:
    buf, total = io.BytesIO(), 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for t in tables():
            cols = [c for c in t.columns if c.name not in HIDE.get(t.name, ())]
            rows = [dict(zip([c.name for c in cols], r)) for r in (await session.execute(select(*cols))).all()]
            total += len(rows)
            z.writestr(f"{t.name}.json", json.dumps(rows, default=str, ensure_ascii=False))
    data = buf.getvalue()
    b = Backup(made_at=utcnow(), auto=auto, rows=total, size=len(data), data=data)
    session.add(b)
    await session.flush()
    old = (await session.execute(select(Backup.id).order_by(Backup.made_at.desc()).offset(KEEP))).scalars().all()
    if old:
        await session.execute(delete(Backup).where(Backup.id.in_(old)))
    return b


async def make_if_due() -> bool:
    last = (await session.execute(select(func.max(Backup.made_at)))).scalar_one()
    if last and last > utcnow() - timedelta(days=EVERY_DAYS, hours=-6):
        return False
    await make(True)
    return True


def out(b) -> dict:
    return {"id": str(b.id), "made_at": iso(b.made_at), "auto": b.auto, "rows": b.rows, "size": b.size}


@router.get("/backups")
async def backups(current: Current = Depends(auth.admin)):
    rows = (await session.execute(select(Backup.id, Backup.made_at, Backup.auto, Backup.rows, Backup.size).order_by(Backup.made_at.desc()))).all()
    return {"backups": [out(b) for b in rows]}


@router.post("/backups", status_code=201)
async def back_up_now(current: Current = Depends(auth.admin)):
    b = await make(False)
    await audit(current.user.id, "backup_made", "backup", b.id, rows=b.rows)
    await session.commit()
    return out(b)


@router.get("/backups/{backup_id}")
async def download(backup_id: UUID, current: Current = Depends(auth.admin)):
    b = await session.get(Backup, backup_id)
    if not b:
        raise err(404, "No such backup.", "not_found")
    await audit(current.user.id, "backup_downloaded", "backup", b.id)
    await session.commit()
    return Response(b.data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="crm-backup-{b.made_at:%Y-%m-%d}.zip"', "Cache-Control": "no-store"})
