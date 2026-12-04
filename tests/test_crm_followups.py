"""Follow-ups as a record (done on time, done late, moved, missed), after-sale follow-ups, and the lead bank.
Every name and number here is made up."""
import os
import sqlite3
from datetime import timedelta

from test_crm_leads import admin, bearer, new_lead, person, reason  # noqa: F401  (admin is a fixture)


def db():
    return sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1])


def hexid(i: str) -> str:
    return i.replace("-", "")


def backdate(lead_id: str, due, set_on):
    """Make the lead's open follow-up as if set on set_on for due (a day that has passed)."""
    with db() as c:
        n = c.execute("UPDATE crm_followups SET due_on=?, set_on=? WHERE lead_id=? AND result IS NULL",
                      (due.isoformat(), set_on.isoformat(), hexid(lead_id))).rowcount
        c.execute("UPDATE crm_leads SET next_followup_on=? WHERE id=?", (due.isoformat(), hexid(lead_id)))
    assert n == 1


def log(client, tok, lead_id, outcome="interested", **kw):
    r = client.post(f"/crm/leads/{lead_id}/activities", headers=bearer(tok),
                    json={"kind": "call", "outcome": outcome, "remark": "Spoke to them", **kw})
    assert r.status_code == 201, r.text


def page(client, tok, lead_id):
    return client.get(f"/crm/leads/{lead_id}", headers=bearer(tok)).json()


def counts(client, admin, uid, days):
    """The person's follow-up counts over every month the given days fall in."""
    total: dict = {}
    for m in sorted({d.strftime("%Y-%m") for d in days}):
        r = client.get(f"/crm/reports/person/{uid}", headers=bearer(admin), params={"month": m})
        if r.status_code == 422:   # a month that has not started yet
            continue
        for k, v in r.json()["followups"].items():
            total[k] = total.get(k, 0) + v
    return total


def test_follow_ups_done_late_moved_missed_and_after_sale(client, admin):
    from backend.crm.common import today
    t = today()
    tok, uid = person(client, admin, "fupa")

    a = new_lead(client, tok, "9000060001", firm="Follow Test One")["id"]
    log(client, tok, a)                                     # R1: due in 3 days
    fu = page(client, tok, a)["followups"]
    assert [(f["state"], f["due_on"], f["kind"]) for f in fu] == [("upcoming", (t + timedelta(days=3)).isoformat(), "lead")]
    log(client, tok, a)                                     # R1 done on time; R2 open
    r = client.patch(f"/crm/leads/{a}", headers=bearer(tok), json={"next_followup_on": (t + timedelta(days=5)).isoformat()})
    assert r.status_code == 200                             # R2 moved before its day; R3 open
    backdate(a, t - timedelta(days=1), t - timedelta(days=3))
    log(client, tok, a)                                     # R3 done a day late; R4 open
    states = sorted(f["state"] for f in page(client, tok, a)["followups"])
    assert states == ["done", "done_late", "moved", "upcoming"]
    moved = next(f for f in page(client, tok, a)["followups"] if f["state"] == "moved")
    assert moved["moved_to"] == (t + timedelta(days=5)).isoformat()

    b = new_lead(client, tok, "9000060002", firm="Follow Test Two")["id"]
    log(client, tok, b)
    backdate(b, t - timedelta(days=2), t - timedelta(days=4))
    # marking it lost later does not hide the miss
    assert client.post(f"/crm/leads/{b}/lost", headers=bearer(tok), json={"reason": "Price"}).status_code == 200
    assert [f["state"] for f in page(client, tok, b)["followups"]] == ["missed"]

    days = [t + timedelta(days=d) for d in range(-4, 9)]
    got = counts(client, admin, uid, days)
    assert {k: got[k] for k in ("due", "done", "on_time", "late", "moved", "missed")} == \
        {"due": 4, "done": 2, "on_time": 1, "late": 1, "moved": 1, "missed": 1}

    # after a sale (approved): an after-sale follow-up a week on, or on the day picked
    c = new_lead(client, tok, "9000060003", firm="Follow Test Three")["id"]
    s = client.post(f"/crm/leads/{c}/sales", headers=bearer(tok), json={"amount": "500"}).json()
    assert page(client, tok, c)["followups"] == []          # not a customer until approved
    assert client.post(f"/crm/sales/{s['id']}/approve", headers=bearer(admin), json={}).status_code == 200
    fu = page(client, tok, c)["followups"]
    assert [(f["kind"], f["due_on"]) for f in fu] == [("after_sale", (t + timedelta(days=7)).isoformat())]
    assert page(client, tok, c)["lead"]["next_followup_on"] == (t + timedelta(days=7)).isoformat()
    log(client, tok, c)                                     # the after-sale call
    got = counts(client, admin, uid, days)
    assert got["after_sale_due"] == 1 and got["after_sale_done"] == 1 and got["done"] == 3

    d = new_lead(client, tok, "9000060004", firm="Follow Test Four")["id"]
    pick = (t + timedelta(days=12)).isoformat()
    s = client.post(f"/crm/leads/{d}/sales", headers=bearer(admin), json={"amount": "700", "followup_on": pick}).json()
    assert page(client, admin, d)["followups"][0]["due_on"] == pick
    r = client.post(f"/crm/leads/{d}/sales", headers=bearer(admin), json={"amount": "700", "followup_on": t.isoformat()})
    assert r.status_code == 422

    # the team table carries the same counts
    team = client.get("/crm/reports", headers=bearer(admin), params={"month": t.strftime("%Y-%m")}).json()["team"]
    me = next(p for p in team["people"] if p["id"] == uid)
    assert set(me["followups"]) >= {"due", "done", "on_time", "late", "missed", "moved"}
    assert team["total"]["followups"]["due"] >= me["followups"]["due"]


def bank_leads(client, admin, n, source):
    ids = []
    for i in range(n):
        r = client.post("/crm/leads", headers=bearer(admin), json={"phone": f"90000500{len(source)}{i:02d}", "source": source})
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    with db() as c:   # an imported list left unassigned: in the bank
        c.executemany("UPDATE crm_leads SET assigned_to=NULL WHERE id=?", [(hexid(i),) for i in ids])
    return ids


def test_lead_bank_give_out_daily_and_take_back(client, admin):
    a_tok, a_id = person(client, admin, "banka")
    b_tok, b_id = person(client, admin, "bankb")
    ids = bank_leads(client, admin, 9, "Bank List")

    # staff never see the bank or the leads in it
    assert client.get("/crm/bank", headers=bearer(a_tok)).status_code == 403
    assert client.post("/crm/bank/give", headers=bearer(a_tok), json={"people": [a_id], "each": 5}).status_code == 403
    assert all(client.get(f"/crm/leads/{i}", headers=bearer(a_tok)).status_code == 404 for i in ids)

    bank = client.get("/crm/bank", headers=bearer(admin), params={"source": "Bank List"}).json()
    assert bank["matching"] == 9 and any(s["value"] == "Bank List" and s["count"] == 9 for s in bank["by_source"])

    # an even split, in turn
    r = client.post("/crm/bank/give", headers=bearer(admin), json={"people": [a_id, b_id], "each": 3, "source": "Bank List"})
    assert r.status_code == 200, r.text
    assert [g["count"] for g in r.json()["given"]] == [3, 3]
    mine = client.get("/crm/leads", headers=bearer(a_tok), params={"source": "Bank List"}).json()
    assert mine["total"] == 3
    lead = page(client, a_tok, mine["leads"][0]["id"])
    assert any(e["kind"] == "given" and e["remark"] == "Given to Banka from the lead bank" for e in lead["timeline"])
    # hand-outs are not anyone's entries
    assert "given" not in client.get("/crm/entries", headers=bearer(admin)).json()["counts"]
    # the bank runs short: what is left is shared in turn
    r = client.post("/crm/bank/give", headers=bearer(admin), json={"people": [a_id, b_id], "each": 5, "source": "Bank List"})
    assert [g["count"] for g in r.json()["given"]] == [2, 1]
    # only active staff can be given leads
    r = client.post("/crm/bank/give", headers=bearer(admin), json={"people": [a_id, "00000000-0000-0000-0000-000000000000"], "each": 1})
    assert r.status_code == 422 and reason(r) == "bad_person"

    # every morning: up to N a day, counting what an admin gave them today
    bank_leads(client, admin, 4, "Bank Daily")
    assert client.post("/crm/bank/daily", headers=bearer(admin), json={"staff_id": a_id, "count": 7}).status_code == 200
    assert client.post("/crm/bank/daily", headers=bearer(a_tok), json={"staff_id": a_id, "count": 50}).status_code == 403
    before = client.get("/crm/leads", headers=bearer(a_tok)).json()["total"]   # 5 given today
    client.get("/crm/home", headers=bearer(a_tok))
    after = client.get("/crm/leads", headers=bearer(a_tok)).json()["total"]
    assert after - before == 2                                # 7 a day, 5 already given today
    client.get("/crm/home", headers=bearer(a_tok))
    assert client.get("/crm/leads", headers=bearer(a_tok)).json()["total"] == after   # once a day
    people = {p["id"]: p for p in client.get("/crm/bank", headers=bearer(admin)).json()["people"]}
    assert people[a_id]["daily_leads"] == 7 and people[a_id]["given_today"] == 7

    # not called within the days given: back in the bank (one called lead stays)
    called = client.get("/crm/leads", headers=bearer(b_tok), params={"source": "Bank List"}).json()["leads"][0]["id"]
    log(client, b_tok, called)
    with db() as c:
        c.execute("UPDATE crm_leads SET given_at=datetime('now','-5 days')")
        c.execute("UPDATE crm_leads SET last_contact_at=datetime('now') WHERE id=?", (hexid(called),))
    bank = client.get("/crm/bank", headers=bearer(admin)).json()
    assert {p["id"]: p["untouched"] for p in bank["people"]}[b_id] == 3
    r = client.post("/crm/bank/take-back", headers=bearer(admin), json={"days": 3, "staff_id": b_id})
    assert r.json()["count"] == 3
    left = client.get("/crm/leads", headers=bearer(b_tok)).json()
    assert [l["id"] for l in left["leads"]] == [called]
    assert client.get("/crm/bank", headers=bearer(admin), params={"source": "Bank List"}).json()["matching"] == 3
    back = client.get("/crm/leads", headers=bearer(admin), params={"source": "Bank List", "assigned_to": "none"}).json()["leads"]
    assert any(e["remark"] == "Back in the lead bank: Bankb had not called in 3 days" for e in page(client, admin, back[0]["id"])["timeline"])
