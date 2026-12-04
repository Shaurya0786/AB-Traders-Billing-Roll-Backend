"""CRM step 1: first owner setup, login, one session at a time, 8 hour expiry, lockout, passwords, staff list."""
import asyncio
from datetime import timedelta

import pytest

SETUP = "test-setup-code"
OWNER = {"name": "Owner", "login": "owner", "password": "owner-pass-1"}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def reason(r):
    return r.json()["detail"]["reason"]


def run(coro):
    return asyncio.run(coro)


async def _sql(fn):
    from backend.database import async_session_factory
    async with async_session_factory() as db:
        out = await fn(db)
        await db.commit()
        return out


@pytest.fixture(scope="module")
def owner_setup(client, monkeypatch_module):
    monkeypatch_module.setenv("CRM_SETUP_CODE", SETUP)
    assert client.get("/crm/setup").json() == {"open": True}
    assert client.post("/crm/setup", json={**OWNER, "setup_code": "wrong"}).status_code == 401
    r = client.post("/crm/setup", json={**OWNER, "setup_code": SETUP})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["kind"] == "admin"
    return r.json()["token"]


@pytest.fixture
def owner_token(client, owner_setup):
    """A fresh owner login for each test (one login at a time: an earlier test's login may have ended)."""
    r = client.post("/crm/auth/login", json={"login": OWNER["login"], "password": OWNER["password"]})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


def login(client, name, password):
    return client.post("/crm/auth/login", json={"login": name, "password": password})


def add_staff(client, owner_token, login_name, kind="office", password="temp-pass-1"):
    r = client.post("/crm/staff", headers=bearer(owner_token),
                    json={"name": login_name.title(), "login": login_name, "kind": kind, "password": password})
    assert r.status_code == 201, r.text
    return r.json()["user"]


def ready(client, owner_token, login_name, kind="office"):
    """A staff member added by the owner (password f"{login_name}-own-pass") and logged in; returns their token."""
    add_staff(client, owner_token, login_name, kind, password=f"{login_name}-own-pass")
    r = login(client, login_name, f"{login_name}-own-pass")
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_setup_is_closed_without_a_code(client, monkeypatch):
    monkeypatch.delenv("CRM_SETUP_CODE", raising=False)
    assert client.get("/crm/setup").json() == {"open": False}
    assert client.post("/crm/setup", json={**OWNER, "setup_code": "anything"}).status_code == 403


def test_setup_works_once(client, owner_setup):
    assert client.get("/crm/setup").json() == {"open": False}
    r = client.post("/crm/setup", json={**OWNER, "login": "second", "setup_code": SETUP})
    assert r.status_code == 403 and reason(r) == "setup_closed"


def test_passwords_and_session_codes_are_not_stored(client, owner_setup, owner_token):
    from sqlalchemy import select
    from backend.crm.models import StaffSession, StaffUser

    async def check(db):
        u = (await db.execute(select(StaffUser).where(StaffUser.login == "owner"))).scalar_one()
        sessions = (await db.execute(select(StaffSession.token_hash))).scalars().all()
        return u.password_hash, sessions

    stored, hashes = run(_sql(check))
    assert stored.startswith("scrypt$") and OWNER["password"] not in stored
    assert owner_token not in hashes and all(len(h) == 64 for h in hashes)


def test_login_me_logout(client, owner_token):
    r = login(client, "Owner ", OWNER["password"])  # case and spaces in the login name do not matter
    assert r.status_code == 200
    token = r.json()["token"]
    me = client.get("/crm/me", headers=bearer(token)).json()
    assert me["user"]["login"] == "owner" and "password_hash" not in str(me)
    assert client.post("/crm/auth/logout", headers=bearer(token)).status_code == 200
    r = client.get("/crm/me", headers=bearer(token))
    assert r.status_code == 401 and reason(r) == "logout"
    assert client.get("/crm/me").status_code == 401
    assert client.get("/crm/me", headers=bearer("made-up")).status_code == 401


def test_one_login_at_a_time(client, owner_token):
    tok = ready(client, owner_token, "rahul", "field")
    phone = login(client, "rahul", "rahul-own-pass").json()["token"]
    r = client.get("/crm/me", headers=bearer(tok))
    assert r.status_code == 401 and reason(r) == "new_login"
    assert "another device" in r.json()["detail"]["message"]
    assert client.get("/crm/me", headers=bearer(phone)).status_code == 200


def test_session_lasts_8_hours(client, owner_token):
    from sqlalchemy import update
    from backend.crm.auth import token_hash, utcnow
    from backend.crm.models import StaffSession

    tok = ready(client, owner_token, "eight")
    me = client.get("/crm/me", headers=bearer(tok)).json()
    assert me["expires_at"]  # about 8 hours from now
    run(_sql(lambda db: db.execute(update(StaffSession).where(StaffSession.token_hash == token_hash(tok))
                                   .values(expires_at=utcnow() - timedelta(seconds=1)))))
    r = client.get("/crm/me", headers=bearer(tok))
    assert r.status_code == 401 and reason(r) == "expired"


def test_lockout_after_5_wrong_passwords(client, owner_token):
    add_staff(client, owner_token, "locky")
    for _ in range(5):
        r = login(client, "locky", "wrong-password")
        assert r.status_code == 401 and reason(r) == "wrong_password"
    r = login(client, "locky", "temp-pass-1")  # even the right password waits
    assert r.status_code == 429 and reason(r) == "locked"
    # an unknown login name gives the same answer as a wrong password
    r = login(client, "nobody-here", "whatever-1")
    assert r.status_code == 401 and reason(r) == "wrong_password"
    # an admin resetting the password ends the lock: the new password works at once, the old one does not
    uid = next(p["id"] for p in client.get("/crm/staff", headers=bearer(owner_token)).json()["staff"] if p["login"] == "locky")
    assert client.post(f"/crm/staff/{uid}/password", headers=bearer(owner_token), json={"password": "fresh-pass-1"}).status_code == 200
    assert login(client, "locky", "temp-pass-1").status_code == 401
    assert login(client, "locky", "fresh-pass-1").status_code == 200


def test_owner_set_password_works_straight_away(client, owner_token):
    add_staff(client, owner_token, "newbie")
    tok = login(client, "newbie", "temp-pass-1").json()["token"]
    assert client.get("/crm/me", headers=bearer(tok)).status_code == 200


def test_only_the_owner_sets_passwords(client, owner_token):
    tok = ready(client, owner_token, "nochange")
    uid = client.get("/crm/me", headers=bearer(tok)).json()["user"]["id"]
    assert client.post("/crm/auth/password", headers=bearer(tok), json={"current_password": "x", "new_password": "y" * 8}).status_code in (404, 405)
    r = client.post(f"/crm/staff/{uid}/password", headers=bearer(tok), json={"password": "my-own-pass"})
    assert r.status_code == 403 and reason(r) == "admin_only"
    # the owner can set their own password too; then logs in with it
    me = client.get("/crm/me", headers=bearer(owner_token)).json()["user"]["id"]
    assert client.post(f"/crm/staff/{me}/password", headers=bearer(owner_token), json={"password": "owner-pass-2"}).status_code == 200
    assert login(client, "owner", "owner-pass-2").status_code == 200
    tok2 = login(client, "owner", "owner-pass-2").json()["token"]
    assert client.post(f"/crm/staff/{me}/password", headers=bearer(tok2), json={"password": OWNER["password"]}).status_code == 200


def test_archive_and_restore(client, owner_token):
    tok = ready(client, owner_token, "archived1")
    uid = client.get("/crm/me", headers=bearer(tok)).json()["user"]["id"]
    assert client.patch(f"/crm/staff/{uid}", headers=bearer(owner_token), json={"active": False}).json()["user"]["active"] is False
    assert reason(client.get("/crm/me", headers=bearer(tok))) == "deactivated"
    assert client.patch(f"/crm/staff/{uid}", headers=bearer(owner_token), json={"active": True}).status_code == 200
    assert login(client, "archived1", "archived1-own-pass").status_code == 200


def test_only_the_owner_manages_staff(client, owner_token):
    tok = ready(client, owner_token, "office1")
    for method, path in (("get", "/crm/staff"), ("post", "/crm/staff")):
        r = getattr(client, method)(path, headers=bearer(tok), **({"json": {}} if method == "post" else {}))
        assert r.status_code in (403, 422)
    r = client.get("/crm/staff", headers=bearer(tok))
    assert r.status_code == 403 and reason(r) == "admin_only"
    staff = client.get("/crm/staff", headers=bearer(owner_token)).json()["staff"]
    assert {"owner", "office1"} <= {s["login"] for s in staff} and "password_hash" not in str(staff)


def test_login_names_are_unique_and_plain(client, owner_token):
    add_staff(client, owner_token, "dup")
    r = client.post("/crm/staff", headers=bearer(owner_token), json={"name": "D", "login": "DUP", "kind": "office", "password": "temp-pass-1"})
    assert r.status_code == 409 and reason(r) == "login_taken"
    r = client.post("/crm/staff", headers=bearer(owner_token), json={"name": "D", "login": "a b", "kind": "office", "password": "temp-pass-1"})
    assert r.status_code == 422


def test_switching_off_ends_the_session_at_once(client, owner_token):
    tok = ready(client, owner_token, "leaver")
    uid = client.get("/crm/me", headers=bearer(tok)).json()["user"]["id"]
    assert client.patch(f"/crm/staff/{uid}", headers=bearer(owner_token), json={"active": False}).status_code == 200
    r = client.get("/crm/me", headers=bearer(tok))
    assert r.status_code == 401 and reason(r) == "deactivated"
    r = login(client, "leaver", "leaver-own-pass")
    assert r.status_code == 403 and reason(r) == "deactivated"


def test_owner_resets_a_password(client, owner_token):
    tok = ready(client, owner_token, "forgot")
    uid = client.get("/crm/me", headers=bearer(tok)).json()["user"]["id"]
    r = client.post(f"/crm/staff/{uid}/password", headers=bearer(owner_token), json={"password": "reset-pass-1"})
    assert r.status_code == 200
    assert reason(client.get("/crm/me", headers=bearer(tok))) == "password_reset"
    assert login(client, "forgot", "forgot-own-pass").status_code == 401
    assert login(client, "forgot", "reset-pass-1").status_code == 200


def test_owner_logs_someone_out(client, owner_token):
    tok = ready(client, owner_token, "lostphone")
    uid = client.get("/crm/me", headers=bearer(tok)).json()["user"]["id"]
    assert client.post(f"/crm/staff/{uid}/logout", headers=bearer(owner_token)).status_code == 200
    assert client.get("/crm/me", headers=bearer(tok)).status_code == 401


def test_always_one_active_owner(client, owner_token):
    owner_id = client.get("/crm/me", headers=bearer(owner_token)).json()["user"]["id"]
    r = client.patch(f"/crm/staff/{owner_id}", headers=bearer(owner_token), json={"kind": "office"})
    assert r.status_code == 409 and reason(r) == "last_admin"
    r = client.patch(f"/crm/staff/{owner_id}", headers=bearer(owner_token), json={"active": False})
    assert r.status_code == 409


def test_audit_log_records_logins_and_staff_changes(client, owner_token):
    from sqlalchemy import select
    from backend.crm.models import AuditLog
    actions = run(_sql(lambda db: db.execute(select(AuditLog.action)))).scalars().all()
    assert {"setup_admin", "login", "staff_added", "staff_changed", "password_reset"} <= set(actions)
    details = run(_sql(lambda db: db.execute(select(AuditLog.detail)))).scalars().all()
    assert not any(d and "pass" in d for d in details)  # no passwords in the log
