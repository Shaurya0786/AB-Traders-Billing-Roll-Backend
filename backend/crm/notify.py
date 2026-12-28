"""Notifications: the bell in the CRM and, on a phone that asked for them, a pop-up even when the CRM is closed.

Two kinds of thing are shown together:
- to do: what is due or past its limit (limits.py), worked out each time, so it goes away by itself once done;
- news: told once and kept (Notification): a lead given, a sale to approve, a call-back time that has come, the
  morning list, the evening's not-done list, and how the team did, for admins.

The timed ones (run_due) are made by whichever comes first: anyone's CRM asking for its bell count, or a scheduler
calling /crm/notify/run (which is what makes them arrive when nobody has the CRM open). Each is told once, by its key."""
import asyncio
import json
import logging
import os
from datetime import datetime, time, timedelta
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects import postgresql, sqlite

from ..database import session
from ..security import _matches
from . import auth
from .auth import Current, utcnow
from .common import IST, err, iso
from .models import Lead, Notification, PushDevice, StaffUser

router = APIRouter(prefix="/crm", tags=["crm"])
log = logging.getLogger("uvicorn")

KEEP_DAYS = 30
DEVICES = 5                                   # phones and computers a person can have notifications on
MORNING, MIDDAY, EVENING, NIGHT = time(9, 30), time(13, 0), time(18, 30), time(21, 0)
# the browsers' own push services: a "device" at any other address is refused, so this server cannot be made to call one
PUSH_HOSTS = ("fcm.googleapis.com", ".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
_ran: set = set()                             # timed slots this server has already done today


def lead_name(lead: Lead, contacts: list) -> str:
    return lead.firm or next((c.name for c in contacts if c.name), None) or "No name"


async def admins() -> list:
    return list((await session.execute(select(StaffUser.id).where(StaffUser.kind == "admin", StaffUser.active.is_(True)))).scalars())


async def tell(people, kind: str, title: str, body: Optional[str], link: Optional[str], key: Optional[str] = None) -> int:
    """News for these people. With a key, the same news is told once. Saved with the caller's commit; the phones are
    sent to after it (send_queued)."""
    db = session()
    insert = (postgresql if db.bind.dialect.name == "postgresql" else sqlite).insert
    now, new = utcnow(), 0
    for uid in set(people):
        res = await db.execute(insert(Notification).values(
            user_id=uid, key=key or f"{kind}:{os.urandom(8).hex()}", kind=kind, title=title[:160], body=(body or None) and body[:500],
            link=link, created_at=now).on_conflict_do_nothing(index_elements=["user_id", "key"]))
        if res.rowcount:
            new += 1
            db.info.setdefault("push", []).append((uid, {"title": title[:160], "body": (body or "")[:300], "link": link or "/home"}))
    return new


# ---------- phones ----------

def push_on() -> bool:
    return bool(os.getenv("VAPID_PRIVATE_KEY") and os.getenv("VAPID_PUBLIC_KEY"))


def _push(device: dict, message: dict) -> Optional[int]:
    """Send one message; the status when the push service refused it."""
    from pywebpush import WebPushException, webpush
    try:
        webpush({"endpoint": device["endpoint"], "keys": {"p256dh": device["p256dh"], "auth": device["auth"]}}, json.dumps(message),
                vapid_private_key=os.environ["VAPID_PRIVATE_KEY"], vapid_claims={"sub": "https://thermalpaperlabels.com"}, ttl=6 * 3600, timeout=4)
    except WebPushException as e:
        return e.response.status_code if e.response is not None else 0
    except Exception:
        return 0
    return None


async def send_queued() -> None:
    """After a commit: send what was told to the phones that asked. A phone that cannot be reached never breaks the
    request; one that switched notifications off (404, 410) is forgotten."""
    waiting = session().info.pop("push", None)
    if not waiting or not push_on():
        return
    try:
        rows = (await session.execute(select(PushDevice).join(StaffUser, StaffUser.id == PushDevice.user_id).where(
            PushDevice.user_id.in_({u for u, _ in waiting}), StaffUser.active.is_(True)))).scalars().all()
        jobs = [(d.id, {"endpoint": d.endpoint, "p256dh": d.p256dh, "auth": d.auth}, m) for u, m in waiting for d in rows if d.user_id == u]
        await session.commit()                 # give the connection back before waiting on the push services
        codes = await asyncio.gather(*(asyncio.to_thread(_push, d, m) for _, d, m in jobs))
        gone = {j[0] for j, c in zip(jobs, codes) if c in (404, 410)}
        if gone:
            await session.execute(delete(PushDevice).where(PushDevice.id.in_(gone)))
            await session.commit()
        bad = sum(c is not None and c not in (404, 410) for c in codes)
        if bad:
            log.warning("%s phone notifications were not sent", bad)
    except Exception as e:
        log.error("Could not send phone notifications (%s)", type(e).__name__)


async def after() -> None:
    """On every CRM route: once the route is done and its work saved, send the phones their notifications."""
    yield
    await send_queued()


class Device(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=1000)
    p256dh: str = Field(..., min_length=20, max_length=200, pattern=r"^[A-Za-z0-9_\-=+/]+$")
    auth: str = Field(..., min_length=8, max_length=100, pattern=r"^[A-Za-z0-9_\-=+/]+$")


@router.post("/push")
async def add_device(body: Device, current: Current = Depends(auth.staff)):
    if not push_on():
        raise err(409, "Phone notifications are not set up on the server yet.", "push_off")
    u = urlparse(body.endpoint)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.port not in (None, 443) or "@" in u.netloc or not any(host == h or (h[0] == "." and host.endswith(h)) for h in PUSH_HOSTS):
        raise err(422, "This browser cannot get notifications.", "bad_device")
    await session.execute(delete(PushDevice).where(PushDevice.endpoint == body.endpoint))   # a shared phone goes to whoever asked last
    old = (await session.execute(select(PushDevice.id).where(PushDevice.user_id == current.user.id).order_by(PushDevice.created_at.desc()).offset(DEVICES - 1))).scalars().all()
    if old:
        await session.execute(delete(PushDevice).where(PushDevice.id.in_(old)))
    session.add(PushDevice(user_id=current.user.id, **body.model_dump(), created_at=utcnow()))
    await session.flush()
    session().info.setdefault("push", []).append((current.user.id, {"title": "Notifications are on", "body": "This phone will be told about calls and follow-ups.", "link": "/alerts"}))
    await session.commit()
    return {"ok": True}


class DeviceOff(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=1000)


@router.post("/push/off")
async def remove_device(body: DeviceOff, current: Current = Depends(auth.staff)):
    await session.execute(delete(PushDevice).where(PushDevice.endpoint == body.endpoint, PushDevice.user_id == current.user.id))
    await session.commit()
    return {"ok": True}


# ---------- the timed ones ----------

def listed(rows: list[dict]) -> str:
    """"Call back 5, New leads to call 3": what a list holds, in one line."""
    from .limits import grouped
    return ", ".join(f"{g['title']} {g['count']}" for g in grouped(rows))


async def run_due(now: Optional[datetime] = None) -> int:
    """Make whatever is due at this moment (Indian time). Call-back times every day; the rest Monday to Saturday."""
    from . import backup, limits, team
    from .leads import contacts_of
    now = (now or datetime.now(IST)).astimezone(IST)
    d, at, new = now.date(), now.time(), 0

    soon = (now + timedelta(minutes=5)).strftime("%H:%M") if now.hour < 23 else "23:59"
    since = (now - timedelta(minutes=60)).strftime("%H:%M") if now.hour else "00:00"
    calls = (await session.execute(select(Lead).where(Lead.next_followup_on == d, Lead.followup_time <= soon, Lead.followup_time >= since,
                                                      Lead.assigned_to.is_not(None), Lead.status.not_in(("lost", "not_interested"))))).scalars().all()
    if calls:
        cs = await contacts_of([l.id for l in calls])
        for l in calls:
            new += await tell([l.assigned_to], "call_time", f"Call now: {lead_name(l, cs.get(l.id, []))}", f"They asked for a call at {clock(l.followup_time)}.",
                              f"/lead/{l.id}", key=f"call:{l.id}:{d}:{l.followup_time}")

    slot = None if d.weekday() == 6 else "morning" if MORNING <= at < MIDDAY else "midday" if MIDDAY <= at < time(15) else "evening" if EVENING <= at < NIGHT else None
    if slot and (slot, d) not in _ran:
        staff = (await session.execute(select(StaffUser).where(StaffUser.active.is_(True)))).scalars().all()
        boss = [u.id for u in staff if u.kind == "admin"]
        workers = [u for u in staff if u.kind != "admin"]
        rows = [] if slot == "midday" else await limits.due()
        if slot == "morning":
            for u in workers:
                mine = [r for r in rows if r["owner_id"] == str(u.id) and r["kind"] not in limits.ADMIN_ONLY]
                if mine:
                    new += await tell([u.id], "morning", f"{len(mine)} to do today", listed(mine), "/alerts", key=f"morning:{d}")
        elif slot == "midday":
            watch = await team.watch(d)
            quiet = [p for p in watch if not p["logged"]]
            for p in quiet:
                new += await tell([p["user"]], "quiet", "Nothing logged yet today", "Log each call and visit as you make it, so none is forgotten.", "/home", key=f"midday:{d}")
            if quiet:
                new += await tell(boss, "team", "Nothing logged by 1 pm", ", ".join(p["name"] for p in quiet), "/team", key=f"midday-team:{d}")
        else:
            for u in workers:
                left = [r for r in rows if r["owner_id"] == str(u.id) and r["kind"] not in limits.ADMIN_ONLY]
                if left:
                    new += await tell([u.id], "evening", f"{len(left)} not done today", listed(left), "/alerts", key=f"evening:{d}")
            for p in await team.watch(d, rows):
                look = p["look"]
                new += await tell(boss, "team", f"{p['name']} today: {p['calls']} calls, {p['new_people']} new, {p['repeat_people']} called before",
                                  " ".join(look) if look else "Nothing to look at.", "/team", key=f"team:{d}:{p['user']}")
            if d.weekday() == 5:
                new += await tell(boss, "week", "This week's report is ready", "Calls, visits, orders and sales, Sunday to Saturday.", "/week", key=f"week:{d}")
            old = utcnow() - timedelta(days=KEEP_DAYS)
            await session.execute(delete(Notification).where(Notification.created_at < old))
    if slot == "evening" and await backup.make_if_due():
        new += await tell(await admins(), "backup", "Backup made", "Download a copy to your computer, so there is one outside the CRM too.", "/backup", key=f"backup:{d}")
    await session.commit()
    if slot:
        _ran.difference_update({x for x in _ran if x[1] != d})
        _ran.add((slot, d))
    return new


def clock(t: str) -> str:
    h, m = map(int, t.split(":"))
    return f"{h % 12 or 12}:{m:02d} {'am' if h < 12 else 'pm'}"


@router.api_route("/notify/run", methods=["GET", "POST"])
async def run(authorization: Optional[str] = Header(default=None)):
    """For the scheduler, every few minutes: Authorization: Bearer <CRON_SECRET>. Off while CRON_SECRET is not set."""
    secret = os.getenv("CRON_SECRET")
    if not secret or not _matches(authorization, f"Bearer {secret}"):
        raise err(401, "Not allowed.", "bad_key")
    return {"told": await run_due()}


# ---------- the bell ----------

def out(n: Notification) -> dict:
    return {"id": str(n.id), "kind": n.kind, "title": n.title, "body": n.body, "link": n.link, "at": iso(n.created_at), "read": n.read_at is not None}


async def unread(user_id) -> int:
    return (await session.execute(select(func.count()).select_from(Notification).where(Notification.user_id == user_id, Notification.read_at.is_(None)))).scalar_one()


@router.get("/alerts/count")
async def count(current: Current = Depends(auth.staff)):
    """The bell: how much news is unread, and the newest of it. Asked every couple of minutes while the CRM is open."""
    me = current.user.id        # read first: after a rollback the row would have to be loaded again
    try:
        await run_due()
    except Exception as e:      # the bell still answers
        await session.rollback()
        log.error("Timed notifications failed (%s)", type(e).__name__)
    newest = (await session.execute(select(Notification).where(Notification.user_id == me, Notification.read_at.is_(None))
                                    .order_by(Notification.created_at.desc()).limit(1))).scalar_one_or_none()
    return {"unread": await unread(me), "newest": out(newest) if newest else None}


@router.get("/alerts")
async def alerts(current: Current = Depends(auth.staff)):
    from . import limits
    rows = await limits.due(None if current.is_admin else current.user.id)
    news = (await session.execute(select(Notification).where(Notification.user_id == current.user.id)
                                  .order_by(Notification.created_at.desc()).limit(60))).scalars().all()
    return {"todo": limits.grouped(rows), "todo_count": len(rows), "late_count": sum(r["late_days"] > 0 for r in rows),
            "news": [out(n) for n in news], "unread": sum(n.read_at is None for n in news),
            "push_key": os.getenv("VAPID_PUBLIC_KEY") if push_on() else None}


@router.post("/alerts/read")
async def read(current: Current = Depends(auth.staff)):
    """The person has seen their news."""
    await session.execute(update(Notification).where(Notification.user_id == current.user.id, Notification.read_at.is_(None)).values(read_at=utcnow()))
    await session.commit()
    return {"ok": True}
