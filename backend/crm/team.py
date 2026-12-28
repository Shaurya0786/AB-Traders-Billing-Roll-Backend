"""For admins: how each person worked on a day, and the week in one page.

"look" lists things to ask the person about, not findings against them: a quick call may be a wrong number, and a day
with few calls may have been spent on visits."""
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from ..database import session
from . import auth, followups, visits
from .auth import Current
from .common import err, iso, money_text, today
from .entries import _utc
from .leads import contacts_of, names
from .models import Activity, Lead, Sale, Sample, StaffUser

router = APIRouter(prefix="/crm", tags=["crm"])

KINDS = ("call", "visit", "whatsapp", "meeting")
AGAIN_CALLS, AGAIN_DAYS = 3, 7     # called this often in these days and never got through
QUICK_SECONDS = 15                 # "talked" this soon after pressing Call
USUAL_DAYS = 14
FULL_DAY = 10                      # calls: below this usual, a slow day says nothing


async def done_between(d0: date, d1: date) -> list[Activity]:
    """Calls, visits, WhatsApps and meetings logged on the Indian days d0 to d1."""
    return (await session.execute(select(Activity).where(
        Activity.state == "done", Activity.kind.in_(KINDS), Activity.user_id.is_not(None),
        Activity.done_at >= _utc(d0), Activity.done_at < _utc(d1 + timedelta(days=1))).order_by(Activity.done_at))).scalars().all()


async def spoken_before(lead_ids, before: date) -> set:
    """Of these leads, the ones already contacted before this day."""
    ids = list(lead_ids)
    out: set = set()
    for i in range(0, len(ids), 500):
        out |= set((await session.execute(select(Activity.lead_id).where(Activity.lead_id.in_(ids[i:i + 500]), Activity.state == "done",
                                                                       Activity.kind.in_(KINDS), Activity.done_at < _utc(before)).distinct())).scalars())
    return out


def typed(a: Activity) -> bool:
    """Written in afterwards, not started with the Call button."""
    return (a.done_at - a.created_at).total_seconds() < 1


async def watch(d: date, rows: Optional[list] = None) -> list[dict]:
    """One row for each office and field person on this day. rows: what is due now (limits.due), when already known."""
    from .limits import ADMIN_ONLY, due, ist_day
    staff = (await session.execute(select(StaffUser).where(StaffUser.active.is_(True), StaffUser.kind != "admin").order_by(StaffUser.name))).scalars().all()
    rows = await due() if rows is None else rows
    past = await done_between(d - timedelta(days=USUAL_DAYS), d)
    day = [a for a in past if ist_day(a.done_at) == d]
    before = await spoken_before({a.lead_id for a in day}, d)
    week = [a for a in past if a.kind == "call" and ist_day(a.done_at) > d - timedelta(days=AGAIN_DAYS)]
    tries: dict = {}
    for a in week:
        tries.setdefault((a.user_id, a.lead_id), []).append(a.outcome)
    again = {k: len(v) for k, v in tries.items() if len(v) >= AGAIN_CALLS and all(o == "no_answer" for o in v)}
    need = {lid for _, lid in again} | {a.lead_id for a in day if a.kind == "visit"}
    leads = {l.id: l for l in (await session.execute(select(Lead).where(Lead.id.in_(need)))).scalars()} if need else {}
    cs = await contacts_of([lid for _, lid in again])

    out = []
    for u in staff:
        mine = [a for a in day if a.user_id == u.id]
        calls = [a for a in mine if a.kind == "call"]
        people = {a.lead_id for a in calls}
        other_days: dict = {}
        for a in past:
            if a.user_id == u.id and a.kind == "call" and ist_day(a.done_at) < d:
                other_days[ist_day(a.done_at)] = other_days.get(ist_day(a.done_at), 0) + 1
        usual = round(median(other_days.values())) if len(other_days) >= 3 else None
        by_hand = sum(typed(a) for a in calls)
        missed = sum(a.outcome == "no_answer" for a in calls)
        quick = sum(a.outcome not in ("no_answer", "wrong_number") and 1 <= (a.done_at - a.created_at).total_seconds() < QUICK_SECONDS for a in calls)
        proofs = [visits.proof(a, leads[a.lead_id]) for a in mine if a.kind == "visit" and a.lead_id in leads]
        shown = sum(p["state"] == "ok" for p in proofs)
        waiting = [r for r in rows if r["owner_id"] == str(u.id) and r["kind"] not in ADMIN_ONLY]
        late = [r for r in waiting if r["late_days"] > 0]
        fresh = sum(r["kind"] == "new_lead" for r in waiting)
        to_log = sum(r["kind"] == "to_log" for r in waiting)
        repeat = [{"id": str(lid), "name": leads[lid].firm or next((c.name for c in cs.get(lid, []) if c.name), None) or "No name", "times": n}
                  for (uid, lid), n in sorted(again.items(), key=lambda kv: -kv[1]) if uid == u.id and lid in leads]
        look = []
        if not mine:
            look.append("Nothing logged.")
        elif usual and usual >= FULL_DAY and len(calls) * 2 < usual:
            look.append(f"{len(calls)} calls, about {usual} on a usual day.")
        if fresh and people and not people - before:
            look.append(f"Called only old leads; {fresh} new ones are waiting.")
        if repeat:
            look.append(f"{len(repeat)} {'person' if len(repeat) == 1 else 'people'} called {AGAIN_CALLS} times or more in {AGAIN_DAYS} days with no answer.")
        if by_hand >= 5 and by_hand * 2 > len(calls):
            look.append(f"{by_hand} of {len(calls)} calls typed in, not started with the Call button.")
        if quick >= 3:
            look.append(f"{quick} calls logged as talked within {QUICK_SECONDS} seconds of pressing Call.")
        if len(proofs) > shown:
            look.append(f"{len(proofs) - shown} of {len(proofs)} visits not shown by location.")
        if to_log:
            look.append(f"{to_log} started and not logged.")
        if late:
            look.append(f"{len(late)} past the time limit.")
        out.append({"user": u.id, "id": str(u.id), "name": u.name, "kind": u.kind, "logged": len(mine), "calls": len(calls), "usual": usual,
                    "people": len(people), "new_people": len(people - before), "repeat_people": len(people & before),
                    "not_picked": missed, "talked": len(calls) - missed, "typed": by_hand, "quick": quick,
                    "visits": len(proofs), "visits_shown": shown, "new_waiting": fresh, "to_log": to_log, "late": len(late),
                    "first": iso(mine[0].done_at) if mine else None, "last": iso(mine[-1].done_at) if mine else None, "again": repeat[:20], "look": look})
    return out


@router.get("/team")
async def team_day(day: Optional[date] = None, current: Current = Depends(auth.admin)):
    d = day or today()
    if not today() - timedelta(days=180) <= d <= today():
        raise err(422, "Pick a day in the last 6 months.", "bad_date")
    return {"day": d.isoformat(), "today": d == today(), "people": [{k: v for k, v in p.items() if k != "user"} for p in await watch(d)]}


@router.get("/week")
async def week(ending: Optional[date] = None, current: Current = Depends(auth.admin)):
    """The week in one page, Sunday to Saturday; the week now running unless another Saturday is asked for."""
    from .limits import due
    t = today()
    d1 = ending or t
    d1 += timedelta(days=(5 - d1.weekday()) % 7)
    d0 = d1 - timedelta(days=6)
    if d0 > t or d1 < t - timedelta(days=370):
        raise err(422, "Pick a week in the last year.", "bad_date")
    who = await names()
    acts, prev = await done_between(d0, d1), await done_between(d0 - timedelta(days=7), d0 - timedelta(days=1))
    before = await spoken_before({a.lead_id for a in acts}, d0)
    visited = {a.lead_id for a in acts if a.kind == "visit"}
    leads = {l.id: l for l in (await session.execute(select(Lead).where(Lead.id.in_(visited)))).scalars()} if visited else {}
    fu = await followups.stats(d0, d1 + timedelta(days=1))
    sales = (await session.execute(select(Sale).where(Sale.approval == "approved", Sale.sale_on >= d0 - timedelta(days=7), Sale.sale_on <= d1))).scalars().all()
    now = [s for s in sales if s.sale_on >= d0]
    money = lambda rows: money_text(sum((s.amount for s in rows), Decimal("0")))

    people = []
    for uid in sorted({a.user_id for a in acts} | {u for u in fu if u} | {s.closed_by for s in now if s.closed_by}, key=lambda u: who.get(u, "")):
        mine = [a for a in acts if a.user_id == uid]
        calls = [a for a in mine if a.kind == "call"]
        met = {a.lead_id for a in calls}
        went = [visits.proof(a, leads[a.lead_id])["state"] for a in mine if a.kind == "visit" and a.lead_id in leads]
        f = fu.get(uid, followups.blank())
        sold = [s for s in now if s.closed_by == uid]
        people.append({"name": who.get(uid, "—"), "calls": len(calls), "talked": sum(a.outcome != "no_answer" for a in calls),
                       "new_people": len(met - before), "repeat_people": len(met & before), "visits": len(went), "visits_shown": went.count("ok"),
                       "followups_due": f["due"], "followups_done": f["done"], "sales": len(sold), "amount": money(sold)})

    count = lambda *w: session.execute(select(func.count()).select_from(Lead).where(*w))
    in_week = lambda col: (col >= _utc(d0), col < _utc(d1 + timedelta(days=1)))
    lost: dict = {}
    for (why, n) in (await session.execute(select(Lead.lost_reason, func.count()).where(
            Lead.status.in_(followups.CLOSED_STATUSES), *in_week(Lead.last_contact_at)).group_by(Lead.lost_reason))).all():
        lost[why or "Not given"] = lost.get(why or "Not given", 0) + n
    stages: dict = {}
    for stage, n in (await session.execute(select(Sale.stage, func.count()).where(Sale.approval == "approved", Sale.stage.is_not(None), Sale.stage != "done").group_by(Sale.stage))).all():
        stages[stage] = n
    owed = (await session.execute(select(Sale).where(Sale.approval == "approved", Sale.payment_status != "received"))).scalars().all()
    overdue = [s for s in owed if s.due_on and s.due_on < t]
    left = lambda rows: money_text(sum((s.amount - s.received for s in rows), Decimal("0")))
    calls_now, calls_prev = [a for a in acts if a.kind == "call"], [a for a in prev if a.kind == "call"]
    over = [r for r in await due() if r["late_days"] > 0]
    kinds: dict = {}
    from .limits import KINDS as TITLES
    for r in over:
        kinds[TITLES[r["kind"]]] = kinds.get(TITLES[r["kind"]], 0) + 1
    return {
        "from": d0.isoformat(), "to": d1.isoformat(), "running": d1 >= t,
        "calls": len(calls_now), "calls_before": len(calls_prev), "talked": sum(a.outcome != "no_answer" for a in calls_now),
        "visits": sum(a.kind == "visit" for a in acts), "visits_shown": sum(p["visits_shown"] for p in people),
        "leads_added": (await count(*in_week(Lead.created_at))).scalar_one(), "rates_told": (await count(Lead.rate_on >= d0, Lead.rate_on <= d1)).scalar_one(),
        "samples": (await session.execute(select(func.count()).select_from(Sample).where(Sample.sent_on >= d0, Sample.sent_on <= d1))).scalar_one(),
        "sales": {"count": len(now), "amount": money(now), "before": money([s for s in sales if s.sale_on < d0])},
        "people": people, "lost": [{"reason": k, "count": v} for k, v in sorted(lost.items(), key=lambda kv: -kv[1])],
        "now": {"orders": stages, "owed": left(owed), "overdue": left(overdue), "overdue_count": len(overdue), "past_limit": len(over),
                "past_limit_by": [{"title": k, "count": v} for k, v in kinds.items()]},
    }
