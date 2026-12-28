"""Put a CRM backup into an empty database:

    DATABASE_URL=... python -m backend.scripts.restore_backup crm-backup-2027-01-02.zip

It refuses a database that already has leads, so it can never overwrite one in use. Backups hold no passwords: it asks
for a new one for the first admin, who then sets everyone else's."""
import asyncio
import getpass
import json
import sys
import zipfile
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, insert, select

from ..crm import auth, backup
from ..crm.models import Lead, StaffUser
from ..database import Base, engine

READ = {datetime: datetime.fromisoformat, date: date.fromisoformat, Decimal: Decimal, UUID: UUID}


async def restore(path: str, password: str) -> dict:
    counts = {}
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for model in (Lead, StaffUser):
            if (await conn.execute(select(func.count()).select_from(model))).scalar_one():
                raise SystemExit("This database already has CRM data. Restore into an empty one.")
        locked, given = auth.hash_password(__import__("secrets").token_hex(16)), auth.hash_password(password)
        with zipfile.ZipFile(path) as z:
            have = set(z.namelist())
            for t in backup.tables():
                if f"{t.name}.json" not in have:
                    continue
                rows = json.loads(z.read(f"{t.name}.json"))
                first = True
                for r in rows:
                    for c in t.columns:
                        read = READ.get(c.type.python_type)
                        if read and r.get(c.name) is not None:
                            r[c.name] = read(r[c.name])
                    if t.name == "staff_users":
                        admin = first and r["kind"] == "admin" and r["active"]
                        r["password_hash"] = given if admin else locked
                        if admin:
                            first = False
                            counts["log in as"] = r["login"]
                if t.name == "crm_options":      # the starting lists may have been added already
                    await conn.execute(t.delete())
                for i in range(0, len(rows), 500):
                    await conn.execute(insert(t), rows[i:i + 500])
                counts[t.name] = len(rows)
    return counts


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    pw = getpass.getpass("New password for the first admin (8 letters or more): ")
    if len(pw) < 8:
        raise SystemExit("Too short.")
    for k, v in asyncio.run(restore(sys.argv[1], pw)).items():
        print(f"{k}: {v}")
