"""Who may do what, checked on the server.

1. Every CRM route is guarded by auth.staff or auth.admin (only setup and login are open), and the admin-only list
   is written out here, so a new route without a guard, or one that quietly stops being admin-only, fails.
2. Every admin route refuses office and field staff, whatever they send.
3. Staff never see or change another person's leads, calls, sales or payments, and the number check does not tell
   them whose a taken number is.
Every name and number here is made up."""
import uuid

import pytest
from fastapi.routing import APIRoute

from test_crm_leads import admin, bearer, new_lead, person, reason  # noqa: F401  (admin is a fixture)

PUBLIC = {("GET", "/crm/setup"), ("POST", "/crm/setup"), ("POST", "/crm/auth/login"),
          ("GET", "/crm/notify/run"), ("POST", "/crm/notify/run")}   # the scheduler: its own key, tested in test_crm_phase1
ADMIN_ONLY = {
    ("GET", "/crm/staff"), ("POST", "/crm/staff"), ("PATCH", "/crm/staff/{staff_id}"),
    ("POST", "/crm/staff/{staff_id}/password"), ("POST", "/crm/staff/{staff_id}/logout"),
    ("POST", "/crm/options"), ("PATCH", "/crm/options/{option_id}"),
    ("POST", "/crm/leads/{lead_id}/merge"), ("DELETE", "/crm/leads/{lead_id}"), ("GET", "/crm/leads/export/csv"),
    ("POST", "/crm/sales/{sale_id}/approve"), ("POST", "/crm/sales/{sale_id}/reject"),
    ("GET", "/crm/reports"), ("GET", "/crm/reports/person/{staff_id}"), ("GET", "/crm/entries/csv"), ("POST", "/crm/import/preview"), ("POST", "/crm/import/commit"),
    ("GET", "/crm/bank"), ("POST", "/crm/bank/give"), ("POST", "/crm/bank/daily"), ("POST", "/crm/bank/take-back"),
    ("POST", "/crm/bank/sheet-type"), ("POST", "/crm/documents/{document_id}/approve"),
              ("POST", "/crm/documents/{document_id}/reject"),
    ("POST", "/crm/activities/{activity_id}/check"), ("GET", "/crm/team"), ("GET", "/crm/week"),
    ("GET", "/crm/backups"), ("POST", "/crm/backups"), ("GET", "/crm/backups/{backup_id}"),
}


def crm_routes():
    from backend.crm import auth
    from backend.main import app

    def walk(routes):
        for r in routes:
            if isinstance(r, APIRoute):
                yield r
            elif hasattr(r, "original_router"):   # an included router
                yield from walk(r.original_router.routes)

    def calls(d):
        out = set()
        for x in d.dependencies:
            out |= {x.call} | calls(x)
        return out

    for r in walk(app.routes):
        if r.path.startswith("/crm"):
            c = calls(r.dependant)
            guard = "admin" if auth.admin in c else "staff" if auth.staff in c else None
            for m in r.methods:
                yield m, r.path, guard


def fill(path: str) -> str:
    return path.replace("{", "").replace("}", "").replace("staff_id", str(uuid.uuid4())) \
        .replace("option_id", str(uuid.uuid4())).replace("lead_id", str(uuid.uuid4())).replace("sale_id", str(uuid.uuid4())) \
        .replace("activity_id", str(uuid.uuid4())).replace("backup_id", str(uuid.uuid4())).replace("sample_id", str(uuid.uuid4())).replace("contact_id", str(uuid.uuid4()))


def call(client, method, path, token=None):
    return client.request(method, fill(path), headers=bearer(token) if token else {}, json={})


def test_every_route_is_guarded_on_the_server(client):
    routes = list(crm_routes())
    assert len(routes) > 30
    for m, p, guard in routes:
        if (m, p) in PUBLIC:
            continue
        assert guard, f"{m} {p} has no login check"
        assert (guard == "admin") == ((m, p) in ADMIN_ONLY), f"{m} {p} is {guard}-only; update ADMIN_ONLY only on purpose"
    assert ADMIN_ONLY <= {(m, p) for m, p, _ in routes}


def test_no_login_no_entry(client):
    for m, p, guard in crm_routes():
        if (m, p) not in PUBLIC:
            r = call(client, m, p)
            assert r.status_code == 401, f"{m} {p}: {r.status_code}"
            r = client.request(m, fill(p), headers={"Authorization": "Bearer made-up-token"}, json={})
            assert r.status_code == 401, f"{m} {p} with a made-up token: {r.status_code}"


@pytest.mark.parametrize("kind", ["field", "office"])
def test_admin_routes_refuse_staff(client, admin, kind):
    tok, my_id = person(client, admin, f"perm{kind}", kind=kind)
    for m, p, guard in crm_routes():
        if guard == "admin":
            r = call(client, m, p, tok)
            assert r.status_code == 403 and reason(r) == "admin_only", f"{m} {p}: {r.status_code} {r.text}"
    # making themselves an admin, or resetting someone's password, with a hand-made request
    r = client.patch(f"/crm/staff/{my_id}", headers=bearer(tok), json={"kind": "admin"})
    assert r.status_code == 403 and reason(r) == "admin_only"
    assert client.get("/crm/me", headers=bearer(tok)).json()["user"]["kind"] == kind
    # a field the page does not send for staff is refused, not ignored into a change
    lead = new_lead(client, tok, "900009000" + ("1" if kind == "field" else "2"))
    r = client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"assigned_to": my_id})
    assert r.status_code == 403 and reason(r) == "admin_only"


def test_staff_never_see_each_others_data(client, admin):
    a_tok, a_id = person(client, admin, "permfielda")
    b_tok, b_id = person(client, admin, "permfieldb")
    lead = new_lead(client, a_tok, "9000090101", firm="Made Up Prints", name="Asha")
    lid = lead["id"]
    started = client.post(f"/crm/leads/{lid}/activities", headers=bearer(a_tok), json={"kind": "call", "pending": True})
    assert started.status_code == 201, started.text
    sale = client.post(f"/crm/leads/{lid}/sales", headers=bearer(a_tok), json={"amount": "900"})
    assert sale.status_code == 201, sale.text
    sid, aid = sale.json()["id"], started.json()["activity"]["id"]

    # the number check and adding the same number: B learns it is taken, nothing else
    for match in (client.get("/crm/leads/lookup", headers=bearer(b_tok), params={"phone": "9000090101"}).json()["match"],
                  client.post("/crm/leads", headers=bearer(b_tok), json={"phone": "9000090101"}).json()["detail"]["match"]):
        assert match["mine"] is False and match["id"] is None
        assert not any(match[k] for k in ("firm", "name", "assigned_name", "status", "last_contact_at", "last_contact_name"))
    # the owner and the admin still get the details
    assert client.get("/crm/leads/lookup", headers=bearer(a_tok), params={"phone": "9000090101"}).json()["match"]["firm"] == "Made Up Prints"
    assert client.get("/crm/leads/lookup", headers=bearer(admin), params={"phone": "9000090101"}).json()["match"]["id"] == lid

    # the lead itself: as if it did not exist
    assert client.get(f"/crm/leads/{lid}", headers=bearer(b_tok)).status_code == 404
    for m, path, body in [
        ("PATCH", f"/crm/leads/{lid}", {"firm": "Changed"}),
        ("POST", f"/crm/leads/{lid}/contacts", {"phone": "9000090102"}),
        ("POST", f"/crm/leads/{lid}/activities", {"kind": "call", "outcome": "interested", "remark": "Asked for rates"}),
        ("POST", f"/crm/leads/{lid}/sales", {"amount": "100"}),
        ("POST", f"/crm/leads/{lid}/lost", {"reason": "Price"}),
        ("POST", f"/crm/activities/{aid}/done", {"outcome": "interested", "remark": "Asked for rates"}),
        ("DELETE", f"/crm/activities/{aid}", None),
        ("DELETE", f"/crm/sales/{sid}", None),
    ]:
        r = client.request(m, path, headers=bearer(b_tok), json=body)
        assert r.status_code == 404, f"{m} {path}: {r.status_code} {r.text}"

    # lists: none of A's things show up for B
    seen = str([client.get(u, headers=bearer(b_tok)).json() for u in
                ("/crm/leads", "/crm/leads?q=Made", "/crm/home", "/crm/sales", "/crm/payments/pending", "/crm/sales/requests", "/crm/entries")])
    assert "Made Up Prints" not in seen and lid not in seen and sid not in seen and "9000090101" not in seen

    # after approval, B still cannot record a payment on A's sale
    assert client.post(f"/crm/sales/{sid}/approve", headers=bearer(admin), json={}).status_code == 200
    assert client.post(f"/crm/sales/{sid}/payments", headers=bearer(b_tok), json={}).status_code == 404
    assert "Made Up Prints" in str(client.get("/crm/sales", headers=bearer(a_tok)).json())
