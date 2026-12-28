"""Is a visit true? What a person says (a visit logged) beside what the phone can show: where it was started, how far
that is from the shop, and how long it lasted. A phone's location can be faked, so this points at visits to ask about;
it does not prove anyone lied."""
from math import asin, cos, radians, sin, sqrt

from .models import Activity, Lead

NEAR_M = 200       # this close to the saved shop is the shop
SHORT_MIN = 3


def metres(lat1, lng1, lat2, lng2) -> float:
    a = sin(radians(lat2 - lat1) / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(radians(lng2 - lng1) / 2) ** 2
    return 12742000 * asin(sqrt(a))


def far(m: float) -> str:
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{round(m, -1):.0f} m"


def proof(a: Activity, lead: Lead) -> dict:
    """state: ok (verified), check (look at it), none (nothing to go by), with why, and a map link."""
    out = {"map": None if a.lat is None else f"https://www.google.com/maps/search/?api=1&query={a.lat:.6f},{a.lng:.6f}"}
    say = lambda state, why: {**out, "state": state, "why": why}
    if a.checked:
        return say("ok", "Checked by an admin") if a.checked == "ok" else say("none", "An admin marked this the wrong place")
    if a.lat is None:
        return say("none", "No location saved")
    if a.state == "pending":
        return say("none", "Started, result not logged")
    gap = metres(a.lat, a.lng, lead.shop_lat, lead.shop_lng) if lead.shop_lat is not None else None
    if gap is not None and gap > NEAR_M + min(a.accuracy_m or 0, 300):
        return say("check", f"{far(gap)} from the shop's saved place")
    if a.done_at and (a.done_at - a.created_at).total_seconds() < 1:
        return say("check", "Logged in one go, not started on arrival")
    if a.done_at and (a.done_at - a.created_at).total_seconds() < SHORT_MIN * 60:
        return say("check", f"Lasted under {SHORT_MIN} minutes")
    if lead.shop_visit == str(a.id):
        return say("check", "First visit: see the map, then mark it right")
    return say("ok", "At the shop's saved place")
