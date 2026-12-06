"""Customer prices on the website (/quote): a mobile number opens retail prices; a new number becomes a lead.
Every name, number and rate here is made up."""
import asyncio
from decimal import Decimal

import pytest

from test_crm_leads import admin, bearer, new_lead, person, reason  # noqa: F401  (admin is a fixture)

SETTINGS = {
    "gst_rate": "0.18", "margin_dealer": "1.2", "margin_retail": "1.5", "dealer_moq_billing": "10000",
    "thermal_paper_rate": "5", "thermal_builtin": "1.1", "thermal_width_2": "50", "thermal_width_3": "80",
    "thermal_fixed_2": "1", "thermal_fixed_3": "2", "thermal_moq_boxes": "10",
    "label_extra_length": "2", "label_extra_width": "2", "label_divisor": "500", "label_moq_rolls": "50",
    "floor_retail": "1.1",
}
ITEMS = [
    dict(id="rib-c", kind="ribbon", label="110 × 300", base_price=Decimal("100"), sort_order=1),
    dict(id="butter-c", kind="butter", label="Butter paper, 1 kg roll", base_price=Decimal("100"), sort_order=1),
]
RIBBON = {"product": "ribbon", "item_id": "rib-c", "rolls": 4}


@pytest.fixture(scope="module", autouse=True)
def pricing(client):
    from backend.database import async_session_factory
    from backend.models import PricingItem, PricingSetting

    async def seed():
        async with async_session_factory() as db:
            for k, v in SETTINGS.items():
                await db.merge(PricingSetting(key=k, value=Decimal(v)))
            for it in ITEMS:
                await db.merge(PricingItem(**it))
            await db.commit()

    async def clear():   # the staff quote tests count the items and expect no lowest retail price
        from sqlalchemy import delete
        async with async_session_factory() as db:
            await db.execute(delete(PricingItem).where(PricingItem.id.in_([i["id"] for i in ITEMS])))
            await db.execute(delete(PricingSetting).where(PricingSetting.key == "floor_retail"))
            await db.commit()

    asyncio.run(seed())
    yield
    asyncio.run(clear())


def start(client, ip, **body):
    return client.post("/customer/start", json=body, headers={"X-Forwarded-For": ip})


def test_a_new_number_gives_a_name_and_becomes_a_lead_in_the_bank(client, admin):
    r = start(client, "10.0.0.1", phone="90000 96001")
    assert r.status_code == 200 and r.json() == {"need_details": True}
    r = start(client, "10.0.0.1", phone="90000 96001", name="Test Buyer", firm="Test Shop", city="Test City")
    assert r.status_code == 200 and r.json()["new"] is True
    tok = r.json()["token"]
    leads = client.get("/crm/leads", headers=bearer(admin), params={"q": "9000096001"}).json()["leads"]
    assert len(leads) == 1
    lead = leads[0]
    assert lead["firm"] == "Test Shop" and lead["source"] == "Website" and lead["assigned_name"] is None
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()
    assert page["timeline"][0]["kind"] == "enquiry" and page["followups"][0]["state"] in ("due", "upcoming")
    # the same number again: straight in, no second lead
    r = start(client, "10.0.0.1", phone="+91 90000 96001")
    assert r.json()["new"] is False and r.json()["token"] != tok
    assert len(client.get("/crm/leads", headers=bearer(admin), params={"q": "9000096001"}).json()["leads"]) == 1


def test_a_number_already_in_the_crm_opens_without_details_and_learns_nothing(client, admin):
    tok, _ = person(client, admin, "custfield")
    new_lead(client, tok, "9000096002", firm="Known Firm", name="Known Person")
    r = start(client, "10.0.0.2", phone="9000096002")
    body = r.json()
    assert r.status_code == 200 and set(body) == {"token", "new"} and body["new"] is False
    assert "Known" not in r.text
    assert start(client, "10.0.0.2", phone="123").status_code == 422


def test_retail_price_only_never_the_lowest_or_dealer(client):
    tok = start(client, "10.0.0.3", phone="9000096003", name="Test Buyer").json()["token"]
    o = client.get("/customer/options", headers=bearer(tok)).json()
    assert "tiers" not in o and "moq" not in o and o["ribbon"][0]["id"] == "rib-c"
    r = client.post("/customer/quote", headers=bearer(tok), json=RIBBON)
    assert r.status_code == 200, r.text
    q = r.json()
    assert q["unit"]["price"] == "₹150.00" and q["total"] == {"quantity": "4 rolls × ₹150.00", "goods": "₹600.00"}
    assert "lowest" not in r.text and "freight" not in r.text and "₹110" not in r.text
    assert client.post("/customer/quote", headers=bearer(tok), json={**RIBBON, "tier": "dealer"}).status_code == 422
    assert client.post("/customer/quote", headers=bearer(tok), json={**RIBBON, "freight": 5}).status_code == 422


def test_prices_need_the_number_first(client):
    assert client.get("/customer/options").status_code == 401
    assert client.post("/customer/quote", json=RIBBON).status_code == 401
    assert client.post("/customer/quote", json=RIBBON, headers=bearer("made-up")).status_code == 401
    # a staff login is not a customer login
    tok = start(client, "10.0.0.4", phone="9000096004", name="Test Buyer").json()["token"]
    assert client.post("/customer/logout", headers=bearer(tok)).status_code == 200
    assert client.get("/customer/options", headers=bearer(tok)).status_code == 401


def test_ask_for_this_order_lands_on_the_lead(client, admin):
    tok, _ = person(client, admin, "custfield2")
    lead = new_lead(client, tok, "9000096005", firm="Lost Firm")
    client.post(f"/crm/leads/{lead['id']}/lost", headers=bearer(tok), json={"reason": "Price"})
    ctok = start(client, "10.0.0.5", phone="9000096005").json()["token"]
    r = client.post("/customer/quote/send", headers=bearer(ctok), json={"product": "ribbon", "item_id": "rib-c"})
    assert r.status_code == 422 and reason(r) == "no_quantity"
    r = client.post("/customer/quote/send", headers=bearer(ctok), json=RIBBON)
    assert r.status_code == 201, r.text
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()
    l = page["lead"]
    assert l["temperature"] == "hot" and l["status"] == "followup" and l["next_followup_on"]
    assert page["quotes"][0]["tier"] == "Retail" and page["quotes"][0]["amount"] == "600.00" and page["quotes"][0]["by"] is None
    assert "Asked for this order" in page["timeline"][0]["remark"]
    for _ in range(9):
        assert client.post("/customer/quote/send", headers=bearer(ctok), json=RIBBON).status_code == 201
    r = client.post("/customer/quote/send", headers=bearer(ctok), json=RIBBON)
    assert r.status_code == 429


def test_too_many_new_numbers_from_one_place(client):
    for i in range(5):
        assert start(client, "10.0.0.6", phone=f"900009700{i}", name="Test Buyer").status_code == 200
    r = start(client, "10.0.0.6", phone="9000097009", name="Test Buyer")
    assert r.status_code == 429 and reason(r) == "too_many"
