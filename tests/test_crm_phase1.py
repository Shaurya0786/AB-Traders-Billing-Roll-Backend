"""Rates and reasons on leads, orders step by step, samples, time limits, whose turn an enquiry is, visits checked by
location, notifications, the team watch, the week, and backups. Every name and number here is made up."""
import io
import json
import os
import sqlite3
import zipfile
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from test_crm_leads import admin, bearer, new_lead, person, reason, sell  # noqa: F401  (admin is a fixture)

from backend.crm.common import IST, today

T = today()
day = lambda n: (T + timedelta(days=n)).isoformat()


def sql(q, *args):
    with sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1]) as c:
        return c.execute(q, args).fetchall()


hexid = lambda i: i.replace("-", "")


def log(client, tok, lead_id, outcome="interested", status=201, **kw):
    r = client.post(f"/crm/leads/{lead_id}/activities", headers=bearer(tok), json={"kind": "call", "outcome": outcome, "remark": "Spoke", **kw})
    assert r.status_code == status, r.text
    return r


def page(client, tok, lead_id):
    return client.get(f"/crm/leads/{lead_id}", headers=bearer(tok)).json()


def late(client, tok, lead_id):
    """The kinds under which this lead is past its limit."""
    groups = client.get("/crm/limits", headers=bearer(tok)).json()["groups"]
    return [g["kind"] for g in groups for i in g["items"] if i["id"] == lead_id]


def in_app(client, fn):
    """Run fn inside the app, with a database session of its own."""
    from backend.database import reset_session_context, session, set_session_context

    async def go():
        ctx = set_session_context(os.urandom(8).hex())
        try:
            return await fn()
        finally:
            await session.close()
            reset_session_context(ctx)
    return client.portal.call(go)


def run_at(client, when):
    from backend.crm import notify
    notify._ran.clear()
    return in_app(client, lambda: notify.run_due(when))


def weekday(n):
    """This hour and minute on the last n (0 Monday) up to today, Indian time."""
    d = T - timedelta(days=(T.weekday() - n) % 7)
    return lambda h, m=0: datetime(d.year, d.month, d.day, h, m, tzinfo=IST)


def news(client, tok):
    return client.get("/crm/alerts", headers=bearer(tok)).json()["news"]


# ---------- calls, rates, reasons ----------

def test_a_rate_is_kept_with_its_day_and_asked_about(client, admin):
    tok, _ = person(client, admin, "ph1rate", "office")
    a = new_lead(client, tok, "9100000001", firm="Rate Shop")["id"]
    log(client, tok, a, rate="Rs 18 a roll", followup_on=day(10), followup_time="16:00")
    l = page(client, tok, a)
    assert (l["lead"]["price_quoted"], l["lead"]["rate_on"], l["lead"]["followup_time"]) == ("Rs 18 a roll", T.isoformat(), "16:00")
    assert any(x["kind"] == "rate" for x in l["timeline"])
    assert l["limit"]["kind"] == "rate" and l["limit"]["on"] == day(3)      # asked for a decision before the far date
    sql("UPDATE crm_leads SET rate_on=?, last_contact_at=? WHERE id=?", day(-5), f"{day(-5)} 06:00:00", hexid(a))
    assert late(client, tok, a) == ["rate"]
    log(client, tok, a)                                                      # spoken to since: off the list
    assert late(client, tok, a) == []


def test_every_lead_closed_has_a_reason(client, admin):
    tok, _ = person(client, admin, "ph1why", "office")
    a, b, c = (new_lead(client, tok, f"910000001{i}")["id"] for i in range(3))
    assert reason(log(client, tok, a, "not_interested", 422, reason="Because")) == "bad_reason"
    log(client, tok, a, "not_interested", reason="Price")
    log(client, tok, b, "not_interested")            # a page opened before reasons were asked for
    log(client, tok, c, "wrong_number")
    assert [page(client, tok, x)["lead"]["lost_reason"] for x in (a, b, c)] == ["Price", "Not given", "Wrong number"]
    client.patch(f"/crm/leads/{a}", headers=bearer(tok), json={"status": "followup", "next_followup_on": day(1)})
    assert page(client, tok, a)["lead"]["lost_reason"] is None


def test_not_picked_is_counted_and_called_unreachable(client, admin):
    tok, _ = person(client, admin, "ph1ring", "office")
    a = new_lead(client, tok, "9100000021")["id"]
    for _ in range(4):
        log(client, tok, a, "no_answer", remark="Not picked")
    sql("UPDATE crm_leads SET next_followup_on=? WHERE id=?", day(-1), hexid(a))
    assert late(client, tok, a) == ["unreachable"]


# ---------- orders ----------

def test_an_order_goes_from_approval_to_the_next_order(client, admin):
    tok, _ = person(client, admin, "ph1order", "office")
    other, _ = person(client, admin, "ph1other", "office")
    a = new_lead(client, tok, "9100000031", firm="Order Shop")["id"]
    s = client.post(f"/crm/leads/{a}/sales", headers=bearer(tok), json={"amount": "5000", "ship_by": day(4)}).json()
    step = lambda t=tok, **b: client.post(f"/crm/sales/{s['id']}/stage", headers=bearer(t), json=b)
    assert s["order"] is None and reason(step(stage="packing")) == "not_approved"
    got = client.post(f"/crm/sales/{s['id']}/approve", headers=bearer(admin), json={}).json()["order"]
    assert (got["stage"], got["due"]) == ("approved", day(1))
    assert step(other, stage="packing").status_code == 404                    # someone else's customer
    assert reason(step(stage="reorder", due_on=day(30))) == "bad_stage"       # not yet shipped
    assert step(stage="packing").json()["order"]["due"] == day(4)             # the day promised
    assert reason(step(stage="shipped")) == "transport_required"
    o = step(stage="shipped", transport="Test Roadways", boxes=6).json()["order"]
    assert (o["transport"], o["bilty_no"], o["due"]) == ("Test Roadways", None, day(3))
    assert step(stage="shipped", transport="Test Roadways", bilty_no="B-12").json()["order"]["bilty_no"] == "B-12"
    assert page(client, tok, a)["lead"]["next_followup_on"] == day(3)         # ask whether it came
    sql("UPDATE crm_sales SET stage_due=? WHERE id=?", day(-2), hexid(s["id"]))
    assert late(client, tok, a) == ["shipped"]
    assert reason(step(stage="problem")) == "note_required"
    assert step(stage="problem", note="2 boxes wet").status_code == 200
    assert any(n["kind"] == "problem" and "Order Shop" in n["title"] for n in news(client, admin))
    assert step(stage="received").status_code == 200
    assert step(stage="feedback", note="Rolls print well").status_code == 200
    assert step(stage="reorder", due_on=day(30)).json()["order"]["due"] == day(30)
    assert [o["id"] for o in client.get("/crm/orders", headers=bearer(tok)).json()["orders"]] == [s["id"]]
    assert client.get("/crm/orders", headers=bearer(other)).json()["orders"] == []
    again = sell(client, tok, admin, a, amount="6000")                        # they ordered again: the old one is done
    assert [o["id"] for o in client.get("/crm/orders", headers=bearer(tok)).json()["orders"]] == [again["id"]]


# ---------- samples ----------

def test_samples_are_asked_about(client, admin):
    tok, _ = person(client, admin, "ph1sample", "office")
    a = new_lead(client, tok, "9100000041")["id"]
    x = client.post(f"/crm/leads/{a}/samples", headers=bearer(tok), json={"what": "57 x 15 rolls", "how": "Courier 991"}).json()
    assert (x["state"], x["due_on"]) == ("sent", day(3))
    l = page(client, tok, a)
    assert l["lead"]["status"] == "interested" and l["lead"]["next_followup_on"] == day(3) and l["limit"]["kind"] == "sample_sent"
    sql("UPDATE crm_samples SET due_on=? WHERE id=?", day(-1), hexid(x["id"]))
    assert late(client, tok, a) == ["sample_sent"]
    step = lambda **b: client.post(f"/crm/samples/{x['id']}", headers=bearer(tok), json=b)
    assert step(step="not_arrived").json()["due_on"] == day(2)
    assert step(step="arrived").json()["state"] == "arrived"
    assert page(client, tok, a)["limit"]["kind"] == "sample_arrived"
    assert reason(step(step="bad")) == "note_required"
    assert step(step="good").json()["state"] == "done"
    assert page(client, tok, a)["lead"]["temperature"] == "hot"
    assert reason(step(step="good")) == "done"


# ---------- limits ----------

def test_a_new_lead_is_called_by_the_next_day(client, admin):
    tok, uid = person(client, admin, "ph1new", "office")
    a = new_lead(client, admin, "9100000051", assigned_to=uid)["id"]
    todo = lambda: [i["id"] for g in client.get("/crm/alerts", headers=bearer(tok)).json()["todo"] for i in g["items"]]
    assert todo() == [a] and late(client, tok, a) == []
    sql("UPDATE crm_leads SET given_at=?, created_at=? WHERE id=?", *[f"{day(-3)} 06:00:00"] * 2, hexid(a))
    assert late(client, tok, a) == ["new_lead"]
    whole = client.get("/crm/limits", headers=bearer(admin)).json()
    assert {"name": "Ph1New", "count": 1} in whole["people"]
    log(client, tok, a)
    assert todo() == []


# ---------- website enquiries ----------

def test_enquiries_take_turns_and_say_when_the_firm_is_known(client, admin):
    from backend.inquiries.router import limiter
    limiter.reset()
    one, id1 = person(client, admin, "ph1webone", "office")
    two, id2 = person(client, admin, "ph1webtwo", "office")
    for i in (id1, id2):
        assert client.patch(f"/crm/staff/{i}", headers=bearer(admin), json={"takes_enquiries": True}).json()["user"]["takes_enquiries"]

    def ask(phone, firm):
        assert client.post("/inquiries", json={"full_name": "Web Person", "email": "a@example.com", "phone_number": phone, "company_name": firm, "message": "Need rolls"},
                           headers={"x-forwarded-for": "10.9.8.6"}).status_code == 201
        return sql("SELECT l.assigned_to, l.id FROM crm_leads l JOIN crm_contacts c ON c.lead_id = l.id WHERE c.phone LIKE ?", f"%{phone}")[0]
    try:
        a, b, c = ask("9100000061", "Web Alpha"), ask("9100000062", "Web Beta"), ask("9100000063", "Web Gamma")
        assert {a[0], b[0]} == {hexid(id1), hexid(id2)} and c[0] == a[0]
        assert any(n["kind"] == "enquiry" for n in news(client, one)) and any("Web Beta" in n["body"] for n in news(client, two))
        same = ask("9100000064", "web beta")                                  # the same firm: to whoever has it
        assert same[0] == b[0]
        assert "same firm" in " ".join(x["remark"] or "" for x in page(client, admin, str(UUID(same[1])))["timeline"])
        assert ask("9100000061", "Web Alpha")[1] == a[1]                      # the same number: the same lead
    finally:
        limiter.reset()
        for i in (id1, id2):
            client.patch(f"/crm/staff/{i}", headers=bearer(admin), json={"takes_enquiries": False})


# ---------- visits ----------

def test_visits_are_checked_by_location(client, admin):
    tok, uid = person(client, admin, "ph1field")
    a = new_lead(client, tok, "9100000071", firm="Visit Shop")["id"]

    def visit(lat, lng, minutes=10):
        r = client.post(f"/crm/leads/{a}/activities", headers=bearer(tok), json={"kind": "visit", "pending": True, "lat": lat, "lng": lng, "accuracy_m": 20})
        assert r.status_code == 201, r.text
        i = r.json()["activity"]["id"]
        if minutes:
            sql("UPDATE crm_activities SET created_at=datetime(created_at, ?) WHERE id=?", f"-{minutes} minutes", hexid(i))
        assert client.post(f"/crm/activities/{i}/done", headers=bearer(tok), json={"outcome": "interested", "remark": "Met"}).status_code == 200
        return i, next(x["proof"] for x in page(client, admin, a)["timeline"] if x["id"] == i)
    first, p = visit(30.9000, 75.8500)
    assert p["state"] == "check" and "First visit" in p["why"] and "30.900000,75.850000" in p["map"]
    assert client.post(f"/crm/activities/{first}/check", headers=bearer(tok), json={"ok": True}).status_code == 403
    assert client.post(f"/crm/activities/{first}/check", headers=bearer(admin), json={"ok": True}).json()["state"] == "ok"
    assert visit(30.9005, 75.8503)[1]["state"] == "ok"                        # about 60 m away
    assert "km" in visit(30.9400, 75.8500)[1]["why"]
    assert "minutes" in visit(30.9000, 75.8500, 1)[1]["why"]
    r = client.post(f"/crm/leads/{a}/activities", headers=bearer(tok), json={"kind": "visit", "outcome": "interested", "remark": "Met"})
    assert r.status_code == 201
    row = next(p for p in client.get("/crm/team", headers=bearer(admin)).json()["people"] if p["id"] == uid)
    assert (row["visits"], row["visits_shown"]) == (5, 2) and any("3 of 5 visits" in x for x in row["look"])


# ---------- notifications ----------

def test_news_is_told_once_and_read(client, admin):
    tok, uid = person(client, admin, "ph1bell", "office")
    a = new_lead(client, admin, "9100000081", firm="Bell Shop", assigned_to=uid)["id"]
    s = client.post(f"/crm/leads/{a}/sales", headers=bearer(tok), json={"amount": "900"}).json()
    assert any(n["title"].startswith("Sale to approve") for n in news(client, admin))
    client.post(f"/crm/sales/{s['id']}/reject", headers=bearer(admin), json={"reason": "Wrong amount"})
    assert client.get("/crm/alerts/count", headers=bearer(tok)).json()["unread"] >= 1
    assert "Bell Shop. Wrong amount" in [n["body"] for n in news(client, tok)]
    client.post("/crm/alerts/read", headers=bearer(tok))
    assert client.get("/crm/alerts/count", headers=bearer(tok)).json() == {"unread": 0, "newest": None}


def test_the_time_they_asked_for_a_call(client, admin):
    tok, _ = person(client, admin, "ph1time", "office")
    a = new_lead(client, tok, "9100000091", firm="Four PM Shop")["id"]
    log(client, tok, a, "call_back", followup_on=day(1), followup_time="16:00")
    d = T + timedelta(days=1)
    at = lambda h, m: datetime(d.year, d.month, d.day, h, m, tzinfo=IST)
    mine = lambda: [n["title"] for n in news(client, tok) if n["kind"] == "call_time"]
    run_at(client, at(15, 40))
    assert mine() == []
    run_at(client, at(15, 56)), run_at(client, at(16, 2))
    assert mine() == ["Call now: Four PM Shop"]


def test_the_day_is_summed_up_for_staff_and_admins(client, admin):
    tok, uid = person(client, admin, "ph1day", "office")
    a = new_lead(client, tok, "9100000101", firm="Late Shop")["id"]
    log(client, tok, a)
    sql("UPDATE crm_leads SET next_followup_on=? WHERE id=?", day(-1), hexid(a))
    mon, sat = weekday(0), weekday(5)
    kinds = lambda t: [n["kind"] for n in news(client, t)]
    run_at(client, mon(9, 0))
    assert "morning" not in kinds(tok)
    run_at(client, mon(9, 31)), run_at(client, mon(10, 0))
    assert kinds(tok).count("morning") == 1
    run_at(client, mon(18, 45)), run_at(client, mon(19, 0))
    assert kinds(tok).count("evening") == 1 and "Call back 1" in news(client, tok)[0]["body"]
    run_at(client, sat(18, 45))
    boss = news(client, admin)
    assert {"team", "week", "backup"} <= {n["kind"] for n in boss} and "week" not in kinds(tok)
    n = len(news(client, admin))
    run_at(client, weekday(6)(18, 45))                                        # Sunday: quiet
    assert len(news(client, admin)) == n


def test_the_scheduler_needs_its_key(client):
    assert client.post("/crm/notify/run", headers={"Authorization": "Bearer x"}).status_code == 401
    os.environ["CRON_SECRET"] = "test-cron"
    try:
        assert client.post("/crm/notify/run", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/crm/notify/run", headers={"Authorization": "Bearer test-cron"}).status_code == 200
    finally:
        os.environ.pop("CRON_SECRET")


def test_phones_get_a_locked_message(client, admin, monkeypatch):
    """A real browser key pair: what is sent opens with the phone's own key and says what the bell says."""
    import base64
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    import http_ece
    import requests
    tok, uid = person(client, admin, "ph1phone", "office")
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    key, secret = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
    device = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc123", "auth": b64(secret),
              "p256dh": b64(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))}
    add = lambda **kw: client.post("/crm/push", headers=bearer(tok), json={**device, **kw})
    assert reason(add()) == "push_off"
    server = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setenv("VAPID_PRIVATE_KEY", b64(server.private_numbers().private_value.to_bytes(32, "big")))
    monkeypatch.setenv("VAPID_PUBLIC_KEY", b64(server.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)))
    for bad in ("http://fcm.googleapis.com/x/y", "https://fcm.googleapis.com.evil.example/x", "https://169.254.169.254/latest", "https://a@fcm.googleapis.com/abc", "https://notify.windows.com.x/abc"):
        assert reason(add(endpoint=bad)) == "bad_device", bad
    sent, answer = [], [201]

    def post(self, url, data=None, headers=None, **kw):
        sent.append((url, json.loads(http_ece.decrypt(data, private_key=key, auth_secret=secret, version="aes128gcm"))))
        r = requests.Response()
        r.status_code = answer[0]
        return r
    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr(requests, "post", lambda url, **kw: post(None, url, **kw))
    assert add().status_code == 200 and sent[-1][1]["title"] == "Notifications are on"
    a = new_lead(client, admin, "9100000111", firm="Phone Shop")["id"]
    client.patch(f"/crm/leads/{a}", headers=bearer(admin), json={"assigned_to": uid})
    assert sent[-1][0] == device["endpoint"] and sent[-1][1] == {"title": "A lead was given to you", "body": "Phone Shop", "link": f"/lead/{a}"}
    answer[0] = 410                                                           # they switched it off on the phone
    b = new_lead(client, admin, "9100000112", firm="Phone Shop Two")["id"]
    client.patch(f"/crm/leads/{b}", headers=bearer(admin), json={"assigned_to": uid})
    assert sql("SELECT count(*) FROM crm_push_devices WHERE user_id=?", hexid(uid))[0][0] == 0


# ---------- the team, the week ----------

def test_the_same_people_called_again_and_again(client, admin):
    tok, uid = person(client, admin, "ph1again", "office")
    a, b = (new_lead(client, tok, f"910000012{i}", firm=f"Again {i}")["id"] for i in range(2))
    for _ in range(3):
        log(client, tok, a, "no_answer", remark="Not picked")
    sql("UPDATE crm_activities SET done_at=datetime(done_at, '-2 days'), created_at=datetime(created_at, '-2 days') WHERE lead_id=? AND kind='call' "
        "AND rowid IN (SELECT min(rowid) FROM crm_activities WHERE lead_id=? AND kind='call')", hexid(a), hexid(a))
    log(client, tok, b)
    me = lambda: next(p for p in client.get("/crm/team", headers=bearer(admin)).json()["people"] if p["id"] == uid)
    p = me()
    assert (p["calls"], p["people"], p["new_people"], p["repeat_people"], p["not_picked"], p["talked"]) == (3, 2, 1, 1, 2, 1)
    assert p["again"] == [{"id": a, "name": "Again 0", "times": 3}] and any("3 times or more" in x for x in p["look"])
    log(client, tok, a)                                                       # got through: no longer said
    assert me()["again"] == []
    assert client.get("/crm/team", headers=bearer(admin), params={"day": day(1)}).status_code == 422


def test_the_week_in_one_page(client, admin):
    tok, uid = person(client, admin, "ph1week", "office")
    a = new_lead(client, tok, "9100000131", firm="Week Shop")["id"]
    log(client, tok, a, rate="Rs 20")
    sell(client, tok, admin, a, amount="1234")
    w = client.get("/crm/week", headers=bearer(admin)).json()
    me = next(p for p in w["people"] if p["name"] == "Ph1Week")
    assert (me["calls"], me["new_people"], me["sales"], me["amount"]) == (1, 1, 1, "1234.00")
    assert w["running"] and w["rates_told"] >= 1 and w["now"]["orders"]["approved"] >= 1
    assert "91000001" not in json.dumps(w)                                    # no phone numbers
    empty = client.get("/crm/week", headers=bearer(admin), params={"ending": day(-100)}).json()
    assert empty["calls"] == 0 and not empty["running"]


# ---------- backups ----------

def test_a_backup_can_be_put_back(client, admin, tmp_path):
    b = client.post("/crm/backups", headers=bearer(admin)).json()
    r = client.get(f"/crm/backups/{b['id']}", headers=bearer(admin))
    assert r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert "password_hash" not in z.read("staff_users.json").decode() and "scrypt$" not in "".join(z.read(n).decode() for n in z.namelist())
    assert not {"staff_sessions.json", "crm_backups.json", "crm_push_devices.json"} & set(z.namelist())
    f = tmp_path / "b.zip"
    f.write_bytes(r.content)

    import subprocess
    import sys
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/new.db"}
    code = "import asyncio,sys; from backend.scripts.restore_backup import restore; print(asyncio.run(restore(sys.argv[1], 'new-pass-1')))"
    run = lambda: subprocess.run([sys.executable, "-c", code, str(f)], env=env, capture_output=True, text=True)
    first = run()
    assert first.returncode == 0, first.stderr
    with sqlite3.connect(tmp_path / "new.db") as c:
        for t in ("crm_leads", "crm_contacts", "crm_activities", "crm_sales", "crm_samples", "staff_users"):
            q = f"SELECT * FROM {t} ORDER BY id" if t != "staff_users" else "SELECT id, name, login, kind, created_at FROM staff_users ORDER BY id"
            tidy = lambda rows: [tuple(str(v).removesuffix(".000000") for v in r) for r in rows]
            assert tidy(c.execute(q)) == tidy(sql(q)), t
    again = run()
    assert again.returncode != 0 and "already has" in again.stderr            # never over one in use


def test_only_the_last_backups_are_kept(client, admin):
    from backend.crm.backup import KEEP
    for _ in range(KEEP + 1):
        client.post("/crm/backups", headers=bearer(admin))
    assert len(client.get("/crm/backups", headers=bearer(admin)).json()["backups"]) == KEEP


# ---------- what was ordered, the price quoted, and details that were missing ----------

GST = "03ABMPD5870E1ZW"   # the firm's own, printed on the website


def test_sale_keeps_what_was_ordered_and_fills_missing_details(client, admin):
    tok, _ = person(client, admin, "items1")
    lead = new_lead(client, tok, "9000007101")
    client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"price_quoted": "Rs 9 a roll", "city": "Ludhiana"})
    items = [{"what": "57 mm x 15 m", "quantity": 100, "unit": "roll", "rate": "8.50"}, {"what": "Labels 50 x 25", "quantity": 2, "rate": 110}]
    r = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(tok), json={
        "items": items, "missing": {"firm": "Test Mart", "name": "Asha", "address": "Test Road 1", "city": "Mohali", "gstin": GST.lower()}})
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["amount"] == "1070.00" and s["quoted"] == "Rs 9 a roll" and s["products"] == "57 mm x 15 m, Labels 50 x 25"
    assert s["items"][0] == {"what": "57 mm x 15 m", "quantity": "100", "unit": "roll", "rate": "8.50", "amount": "850.00", "quoted": None}
    l = page(client, tok, lead["id"])["lead"]
    assert (l["firm"], l["name"], l["address"], l["gstin"]) == ("Test Mart", "Asha", "Test Road 1", GST)
    assert l["city"] == "Ludhiana"   # already there: not overwritten
    waiting = client.get("/crm/sales/requests", headers=bearer(admin)).json()["sales"]
    assert next(x for x in waiting if x["id"] == s["id"])["address"] == "Test Road 1"
    client.post(f"/crm/sales/{s['id']}/approve", headers=bearer(admin), json={})
    o = next(x for x in client.get("/crm/orders", headers=bearer(tok)).json()["orders"] if x["id"] == s["id"])
    assert o["address"] == "Test Road 1" and len(o["items"]) == 2


def test_sale_items_refused(client, admin):
    tok, _ = person(client, admin, "items2")
    lead, other = new_lead(client, tok, "9000007102"), new_lead(client, tok, "9000007103")
    url = f"/crm/leads/{lead['id']}/sales"
    good = {"what": "57 x 15", "quantity": 10, "rate": 9}
    for bad in ({**good, "quantity": 0}, {**good, "rate": -1}, {**good, "what": "  "}, {**good, "quote_id": other["id"]}, {**good, "quantity": 9_999_999, "rate": 9_999_999}):
        assert client.post(url, headers=bearer(tok), json={"items": [bad]}).status_code == 422, bad
    # a wrong GST number stops the whole save: nothing half done
    assert client.post(url, headers=bearer(tok), json={"items": [good], "missing": {"address": "X", "gstin": "03WRONG"}}).status_code == 422
    p = page(client, tok, lead["id"])
    assert p["sales"] == [] and p["lead"]["address"] is None
    # the amount agreed may differ from the lines added up
    assert client.post(url, headers=bearer(tok), json={"items": [good], "amount": 85}).json()["amount"] == "85.00"


def test_samples_keep_the_rate_and_fill_the_address(client, admin):
    tok, _ = person(client, admin, "items3")
    lead = new_lead(client, tok, "9000007104")
    r = client.post(f"/crm/leads/{lead['id']}/samples", headers=bearer(tok), json={"what": "57 x 15, 2 rolls", "rate": "Rs 9 a roll", "missing": {"address": "Test Road 4", "city": "Mohali"}})
    assert r.status_code == 201 and r.json()["rate"] == "Rs 9 a roll", r.text
    p = page(client, tok, lead["id"])
    assert (p["lead"]["address"], p["lead"]["price_quoted"], p["lead"]["rate_on"]) == ("Test Road 4", "Rs 9 a roll", T.isoformat())
    # an imported lead with only its city in the address still needs one
    client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"address": "Mohali"})
    client.post(f"/crm/leads/{lead['id']}/samples", headers=bearer(tok), json={"what": "57 x 25", "missing": {"address": "Test Road 5"}})
    assert page(client, tok, lead["id"])["lead"]["address"] == "Test Road 5"
    # the same rate again is not told twice
    client.post(f"/crm/leads/{lead['id']}/samples", headers=bearer(tok), json={"what": "79 x 50", "rate": "Rs 9 a roll"})
    assert sum(a["kind"] == "rate" for a in page(client, tok, lead["id"])["timeline"]) == 1
