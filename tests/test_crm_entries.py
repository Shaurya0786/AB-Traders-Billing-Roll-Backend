"""Entries: what each person put in, by date and kind. Admins see everyone's; staff only their own. Made-up data."""
from datetime import timedelta

from test_crm_leads import admin, bearer, new_lead, person, reason  # noqa: F401  (admin is a fixture)


def get(client, tok, **params):
    r = client.get("/crm/entries", headers=bearer(tok), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_entries_by_person_date_and_kind(client, admin):
    from backend.crm.common import today
    a_tok, a_id = person(client, admin, "entrya")
    b_tok, b_id = person(client, admin, "entryb")
    lead = new_lead(client, a_tok, "9000070001", firm="Entry Test Co", source="Website")
    client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(a_tok), json={"kind": "call", "outcome": "interested", "remark": "Wants a sample"})
    client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(a_tok), json={"kind": "visit", "pending": True})
    other = new_lead(client, b_tok, "9000070002", firm="Other Person Co")
    client.post(f"/crm/leads/{other['id']}/activities", headers=bearer(b_tok), json={"kind": "call", "outcome": "no_answer", "remark": "Busy"})

    # a lead added by hand is an entry, and on the lead's own history
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(a_tok)).json()
    assert any(e["kind"] == "added" and e["remark"] == "Lead added from Website" for e in page["timeline"])

    # staff: their own entries only, whatever they ask for
    mine = get(client, a_tok)
    assert mine["from"] == mine["to"] == today().isoformat()
    assert {e["user_id"] for e in mine["entries"]} == {a_id}
    assert mine["counts"] == {"added": 1, "call": 1, "visit": 1} and mine["total"] == 3
    assert mine["entries"][0]["kind"] == "visit" and mine["entries"][0]["state"] == "pending"   # newest first
    call = next(e for e in mine["entries"] if e["kind"] == "call")
    assert call["remark"] == "Wants a sample" and call["lead"] == "Entry Test Co" and call["lead_open"] is True
    r = client.get("/crm/entries", headers=bearer(a_tok), params={"user_id": b_id})
    assert r.status_code == 403 and reason(r) == "admin_only"
    assert "Other Person Co" not in str(mine)

    # admin: everyone, or one person, or one kind
    everyone = get(client, admin)
    assert {a_id, b_id} <= {e["user_id"] for e in everyone["entries"]}
    just_b = get(client, admin, user_id=b_id)
    assert {e["user_id"] for e in just_b["entries"]} == {b_id} and just_b["counts"] == {"added": 1, "call": 1}
    calls = get(client, admin, user_id=a_id, kind="call")
    assert [e["remark"] for e in calls["entries"]] == ["Wants a sample"]

    # dates: an earlier day has none of today's; a range that ends today has them; bad ranges are refused
    t = today()
    assert get(client, admin, user_id=a_id, **{"from": (t - timedelta(days=3)).isoformat(), "to": (t - timedelta(days=1)).isoformat()})["total"] == 0
    assert get(client, admin, user_id=a_id, **{"from": (t - timedelta(days=7)).isoformat(), "to": t.isoformat()})["total"] == 3
    for bad in ({"from": t.isoformat(), "to": (t - timedelta(days=1)).isoformat()},
                {"from": (t - timedelta(days=400)).isoformat(), "to": t.isoformat()}, {"kind": "anything"}):
        assert client.get("/crm/entries", headers=bearer(admin), params=bad).status_code == 422

    # the spreadsheet: admins only, recorded, and a remark typed as a formula stays text
    client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(a_tok), json={"kind": "note", "remark": "=1+1"})
    assert client.get("/crm/entries/csv", headers=bearer(a_tok)).status_code == 403
    r = client.get("/crm/entries/csv", headers=bearer(admin), params={"user_id": a_id})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    text = r.text
    assert text.splitlines()[0].startswith("Date,Time,Person,Entry") and "Wants a sample" in text and "'=1+1" in text
    assert "Other Person Co" not in text
