"""CRM leads, logging, follow-ups, sales, payments, lost, import and enquiries. Every name, number and amount here is
made up for the tests."""
import asyncio
import base64
import csv
import io
import os
from datetime import date, timedelta
from decimal import Decimal

import pytest

OWNER = {"name": "Owner", "login": "owner", "password": "owner-pass-1"}


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


def reason(r):
    return r.json()["detail"]["reason"]


@pytest.fixture
def admin(client):
    """The admin's token: logs in, or sets the CRM up when this file runs on its own."""
    r = client.post("/crm/auth/login", json={"login": OWNER["login"], "password": OWNER["password"]})
    if r.status_code != 200:
        os.environ["CRM_SETUP_CODE"] = "test-setup-code"
        r = client.post("/crm/setup", json={**OWNER, "setup_code": "test-setup-code"})
        os.environ.pop("CRM_SETUP_CODE", None)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def person(client, admin, login, kind="field"):
    """A staff member, logged in. Returns (token, id)."""
    r = client.post("/crm/staff", headers=bearer(admin),
                    json={"name": login.title(), "login": login, "kind": kind, "password": f"{login}-pass-1"})
    assert r.status_code in (201, 409), r.text
    r = client.post("/crm/auth/login", json={"login": login, "password": f"{login}-pass-1"})
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["user"]["id"]


def new_lead(client, tok, phone, **kw):
    r = client.post("/crm/leads", headers=bearer(tok), json={"phone": phone, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def sell(client, tok, admin, lead_id, **body):
    """A sale by a staff member, approved by the admin. Returns the approved sale."""
    r = client.post(f"/crm/leads/{lead_id}/sales", headers=bearer(tok), json=body)
    assert r.status_code == 201 and r.json()["approval"] == "pending", r.text
    r = client.post(f"/crm/sales/{r.json()['id']}/approve", headers=bearer(admin), json={})
    assert r.status_code == 200 and r.json()["approval"] == "approved", r.text
    return r.json()


# ---------- phones ----------

def test_phone_numbers_in_one_form():
    from backend.crm.phones import clean, split
    for raw in ("+91 90000-00001", "090000 00001", "919000000001", "9000000001", " 90000 00001 "):
        assert clean(raw) == "9000000001", raw
    assert clean("0161 2000001") == "1612000001"
    assert clean("12345") is None and clean("") is None and clean(None) is None
    assert split("90000 00001 / 90000 00002") == ["90000 00001", "90000 00002"]
    assert split("9000000001, 9000000002 or 9000000003") == ["9000000001", "9000000002", "9000000003"]


def test_money_from_text():
    from backend.crm.common import parse_money
    assert parse_money("₹1,23,456.78") == Decimal("123456.78")
    assert parse_money("Rs. 4,500/-") == Decimal("4500.00")
    assert parse_money("none") is None


# ---------- one lead per number ----------

def test_only_the_phone_is_required(client, admin):
    tok, _ = person(client, admin, "fielda")
    lead = new_lead(client, tok, "90000 10001")
    assert lead["phone"] == "9000010001" and lead["status"] == "new" and lead["assigned_name"] == "Fielda"
    r = client.post("/crm/leads", headers=bearer(tok), json={"phone": "123"})
    assert r.status_code == 422 and reason(r) == "bad_phone"


def test_the_same_number_is_never_a_second_lead(client, admin):
    tok, _ = person(client, admin, "fieldb")
    other, _ = person(client, admin, "fieldc")
    new_lead(client, tok, "9000010002", firm="Test Traders One", name="Asha")
    r = client.post("/crm/leads", headers=bearer(other), json={"phone": "+91 90000 10002"})
    assert r.status_code == 409 and reason(r) == "exists"
    m = r.json()["detail"]["match"]
    assert m["mine"] is False and m["id"] is None and m["assigned_name"] is None and m["firm"] is None   # taken, nothing more
    # looking it up while typing gives the same answer; the owner sees their own details
    look = client.get("/crm/leads/lookup", params={"phone": "090000-10002"}, headers=bearer(other)).json()
    assert look["phone"] == "9000010002" and look["match"]["mine"] is False and look["match"]["firm"] is None
    assert client.get("/crm/leads/lookup", params={"phone": "9000010002"}, headers=bearer(tok)).json()["match"]["firm"] == "Test Traders One"
    assert client.get("/crm/leads/lookup", params={"phone": "9000099999"}, headers=bearer(other)).json()["match"] is None
    # a second number on a lead is checked too
    lead = new_lead(client, other, "9000010003")
    r = client.post(f"/crm/leads/{lead['id']}/contacts", headers=bearer(other), json={"phone": "9000010002"})
    assert r.status_code == 409


def test_staff_see_only_their_own_leads(client, admin):
    tok, _ = person(client, admin, "fieldd")
    other, _ = person(client, admin, "fielde")
    mine = new_lead(client, tok, "9000010004", firm="Mine Co")
    assert client.get(f"/crm/leads/{mine['id']}", headers=bearer(other)).status_code == 404
    assert client.patch(f"/crm/leads/{mine['id']}", headers=bearer(other), json={"city": "X"}).status_code == 404
    ids = {l["id"] for l in client.get("/crm/leads", headers=bearer(other)).json()["leads"]}
    assert mine["id"] not in ids
    assert mine["id"] in {l["id"] for l in client.get("/crm/leads", params={"per_page": 200}, headers=bearer(admin)).json()["leads"]}


def test_list_filters_and_search(client, admin):
    tok, _ = person(client, admin, "fieldf")
    a = new_lead(client, tok, "9000010005", firm="Filter Hot Firm", temperature="hot", source="IndiaMART", city="Ludhiana")
    new_lead(client, tok, "9000010006", firm="Filter Cold Firm", temperature="cold", source="Referral")
    got = client.get("/crm/leads", params={"temperature": "hot"}, headers=bearer(tok)).json()
    assert [l["firm"] for l in got["leads"]] == ["Filter Hot Firm"]
    assert client.get("/crm/leads", params={"source": "Referral"}, headers=bearer(tok)).json()["total"] == 1
    assert client.get("/crm/leads", params={"q": "ludh"}, headers=bearer(tok)).json()["leads"][0]["id"] == a["id"]
    assert client.get("/crm/leads", params={"q": "10005"}, headers=bearer(tok)).json()["total"] == 1
    assert client.get("/crm/leads", params={"followup": "none"}, headers=bearer(tok)).json()["total"] == 2


def test_only_an_admin_gives_leads_away(client, admin):
    tok, uid = person(client, admin, "fieldg")
    _, other_id = person(client, admin, "fieldh")
    lead = new_lead(client, tok, "9000010007")
    r = client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"assigned_to": other_id})
    assert r.status_code == 403
    r = client.patch(f"/crm/leads/{lead['id']}", headers=bearer(admin), json={"assigned_to": other_id})
    assert r.status_code == 200 and r.json()["assigned_name"] == "Fieldh"


# ---------- logging ----------

def test_a_remark_and_an_outcome_are_needed(client, admin):
    tok, _ = person(client, admin, "fieldi")
    lead = new_lead(client, tok, "9000010008")
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": "call", "outcome": "interested"})
    assert r.status_code == 422 and reason(r) == "remark_required"
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": "call", "remark": "Asked for rates"})
    assert r.status_code == 422 and reason(r) == "outcome_required"


def test_outcomes_set_the_follow_up_and_temperature(client, admin):
    from backend.crm.common import today
    tok, _ = person(client, admin, "fieldj")
    lead = new_lead(client, tok, "9000010009")

    def log(outcome, **kw):
        r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok),
                        json={"kind": "call", "outcome": outcome, "remark": "Test remark", **kw})
        assert r.status_code == 201, r.text
        return r.json()["lead"]

    l = log("interested")
    assert l["status"] == "interested" and l["temperature"] == "hot"
    assert l["next_followup_on"] == (today() + timedelta(days=3)).isoformat() and l["last_contact_name"] == "Fieldj"
    l = log("call_back")
    assert l["status"] == "followup" and l["temperature"] == "warm" and l["next_followup_on"] == (today() + timedelta(days=1)).isoformat()
    for _ in range(3):
        l = log("no_answer")
    assert l["temperature"] == "cold"   # three calls in a row with no answer
    l = log("interested", followup_on=(today() + timedelta(days=10)).isoformat(), temperature="warm")
    assert l["next_followup_on"] == (today() + timedelta(days=10)).isoformat() and l["temperature"] == "warm"
    l = log("not_interested")
    assert l["status"] == "not_interested" and l["next_followup_on"] is None
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()
    assert len([a for a in page["timeline"] if a["kind"] == "call"]) == 7


def test_a_visit_is_started_then_logged_and_shows_in_to_log(client, admin):
    tok, _ = person(client, admin, "fieldk")
    lead = new_lead(client, tok, "9000010010", firm="Visit Firm", product="Thermal roll", city="Test Town")
    home = client.get("/crm/home", headers=bearer(tok)).json()
    assert lead["id"] in [l["id"] for l in home["to_log"]["new_leads"]]   # a new lead with nothing logged
    shown = next(l for l in home["to_log"]["new_leads"] if l["id"] == lead["id"])
    assert shown["product"] == "Thermal roll" and shown["city"] == "Test Town"   # home says what they want and where
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok),
                    json={"kind": "visit", "pending": True, "lat": 30.9, "lng": 75.85, "accuracy_m": 20})
    assert r.status_code == 201 and r.json()["activity"]["state"] == "pending" and r.json()["activity"]["has_location"]
    act = r.json()["activity"]["id"]
    home = client.get("/crm/home", headers=bearer(tok)).json()
    assert [p["id"] for p in home["to_log"]["pending"]] == [act]
    assert lead["id"] not in [l["id"] for l in home["to_log"]["new_leads"]]
    r = client.post(f"/crm/activities/{act}/done", headers=bearer(tok), json={"outcome": "interested"})
    assert r.status_code == 422   # still needs a remark
    r = client.post(f"/crm/activities/{act}/done", headers=bearer(tok), json={"outcome": "interested", "remark": "Send samples"})
    assert r.status_code == 200 and r.json()["activity"]["state"] == "done"
    assert client.get("/crm/home", headers=bearer(tok)).json()["to_log"]["pending"] == []


def test_a_visit_whatsapp_and_call_on_one_lead_are_logged_with_one_result(client, admin):
    tok, _ = person(client, admin, "fieldz")
    lead = new_lead(client, tok, "9000019903", firm="Together Firm")
    ids = [client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": k, "pending": True}).json()["activity"]["id"]
           for k in ("visit", "whatsapp", "call")]
    admins = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(admin), json={"kind": "call", "pending": True}).json()["activity"]["id"]
    other_lead = new_lead(client, tok, "9000019904", firm="Other Firm")
    elsewhere = client.post(f"/crm/leads/{other_lead['id']}/activities", headers=bearer(tok), json={"kind": "call", "pending": True}).json()["activity"]["id"]
    r = client.post(f"/crm/activities/{ids[0]}/done", headers=bearer(tok), json={"outcome": "interested", "remark": "Met and sent rates"})
    assert r.status_code == 200 and sorted(a["id"] for a in r.json()["also"]) == sorted(ids[1:])
    timeline = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()["timeline"]
    mine = [t for t in timeline if t["id"] in ids]
    assert len(mine) == 3 and all(t["state"] == "done" and t["outcome"] == "interested" and t["remark"] == "Met and sent rates" for t in mine)
    # another lead's call still waits
    assert [p["id"] for p in client.get("/crm/home", headers=bearer(tok)).json()["to_log"]["pending"]] == [elsewhere]
    # someone else's call on the same lead is theirs to log
    assert [p["id"] for p in client.get("/crm/home", headers=bearer(admin)).json()["to_log"]["pending"]] == [admins]


def test_entries_started_by_mistake_can_be_removed(client, admin):
    tok, _ = person(client, admin, "fieldz")
    other, _ = person(client, admin, "fieldy")
    lead = new_lead(client, tok, "9000019906", firm="Mistake Firm")
    start = lambda k: client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": k, "pending": True}).json()["activity"]["id"]
    ids = [start("visit"), start("call")]
    page = lambda: client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()
    assert page()["lead"]["last_contact_at"]                          # the visit counted as contact when it started
    assert client.delete(f"/crm/activities/{ids[0]}", headers=bearer(other)).status_code == 404   # not theirs
    for i in ids:
        assert client.delete(f"/crm/activities/{i}", headers=bearer(tok)).status_code == 200
    p = page()
    assert not [t for t in p["timeline"] if t["id"] in ids] and p["lead"]["last_contact_at"] is None   # as if never started
    assert not [x for x in client.get("/crm/home", headers=bearer(tok)).json()["to_log"]["pending"] if x["lead"]["id"] == lead["id"]]
    # a logged entry stays
    done = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok),
                       json={"kind": "call", "outcome": "interested", "remark": "Spoke"}).json()["activity"]["id"]
    assert client.delete(f"/crm/activities/{done}", headers=bearer(tok)).status_code == 409
    # a visit removed after a real contact goes back to that contact
    before = page()["lead"]["last_contact_at"]
    v = start("visit")
    assert page()["lead"]["last_contact_at"] != before
    client.delete(f"/crm/activities/{v}", headers=bearer(tok))
    assert page()["lead"]["last_contact_at"][:19] == before[:19]   # the call it was logged with


def test_sold_without_the_amount_keeps_a_follow_up_until_the_sale_is_entered(client, admin):
    from backend.crm.common import today
    tok, _ = person(client, admin, "fieldx")
    lead = new_lead(client, tok, "9000019905", firm="Sold Firm")
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": "call", "outcome": "sold", "remark": "Ordered"})
    assert r.status_code == 201
    l = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()["lead"]
    assert l["next_followup_on"] == (today() + timedelta(days=1)).isoformat() and l["status"] != "won"
    sell(client, tok, admin, lead["id"], amount="1000", payment="received")
    l = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()["lead"]
    assert l["status"] == "won" and l["next_followup_on"] != (today() + timedelta(days=1)).isoformat()


def test_follow_ups_due_show_on_home(client, admin):
    from backend.crm.common import today
    tok, _ = person(client, admin, "fieldl")
    lead = new_lead(client, tok, "9000010011", firm="Due Firm")
    client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"next_followup_on": today().isoformat()})
    due = client.get("/crm/home", headers=bearer(tok)).json()["followups"]["due"]
    assert [d["id"] for d in due] == [lead["id"]] and due[0]["overdue_days"] == 0


# ---------- money ----------

def test_sale_payment_and_pending(client, admin):
    from backend.crm.common import today
    tok, _ = person(client, admin, "fieldm")
    lead = new_lead(client, tok, "9000010012", firm="Sale Firm", source="Referral")
    r = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(tok), json={"payment": "pending"})
    assert r.status_code == 422 and reason(r) == "amount_required"
    sale = sell(client, tok, admin, lead["id"], amount="10000", payment="part", received="4000", credit_days=30)
    assert sale["payment_status"] == "part" and sale["balance"] == "6000.00"
    assert sale["due_on"] == (today() + timedelta(days=30)).isoformat()
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()
    assert page["lead"]["status"] == "won" and page["lead"]["credit_days"] == 30
    assert page["sales"][0]["payments"][0]["amount"] == "4000.00"

    pend = client.get("/crm/payments/pending", headers=bearer(tok)).json()
    assert pend["total"] == "6000.00" and pend["buckets"]["0_30"] == "6000.00"
    r = client.post(f"/crm/sales/{sale['id']}/payments", headers=bearer(tok), json={"amount": "7000"})
    assert r.status_code == 422 and reason(r) == "too_much"
    r = client.post(f"/crm/sales/{sale['id']}/payments", headers=bearer(tok), json={})   # the whole balance
    assert r.status_code == 201 and r.json()["payment_status"] == "received" and r.json()["due_on"] is None
    assert client.get("/crm/payments/pending", headers=bearer(tok)).json()["total"] == "0.00"

    home = client.get("/crm/home", headers=bearer(tok)).json()["sales_month"]
    assert home["amount"] == "10000.00" and home["count"] == 1 and home["by_person"] is None
    admin_home = client.get("/crm/home", headers=bearer(admin)).json()["sales_month"]
    assert any(p["name"] == "Fieldm" for p in admin_home["by_person"])
    assert client.get("/crm/sales", headers=bearer(tok)).json()["count"] == 1


def test_a_sale_with_no_firm_still_names_the_buyer(client, admin):
    lead = new_lead(client, admin, "9000019901", name="Made Up Buyer")
    r = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(admin), json={"amount": "1000", "payment": "pending"})
    assert r.status_code == 201
    row = next(s for s in client.get("/crm/sales", headers=bearer(admin)).json()["sales"] if s["lead_id"] == lead["id"])
    assert row["firm"] is None and row["name"] == "Made Up Buyer" and row["phone"] == "9000019901"


def test_a_customer_call_is_logged_as_all_good_or_a_complaint(client, admin):
    from backend.crm.common import today
    lead = new_lead(client, admin, "9000019902", name="Made Up Customer")
    assert client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(admin), json={"amount": "1000", "payment": "received"}).status_code == 201
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(admin), json={"kind": "call", "outcome": "all_good", "remark": "Rolls fine"})
    assert r.status_code == 201, r.text
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()["lead"]
    assert page["status"] == "won" and page["next_followup_on"] == (today() + timedelta(days=30)).isoformat()
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(admin), json={"kind": "call", "outcome": "complaint", "remark": "Roll too short"})
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()["lead"]
    assert page["status"] == "won" and page["next_followup_on"] == (today() + timedelta(days=1)).isoformat()


def test_a_staff_sale_counts_only_once_an_admin_approves_it(client, admin):
    tok, _ = person(client, admin, "fieldy")
    lead = new_lead(client, tok, "9000010030", firm="Approval Firm")
    r = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(tok), json={"amount": "2000", "payment": "part", "received": "500"})
    assert r.status_code == 201
    sale = r.json()
    assert sale["approval"] == "pending"
    # waiting: not in the person's sales, not a customer yet, no payments until approved
    home = client.get("/crm/home", headers=bearer(tok)).json()["sales_month"]
    assert home["amount"] == "0.00" and home["awaiting"] == {"amount": "2000.00", "count": 1}
    assert client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()["lead"]["status"] != "won"
    assert reason(client.post(f"/crm/sales/{sale['id']}/payments", headers=bearer(tok), json={})) == "not_approved"
    assert client.get("/crm/payments/pending", headers=bearer(tok)).json()["total"] == "0.00"
    # only an admin approves; it is in the admin's To log
    assert client.post(f"/crm/sales/{sale['id']}/approve", headers=bearer(tok), json={}).status_code == 403
    waiting = client.get("/crm/home", headers=bearer(admin)).json()["to_log"]["approvals"]
    assert sale["id"] in [w["id"] for w in waiting]
    assert sale["id"] in [w["id"] for w in client.get("/crm/sales/requests", headers=bearer(admin)).json()["sales"]]
    # the admin corrects the amount and approves
    assert reason(client.post(f"/crm/sales/{sale['id']}/approve", headers=bearer(admin), json={"amount": "400"})) == "below_received"
    r = client.post(f"/crm/sales/{sale['id']}/approve", headers=bearer(admin), json={"amount": "1800"})
    assert r.status_code == 200 and r.json()["amount"] == "1800.00" and r.json()["decided_by"] == "Owner"
    home = client.get("/crm/home", headers=bearer(tok)).json()["sales_month"]
    assert home["amount"] == "1800.00" and home["awaiting"]["count"] == 0
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()
    assert page["lead"]["status"] == "won" and any("approved (amount changed" in (t["remark"] or "") for t in page["timeline"])
    assert client.get("/crm/payments/pending", headers=bearer(tok)).json()["total"] == "1300.00"
    assert reason(client.post(f"/crm/sales/{sale['id']}/approve", headers=bearer(admin), json={})) == "decided"


def test_a_sale_request_can_be_rejected_or_withdrawn(client, admin):
    tok, _ = person(client, admin, "fieldz")
    lead = new_lead(client, tok, "9000010031")
    a = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(tok), json={"amount": "900"}).json()
    assert client.post(f"/crm/sales/{a['id']}/reject", headers=bearer(admin), json={"reason": ""}).status_code == 422
    r = client.post(f"/crm/sales/{a['id']}/reject", headers=bearer(admin), json={"reason": "Bill not made yet"})
    assert r.status_code == 200 and r.json()["approval"] == "rejected"
    mine = client.get("/crm/sales/requests", headers=bearer(tok)).json()["sales"]
    assert mine[0]["reject_reason"] == "Bill not made yet"
    assert client.get("/crm/home", headers=bearer(tok)).json()["sales_month"]["amount"] == "0.00"
    b = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(tok), json={"amount": "950"}).json()
    other, _ = person(client, admin, "fieldza")
    assert client.delete(f"/crm/sales/{b['id']}", headers=bearer(other)).status_code == 404
    assert client.delete(f"/crm/sales/{b['id']}", headers=bearer(tok)).status_code == 200
    assert client.get("/crm/home", headers=bearer(tok)).json()["sales_month"]["awaiting"]["count"] == 0


def test_an_admins_own_sale_needs_no_approval(client, admin):
    lead = new_lead(client, admin, "9000010032")
    r = client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(admin), json={"amount": "700"})
    assert r.status_code == 201 and r.json()["approval"] == "approved"


def test_other_staff_cannot_touch_a_sale(client, admin):
    tok, _ = person(client, admin, "fieldn")
    other, _ = person(client, admin, "fieldo")
    lead = new_lead(client, tok, "9000010013")
    sale = sell(client, tok, admin, lead["id"], amount="500")
    assert client.post(f"/crm/sales/{sale['id']}/payments", headers=bearer(other), json={}).status_code == 404


def test_lost_needs_a_reason_from_the_list(client, admin):
    tok, _ = person(client, admin, "fieldp")
    lead = new_lead(client, tok, "9000010014")
    r = client.post(f"/crm/leads/{lead['id']}/lost", headers=bearer(tok), json={"reason": "Made up reason"})
    assert r.status_code == 422 and reason(r) == "bad_reason"
    r = client.post(f"/crm/leads/{lead['id']}/lost", headers=bearer(tok), json={"reason": "Freight"})
    assert r.status_code == 200 and r.json()["status"] == "lost" and r.json()["lost_reason"] == "Freight"
    # a call that goes well reopens it
    r = client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok),
                    json={"kind": "call", "outcome": "interested", "remark": "Asked for rates"})
    assert r.json()["lead"]["status"] == "interested" and r.json()["lead"]["lost_reason"] is None
    rep = client.get("/crm/reports", headers=bearer(admin))
    assert rep.status_code == 200 and client.get("/crm/reports", headers=bearer(tok)).status_code == 403


def test_reorder_reminder_from_the_usual_gap(client, admin):
    tok, _ = person(client, admin, "fieldq")
    lead = new_lead(client, tok, "9000010015", firm="Reorder Firm")
    t = date.today()
    for days_ago in (70, 40, 10):   # every 30 days; the next is 20 days away
        sell(client, tok, admin, lead["id"], amount="1000", payment="received", sale_on=(t - timedelta(days=days_ago)).isoformat())
    assert lead["id"] not in [r["id"] for r in client.get("/crm/home", headers=bearer(tok)).json()["followups"]["reorders"]]
    sell(client, tok, admin, lead["id"], amount="1000", payment="received", sale_on=(t - timedelta(days=35)).isoformat())
    # sales now 70, 40, 35, 10 days ago: gaps 30, 5, 25, median 25, next due in 15 days: still not due
    for days_ago in (100, 130):
        sell(client, tok, admin, lead["id"], amount="1000", payment="received", sale_on=(t - timedelta(days=days_ago)).isoformat())
    reorders = client.get("/crm/home", headers=bearer(tok)).json()["followups"]["reorders"]
    assert lead["id"] not in [r["id"] for r in reorders]
    lead2 = new_lead(client, tok, "9000010016", firm="Due Reorder Firm")
    for days_ago in (60, 30, 0):
        sell(client, tok, admin, lead2["id"], amount="1000", payment="received", sale_on=(t - timedelta(days=days_ago + 31)).isoformat())
    reorders = client.get("/crm/home", headers=bearer(tok)).json()["followups"]["reorders"]
    assert lead2["id"] in [r["id"] for r in reorders]


def test_saving_a_quote_works_the_price_out_on_the_server(client, admin):
    from backend.database import async_session_factory
    from backend.models import PricingItem, PricingSetting

    async def seed():   # made-up rates, the same as the staff quote tests use
        async with async_session_factory() as db:
            for k, v in {"gst_rate": "0.18", "margin_dealer": "1.2", "margin_retail": "1.5", "dealer_moq_billing": "10000",
                         "thermal_paper_rate": "5", "thermal_builtin": "1.1", "thermal_width_2": "50", "thermal_width_3": "80",
                         "thermal_fixed_2": "1", "thermal_fixed_3": "2", "thermal_moq_boxes": "10",
                         "label_extra_length": "2", "label_extra_width": "2", "label_divisor": "500",
                         "label_moq_rolls": "50"}.items():
                if not await db.get(PricingSetting, k):
                    db.add(PricingSetting(key=k, value=Decimal(v)))
            if not await db.get(PricingItem, "rib-crm"):
                db.add(PricingItem(id="rib-crm", kind="ribbon", label="110 × 300", base_price=Decimal("100"), sort_order=5))
            await db.commit()
    asyncio.run(seed())
    tok, _ = person(client, admin, "fieldr")
    lead = new_lead(client, tok, "9000010017")
    r = client.post(f"/crm/leads/{lead['id']}/quotes", headers=bearer(tok),
                    json={"tier": "dealer", "product": "ribbon", "item_id": "rib-crm", "rolls": 10, "freight": "100"})
    assert r.status_code == 201, r.text
    q = r.json()["quote"]
    assert q["amount"] == "1200.00" and q["freight"] == "100.00"   # 10 rolls × ₹100 × dealer 1.2, made-up rates
    sale = sell(client, tok, admin, lead["id"], quote_id=q["id"])
    assert sale["amount"] == q["amount"]
    async def unseed():   # keep the made-up item out of the staff quote tests' lists
        async with async_session_factory() as db:
            await db.delete(await db.get(PricingItem, "rib-crm"))
            await db.commit()
    asyncio.run(unseed())
    # the staff calculator also opens with a CRM login, and refuses an ended one
    assert client.get("/staff/quote/options", headers=bearer(tok)).status_code == 200
    client.post("/crm/auth/logout", headers=bearer(tok))
    assert client.get("/staff/quote/options", headers=bearer(tok)).status_code == 401


# ---------- admins ----------

def test_merge_two_records(client, admin):
    tok, _ = person(client, admin, "fields")
    a = new_lead(client, tok, "9000010018", firm="Merge Keep")
    b = new_lead(client, tok, "9000010019", city="Jalandhar")
    client.post(f"/crm/leads/{b['id']}/activities", headers=bearer(tok), json={"kind": "call", "outcome": "call_back", "remark": "x"})
    assert client.post(f"/crm/leads/{a['id']}/merge", headers=bearer(tok), json={"other_id": b["id"]}).status_code == 403
    r = client.post(f"/crm/leads/{a['id']}/merge", headers=bearer(admin), json={"other_id": b["id"]})
    assert r.status_code == 200
    page = client.get(f"/crm/leads/{a['id']}", headers=bearer(admin)).json()
    assert {c["phone"] for c in page["lead"]["contacts"]} == {"9000010018", "9000010019"}
    assert page["lead"]["city"] == "Jalandhar" and any(t["kind"] == "call" for t in page["timeline"])
    assert client.get(f"/crm/leads/{b['id']}", headers=bearer(admin)).status_code == 404


def test_export_and_delete_are_for_admins(client, admin):
    tok, _ = person(client, admin, "fieldt")
    lead = new_lead(client, tok, "9000010020", firm="Export Firm")
    assert client.get("/crm/leads/export/csv", headers=bearer(tok)).status_code == 403
    r = client.get("/crm/leads/export/csv", headers=bearer(admin))
    assert r.status_code == 200 and "Export Firm" in r.text and r.text.startswith("Date,First Name,Firm Name,Phone")
    assert client.delete(f"/crm/leads/{lead['id']}", headers=bearer(tok)).status_code == 403
    assert client.delete(f"/crm/leads/{lead['id']}", headers=bearer(admin)).status_code == 200


def test_archiving_someone_moves_their_leads(client, admin):
    tok, uid = person(client, admin, "fieldu")
    _, to_id = person(client, admin, "fieldv")
    lead = new_lead(client, tok, "9000010021")
    r = client.patch(f"/crm/staff/{uid}", headers=bearer(admin), json={"active": False, "move_leads_to": to_id})
    assert r.status_code == 200
    assert client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()["lead"]["assigned_name"] == "Fieldv"


def test_lists_are_seeded_and_edited_by_admins(client, admin):
    tok, _ = person(client, admin, "fieldw")
    lists = client.get("/crm/options", headers=bearer(tok)).json()["lists"]
    assert "IndiaMART" in [o["value"] for o in lists["source"]] and "Freight" in [o["value"] for o in lists["lost_reason"]]
    assert client.post("/crm/options", headers=bearer(tok), json={"kind": "source", "value": "Trade fair"}).status_code == 403
    r = client.post("/crm/options", headers=bearer(admin), json={"kind": "source", "value": "Trade fair"})
    assert r.status_code == 201
    assert client.post("/crm/options", headers=bearer(admin), json={"kind": "source", "value": "trade fair"}).status_code == 409


def test_gst_number_is_optional_and_checked(client, admin):
    tok, _ = person(client, admin, "fieldgst")
    own = "03ABMPD5870E1ZW"   # the firm's own, printed on the website
    assert new_lead(client, tok, "9000071001")["gstin"] is None
    assert new_lead(client, tok, "9000071002", gstin="  ")["gstin"] is None
    lead = new_lead(client, tok, "9000071003", gstin=" 03abmpd 5870e1zw ")
    assert lead["gstin"] == own
    bad = {"gstin": own[:-1] + "X"}
    r = client.post("/crm/leads", headers=bearer(tok), json={"phone": "9000071004", **bad})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "bad_gstin"
    new_lead(client, tok, "9000071004")            # nothing was saved the first time
    edit = lambda **kw: client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json=kw)
    assert edit(**bad).status_code == 422
    assert edit(city="Test Town").json()["gstin"] == own
    assert edit(gstin="").json()["gstin"] is None


# ---------- import ----------

def sheet_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "First Name", "Firm Name", "Phone", "Industry Type", "Address of Firm", "Source",
                "Requirement Product", "Quantity / Order Value", "Price Quoted (INR)", "Status", "Next Follow-up",
                "Sale Closed", "Remarks", "Any Other Product Required?", "Remarks for Other Products"])
    w.writerows(rows)
    return base64.b64encode(buf.getvalue().encode()).decode()


def test_import_the_lead_sheet(client, admin):
    tok, uid = person(client, admin, "fieldx")
    new_lead(client, tok, "9000020001", firm=None)   # already in the CRM, with no firm name yet
    content = sheet_csv([
        ["01/11/2026", "Ravi", "Import Firm A", "90000 20002 / 90000 20003", "Textile", "Test address", "IndiaMART",
         "Thermal rolls", "50 boxes", "8.50", "Interested", "10/12/2026", "Open", "Wants samples", "Yes", "Labels too"],
        ["02/11/2026", "", "Import Firm B (known)", "+91 90000 20001", "Pharma", "", "Referral", "", "", "", "", "", "", "", "", ""],
        ["03/11/2026", "Ravi", "", "9000020003", "", "", "", "", "", "", "Not Interested", "", "", "Second row, same buyer", "No", ""],
        ["04/11/2026", "Nobody", "No Phone Firm", "n/a", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["05/11/2026", "Sold", "Import Firm C", "9000020004", "", "", "", "", "", "", "Interested", "", "Closed", "", "", ""],
    ])
    body = {"filename": "leads.csv", "content_base64": content, "assign_to": uid}
    assert client.post("/crm/import/preview", headers=bearer(tok), json=body).status_code == 403
    p = client.post("/crm/import/preview", headers=bearer(admin), json=body).json()
    assert p["rows"] == 5 and p["new_leads"] == 2 and p["existing_leads"] == 1 and p["skipped"] == 1 and p["merged_rows"] == 1
    assert client.get("/crm/leads/lookup", params={"phone": "9000020002"}, headers=bearer(admin)).json()["match"] is None  # preview saves nothing
    c = client.post("/crm/import/commit", headers=bearer(admin), json=body).json()
    assert c["created"] == 2 and c["filled"] == 1

    a = client.get("/crm/leads/lookup", params={"phone": "9000020003"}, headers=bearer(admin)).json()["match"]
    page = client.get(f"/crm/leads/{a['id']}", headers=bearer(admin)).json()
    lead = page["lead"]
    assert lead["firm"] == "Import Firm A" and lead["status"] == "not_interested"   # the later row's status
    assert {x["phone"] for x in lead["contacts"]} == {"9000020002", "9000020003"} and lead["assigned_name"] == "Fieldx"
    assert lead["created_at"].startswith("2026-11-01") and lead["next_followup_on"] == "2026-12-10"
    assert lead["other_products"] == "Labels too"
    assert "Wants samples" in page["timeline"][0]["remark"]
    known = client.get("/crm/leads/lookup", params={"phone": "9000020001"}, headers=bearer(admin)).json()["match"]
    assert known["firm"] == "Import Firm B (known)"   # an empty field filled, no second lead
    sold = client.get("/crm/leads/lookup", params={"phone": "9000020004"}, headers=bearer(admin)).json()["match"]
    assert sold["status"] == "won"
    r = client.post("/crm/import/preview", headers=bearer(admin), json={"filename": "x.pdf", "content_base64": content})
    assert r.status_code == 422


def test_import_a_telecaller_log(client, admin):
    """The telecaller sheet's own shape: title lines and a blank row around the headings, "Closed" next to Not
    Interested (a finished lead, not a sale), dates typed with spaces, the city inside the address. Made-up rows."""
    head = ["Date", "First Name", "Firm Name", "Phone", "Industry Type", "Address of Firm", "Source", "Requirement Product",
            "Quantity / Order Value", "Price Quoted (INR)", "Status", "Next Follow-up", "Sale Closed", "Remarks",
            "Any Other Product Required?", "Remarks for Other Products"]
    rows = [["TELECALLER CALL LOG"] + [""] * 15, ["Enter one row per lead/call."] + [""] * 15, [""] * 16, head, [""] * 16,
            ["01-Dec-2026", "Test Caller ", "Made Up Traders", "9000080001", "Other", "Test Town, Punjab", "IndiaMART",
             "POS Roll", "", "", "Interested", "02 - Dec - 2026", "Open", "Price given, follow up on WhatsApp", "", ""],
            ["01-Dec-2026", "Wrong Lead", "Made Up Plastics", "9000080002", "Other", "Other Town, Haryana", "IndiaMART",
             "Nothing", "", "", "Not Interested", "", "Closed", "Wrong Enquiry", "", ""]]
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    body = {"filename": "Telecaller_Call_Log.csv", "content_base64": base64.b64encode(buf.getvalue().encode()).decode()}
    p = client.post("/crm/import/preview", headers=bearer(admin), json=body).json()
    assert p["rows"] == 2 and p["new_leads"] == 2 and p["skipped"] == 0
    assert client.post("/crm/import/commit", headers=bearer(admin), json=body).json()["created"] == 2
    lead = lambda ph: next(l for l in client.get("/crm/leads", headers=bearer(admin), params={"q": ph}).json()["leads"])
    a, b = lead("9000080001"), lead("9000080002")
    assert a["status"] == "interested" and a["next_followup_on"] == "2026-12-02" and a["city"] == "Test Town"
    assert a["name"] == "Test Caller" and a["address"] == "Test Town, Punjab"
    assert b["status"] == "not_interested" and b["city"] == "Other Town"   # not a customer
    bank = client.get("/crm/bank", headers=bearer(admin), params={"source": "IndiaMART"}).json()
    assert bank["matching"] >= 1 and not any(x["value"] == "Other Town" for x in bank["by_city"])   # finished leads stay out


def test_price_told_on_the_phone_and_address_are_kept(client, admin):
    tok, _ = person(client, admin, "pricefield")
    lead = new_lead(client, tok, "9000080011", address="Shop 1, Test Market")
    assert lead["address"] == "Shop 1, Test Market"
    r = client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"price_quoted": "950 a box"})
    assert r.status_code == 200 and r.json()["price_quoted"] == "950 a box"


def test_import_an_excel_file(client, admin):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Leads list"])   # a title row above the headings
    ws.append(["Date", "First Name", "Firm Name", "Phone", "Status"])
    ws.append([date(2026, 10, 5), "Excel Person", "Excel Firm", 9000030001, "Interested"])
    buf = io.BytesIO()
    wb.save(buf)
    body = {"filename": "Leads.xlsx", "content_base64": base64.b64encode(buf.getvalue()).decode()}
    c = client.post("/crm/import/commit", headers=bearer(admin), json=body)
    assert c.status_code == 200, c.text
    assert c.json()["created"] == 1
    m = client.get("/crm/leads/lookup", params={"phone": "9000030001"}, headers=bearer(admin)).json()["match"]
    assert m["firm"] == "Excel Firm" and m["name"] == "Excel Person" and m["status"] == "interested"


# ---------- website enquiries ----------

def test_a_website_enquiry_becomes_a_lead(client, admin):
    from backend.inquiries.router import limiter
    limiter.reset()
    enquiry = {"full_name": "Web Buyer", "email": "buyer@example.com", "phone_number": "+91 90000 40001",
               "company_name": "Web Firm", "product_type": "Thermal rolls", "message": "Need 20 boxes"}
    assert client.post("/inquiries", json=enquiry).status_code == 201
    m = client.get("/crm/leads/lookup", params={"phone": "9000040001"}, headers=bearer(admin)).json()["match"]
    assert m and m["firm"] == "Web Firm" and m["assigned_name"] is None
    unassigned = client.get("/crm/leads", params={"assigned_to": "none", "per_page": 200}, headers=bearer(admin)).json()["leads"]
    lead = next(l for l in unassigned if l["phone"] == "9000040001")
    assert lead["source"] == "Website" and lead["temperature"] == "hot"
    # the same buyer again: no second lead, a new entry on the timeline
    assert client.post("/inquiries", json={**enquiry, "message": "Also labels"}).status_code == 201
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()
    assert len([t for t in page["timeline"] if t["kind"] == "enquiry"]) == 2
    limiter.reset()


# ---------- the admins' analytics ----------

def test_team_this_month(client, admin):
    tok, uid = person(client, admin, "teamone")
    lead = new_lead(client, tok, "9000010040")
    for outcome in ("no_answer", "call_back"):
        client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": "call", "outcome": outcome, "remark": "x"})
    client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": "visit", "outcome": "interested", "remark": "x"})
    sell(client, tok, admin, lead["id"], amount="3000")
    client.post(f"/crm/leads/{lead['id']}/sales", headers=bearer(tok), json={"amount": "100"})   # waiting
    team = client.get("/crm/reports", headers=bearer(admin)).json()["team"]["people"]
    me = next(p for p in team if p["id"] == uid)
    assert (me["call"], me["visit"], me["leads_added"], me["sales_amount"], me["sales_count"], me["waiting"]) == (2, 1, 1, "3000.00", 1, 1)
    rep = client.get("/crm/reports", headers=bearer(admin)).json()["team"]
    assert rep["total"]["call"] == sum(p["call"] for p in rep["people"]) and Decimal(rep["total"]["sales_amount"]) >= Decimal("3000")
    # an earlier month: none of this month's work, and the "now" columns still shown
    from backend.crm.common import today   # the Indian date the server goes by
    last = (today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    old = client.get("/crm/reports", headers=bearer(admin), params={"month": last}).json()["team"]
    me_then = next(p for p in old["people"] if p["id"] == uid)
    assert old["month"] == last and me_then["call"] == 0 and me_then["sales_count"] == 0 and me_then["waiting"] == 1
    nxt = (today().replace(day=28) + timedelta(days=5)).strftime("%Y-%m")
    assert client.get("/crm/reports", headers=bearer(admin), params={"month": nxt}).status_code == 422

    # one person: what they logged and how it went, leads, sales, trend and latest calls
    r = client.get(f"/crm/reports/person/{uid}", headers=bearer(admin)).json()
    a = r["activity"]
    assert r["person"]["name"] == "Teamone" and (a["call"], a["visit"], a["total"], a["active_days"]) == (2, 1, 3, 1)
    assert a["outcomes"] == {"no_answer": 1, "call_back": 1, "interested": 1}
    assert r["leads"]["added"] == 1 and r["leads"]["total"] == 1
    sl = r["sales"]
    assert (sl["amount"], sl["count"], sl["average"], sl["waiting_count"], sl["waiting_amount"]) == ("3000.00", 1, "3000.00", 1, "100.00")
    assert len(r["trend"]) == 6 and r["trend"][-1]["amount"] == "3000.00"
    assert len(r["recent"]) == 3 and r["recent"][0]["kind"] == "visit" and r["recent"][0]["remark"] == "x"
    assert client.get(f"/crm/reports/person/{uid}", headers=bearer(admin), params={"month": last}).json()["activity"]["total"] == 0
    assert client.get(f"/crm/reports/person/{uid}", headers=bearer(tok)).status_code == 403   # only admins


def test_staff_email_is_optional_and_checked(client, admin):
    r = client.post("/crm/staff", headers=bearer(admin),
                    json={"name": "Mail Person", "login": "mailperson", "kind": "office", "password": "mail-pass-1", "email": "Mail.Person@Example.com"})
    assert r.status_code == 201 and r.json()["user"]["email"] == "mail.person@example.com"
    uid = r.json()["user"]["id"]
    assert client.patch(f"/crm/staff/{uid}", headers=bearer(admin), json={"email": "not-an-email"}).status_code == 422
    assert client.patch(f"/crm/staff/{uid}", headers=bearer(admin), json={"clear_email": True}).json()["user"]["email"] is None


def test_leads_pages_of_ten_hold_each_lead_once(client, admin):
    for i in range(23):
        assert client.post("/crm/leads", headers=bearer(admin), json={"phone": f"90000985{i:02d}", "firm": f"Paged Shop {i}"}).status_code == 201
    seen, total, page = [], None, 1
    while True:
        r = client.get("/crm/leads", params={"q": "Paged Shop", "page": page, "per_page": 10}, headers=bearer(admin)).json()
        total = r["total"]
        if not r["leads"]:
            break
        assert len(r["leads"]) <= 10
        seen += [l["id"] for l in r["leads"]]
        page += 1
    assert total == 23 and len(seen) == 23 and len(set(seen)) == 23
