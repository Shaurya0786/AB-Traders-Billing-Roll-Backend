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
    ahead = (t + timedelta(days=3)).month != t.month        # R1 and R2 are due next month: counted there, once it starts
    got = counts(client, admin, uid, days)
    assert {k: got[k] for k in ("due", "done", "on_time", "late", "moved", "missed")} == \
        {"due": 4 - 2 * ahead, "done": 2 - ahead, "on_time": 1 - ahead, "late": 1, "moved": 1 - ahead, "missed": 1}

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
    if (t + timedelta(days=7)).month != t.month:            # due next month: counted there, once it starts
        got["after_sale_due"], got["after_sale_done"], got["done"] = got["after_sale_due"] + 1, got["after_sale_done"] + 1, got["done"] + 1
    assert got["after_sale_due"] == 1 and got["after_sale_done"] == 1 and got["done"] == 3 - ahead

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


def test_sheets_and_sheet_types(client, admin):
    """Each lead remembers the list it came in on and what kind of list it is; the bank gives out by either."""
    from test_crm_leads import sheet_csv
    a_tok, a_id = person(client, admin, "sheeta")
    row = lambda phone, firm: ["01/11/2026", "", firm, phone, "", "", "", "", "", "", "", "", "", "", "", ""]
    one = {"filename": "Test Fair Nov.csv", "sheet_type": "Test Fair",
           "content_base64": sheet_csv([row(f"90000530{i:02d}", f"Fair Firm {i}") for i in range(4)])}
    p = client.post("/crm/import/preview", headers=bearer(admin), json=one).json()
    assert p["sheet"] == "Test Fair Nov" and p["sheet_type"] == "Test Fair"
    assert client.post("/crm/import/commit", headers=bearer(admin), json=one).json()["created"] == 4
    two = {"filename": "export.csv", "sheet": "Test Portal Dec", "sheet_type": "Test Portal",
           "content_base64": sheet_csv([row(f"90000531{i:02d}", f"Portal Firm {i}") for i in range(3)] + [row("9000053000", "Fair Firm 0")])}
    c = client.post("/crm/import/commit", headers=bearer(admin), json=two).json()
    assert c["created"] == 3 and c["filled"] == 1 and c["sheet"] == "Test Portal Dec"

    lead = client.get("/crm/leads/lookup", params={"phone": "9000053101"}, headers=bearer(admin)).json()["match"]
    lead = client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()["lead"]
    assert lead["sheet"] == "Test Portal Dec" and lead["sheet_type"] == "Test Portal"
    again = client.get("/crm/leads/lookup", params={"phone": "9000053000"}, headers=bearer(admin)).json()["match"]
    assert client.get(f"/crm/leads/{again['id']}", headers=bearer(admin)).json()["lead"]["sheet"] == "Test Fair Nov"  # keeps its first list
    # a new type typed at import goes on the admins' list
    types = [o["value"] for o in client.get("/crm/options", headers=bearer(admin)).json()["lists"]["sheet_type"]]
    assert {"Test Fair", "Test Portal"} <= set(types)
    assert client.get("/crm/leads", headers=bearer(admin), params={"sheet": "Test Portal Dec"}).json()["total"] == 3

    bank = client.get("/crm/bank", headers=bearer(admin), params={"sheet_type": "Test Fair"}).json()
    assert bank["matching"] == 4
    assert {s["value"]: s["count"] for s in bank["by_sheet"]}.get("Test Fair Nov") == 4
    assert "Test Portal Dec" not in {s["value"] for s in bank["by_sheet"]}       # the sheets of the picked type
    assert {s["value"]: s["count"] for s in bank["by_sheet_type"]}.get("Test Portal") == 3   # every type stays pickable
    r = client.post("/crm/bank/give", headers=bearer(admin), json={"people": [a_id], "each": 10, "sheet": "Test Portal Dec"})
    assert r.json()["total"] == 3
    mine = client.get("/crm/leads", headers=bearer(a_tok)).json()["leads"]
    assert {l["sheet"] for l in mine} == {"Test Portal Dec"}

    # every morning, only one type
    r = client.post("/crm/bank/daily", headers=bearer(admin), json={"staff_id": a_id, "count": 5, "sheet_type": "Test Fair"})
    assert r.json()["daily_sheet_type"] == "Test Fair"
    client.get("/crm/home", headers=bearer(a_tok))   # 3 given today, so 2 more, both from the fair
    mine = client.get("/crm/leads", headers=bearer(a_tok)).json()["leads"]
    assert sorted(l["sheet_type"] for l in mine) == ["Test Fair"] * 2 + ["Test Portal"] * 3
    people = {p["id"]: p for p in client.get("/crm/bank", headers=bearer(admin)).json()["people"]}
    assert people[a_id]["daily_sheet_type"] == "Test Fair"
    client.post("/crm/bank/daily", headers=bearer(admin), json={"staff_id": a_id, "count": 0})

    # a list's type can be set or changed afterwards, for all its leads
    assert client.post("/crm/bank/sheet-type", headers=bearer(a_tok), json={"sheet": "Test Fair Nov", "sheet_type": "X"}).status_code == 403
    r = client.post("/crm/bank/sheet-type", headers=bearer(admin), json={"sheet": "Test Fair Nov", "sheet_type": "Test Expo"})
    assert r.json()["count"] == 4
    assert client.get("/crm/bank", headers=bearer(admin), params={"sheet_type": "Test Expo"}).json()["matching"] == 2


def test_old_tables_get_the_sheet_columns_and_names():
    """A database made before sheets: the columns are added and imported leads get their file's name."""
    import asyncio
    import pathlib
    import tempfile
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from backend.crm.migrate import add_columns, backfill_sheets

    path = pathlib.Path(tempfile.mkdtemp()) / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE staff_users (id CHAR(32) PRIMARY KEY, name VARCHAR(100))")
        c.execute("CREATE TABLE crm_leads (id CHAR(32) PRIMARY KEY, firm VARCHAR(200))")
        c.execute("CREATE TABLE crm_sales (id CHAR(32) PRIMARY KEY)")
        c.execute("CREATE TABLE crm_activities (id CHAR(32) PRIMARY KEY, lead_id CHAR(32), kind VARCHAR(20), remark TEXT, created_at DATETIME)")
        for n, remark in enumerate(["From Old List.xlsx", "From Old List.xlsx: called twice", "From notes: x.csv", "Lead added"]):
            c.execute("INSERT INTO crm_leads VALUES (?, ?)", (f"{n:032d}", f"Old Firm {n}"))
            c.execute("INSERT INTO crm_activities VALUES (?, ?, ?, ?, '2026-11-01')",
                      (f"{n + 10:032d}", f"{n:032d}", "import" if n < 3 else "added", remark))

    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with engine.begin() as conn:
            added = await add_columns(conn)
        async with AsyncSession(engine) as s:
            n = await backfill_sheets(s)
        async with engine.begin() as conn:
            again = await add_columns(conn)
        await engine.dispose()
        return added, n, again

    added, n, again = asyncio.run(run())
    assert ("crm_leads", "sheet") in added and ("staff_users", "daily_sheet_type") in added and not again
    assert n == 3
    with sqlite3.connect(path) as c:
        assert [r[0] for r in c.execute("SELECT sheet FROM crm_leads ORDER BY id")] == ["Old List", "Old List", "notes: x", None]
