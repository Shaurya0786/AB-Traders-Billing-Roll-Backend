"""Staff quote. The numbers below are made up for the tests: the real rates live only in the owner's database."""
import asyncio
import os
from decimal import Decimal

import pytest

KEY = {"X-Staff-Key": "test-staff-key"}

SETTINGS = {
    "gst_rate": "0.18", "margin_dealer": "1.2", "margin_retail": "1.5", "dealer_moq_billing": "10000",
    "thermal_paper_rate": "5", "thermal_builtin": "1.1", "thermal_width_2": "50", "thermal_width_3": "80",
    "thermal_fixed_2": "1", "thermal_fixed_3": "2", "thermal_moq_boxes": "10",
    "label_extra_length": "2", "label_extra_width": "2", "label_divisor": "500", "label_moq_rolls": "50",
}
ITEMS = [
    dict(id="t2-a", kind="thermal", label="50 × 10", roll_type="2", length_m=Decimal("10"), per_box=100, sort_order=1),
    dict(id="t2-b", kind="thermal", label="50 × 20", roll_type="2", length_m=Decimal("20"), per_box=60, sort_order=2),
    dict(id="t3-a", kind="thermal", label="80 × 40", roll_type="3", length_m=Decimal("40"), per_box=50, sort_order=2),
    dict(id="chromo", kind="label", label="Chromo", base_price=Decimal("0.02"), sort_order=1),
    dict(id="rib-a", kind="ribbon", label="110 × 300", base_price=Decimal("100"), sort_order=1),
    dict(id="butter-1kg", kind="butter", label="Butter paper, 1 kg roll", base_price=Decimal("100"), sort_order=1),
    dict(id="old", kind="ribbon", label="Old size", base_price=Decimal("1"), sort_order=9, active=False),
]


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

    asyncio.run(seed())
    os.environ["STAFF_API_KEY"] = "test-staff-key"
    yield
    os.environ.pop("STAFF_API_KEY", None)


def post(client, **body):
    return client.post("/staff/quote", json=body, headers=KEY)


def test_staff_key_required(client):
    assert client.get("/staff/quote/options").status_code == 401
    assert client.get("/staff/quote/options", headers={"X-Staff-Key": "wrong"}).status_code == 401
    assert client.post("/staff/quote", json={"tier": "dealer", "product": "butter", "item_id": "butter-1kg"}).status_code == 401
    # a non-ASCII header is a plain mismatch, not a server error
    assert client.get("/staff/quote/options", headers={"X-Staff-Key": "pässword".encode("utf-8")}).status_code == 401


def test_switched_off_without_key(client):
    os.environ.pop("STAFF_API_KEY")
    try:
        assert client.get("/staff/quote/options", headers=KEY).status_code == 403
    finally:
        os.environ["STAFF_API_KEY"] = "test-staff-key"


def test_options_have_no_rates(client):
    r = client.get("/staff/quote/options", headers=KEY)
    assert r.status_code == 200
    d = r.json()
    assert d["gst_percent"] == 18
    assert d["thermal"][0]["sizes"][0] == {"id": "t2-a", "label": "50 × 10", "per_box": 100}
    assert [x["id"] for x in d["ribbon"]] == ["rib-a"]  # inactive items are left out
    text = r.text
    for secret in ("margin", "rate", "base_price", "length_mm", "1.2", "0.02"):
        assert secret not in text


def test_thermal_dealer(client):
    # cost = (50*10/1000*5 + 1) * 1.1 = 3.85; dealer x1.2 = 4.62
    d = post(client, tier="dealer", product="thermal", item_id="t2-a", boxes=2, freight="250").json()
    assert d["unit"] == {"name": "roll", "price": "₹4.62", "note": "100 rolls a box", "lowest": None}
    assert d["gst_percent"] == 18
    assert d["total"] == {"quantity": "2 boxes × 100 = 200 rolls × ₹4.62", "goods": "₹924.00", "freight": "₹250.00",
                          "total": "₹1,174.00", "lowest_total": None}
    assert "gst" not in str(d["unit"]) and "gst" not in str(d["total"])  # no GST amounts, only the rate
    assert d["moq"]["ok"] is False and "10 boxes" in d["moq"]["message"]
    assert "rate" not in str(d) and "margin" not in str(d)


def test_thermal_moq_met_by_boxes_and_retail_has_none(client):
    assert post(client, tier="dealer", product="thermal", item_id="t2-a", boxes=10).json()["moq"]["ok"] is True
    d = post(client, tier="retail", product="thermal", item_id="t2-a", boxes=1).json()
    assert d["unit"]["price"] == "₹5.78"  # 3.85 * 1.5 = 5.775 -> 5.78
    assert d["moq"] is None


def test_unit_only_without_quantity(client):
    d = post(client, tier="dealer", product="thermal", item_id="t3-a").json()
    assert d["total"] is None and d["unit"]["price"].startswith("₹")


def test_labels(client):
    # per label = (50+2)*(30+2)/500 * 0.02 * 1.2 = 0.0798720; per roll of 1000 = 79.87
    d = post(client, tier="dealer", product="labels", item_id="chromo", length_mm="50", width_mm="30",
             labels_per_roll=1000, rolls=200).json()
    assert d["unit"]["price"] == "₹79.87" and d["unit"]["note"] == "₹0.0799 a label"
    assert d["total"]["goods"] == "₹15,974.00" and d["total"]["freight"] == "₹0.00"
    assert d["moq"]["ok"] is True
    assert post(client, tier="dealer", product="labels", item_id="chromo", length_mm="50", width_mm="30").status_code == 422


def test_ribbon_and_butter(client):
    d = post(client, tier="retail", product="ribbon", item_id="rib-a", rolls=3).json()
    assert d["unit"]["price"] == "₹150.00" and d["total"]["total"] == "₹450.00"
    d = post(client, tier="dealer", product="butter", item_id="butter-1kg", kg="2.5", freight="100").json()
    assert d["unit"]["name"] == "kg" and d["total"]["quantity"] == "2.5 kg × ₹120.00"
    assert d["total"]["goods"] == "₹300.00" and d["total"]["freight"] == "₹100.00" and d["total"]["total"] == "₹400.00"


def test_bad_choices(client):
    assert post(client, tier="dealer", product="ribbon", item_id="old").status_code == 422        # inactive
    assert post(client, tier="dealer", product="ribbon", item_id="chromo").status_code == 422     # wrong kind
    assert post(client, tier="boss", product="ribbon", item_id="rib-a").status_code == 422
    assert post(client, tier="dealer", product="butter", item_id="butter-1kg", freight="-5").status_code == 422


def test_indian_grouping():
    from backend.quotes.service import inr
    assert inr(Decimal("1234567.891")) == "₹12,34,567.89"
    assert inr(Decimal("999")) == "₹999.00"


def test_custom_thermal_length(client):
    # 15 m on a 2 inch roll: cost = (50*15/1000*5 + 1) * 1.1 = 5.225; dealer x1.2 = 6.27
    # rolls a box: presets hold 10*100 = 1000 and 20*60 = 1200 metres a box, average 1100; 1100 / 15 = 73.3 -> 73
    d = post(client, tier="dealer", product="thermal", item_id="custom", roll_type="2", length_m="15", boxes=2).json()
    assert d["title"] == "57 mm × 15 m (custom) · 2 inch roll · 55 gsm"
    assert d["unit"]["price"] == "₹6.27"
    assert d["unit"]["note"] == "About 73 rolls a box (estimated from your sizes)"
    assert d["total"]["quantity"] == "2 boxes × 73 = 146 rolls × ₹6.27"
    # a custom length the same as a preset gives the preset's price
    same = post(client, tier="dealer", product="thermal", item_id="custom", roll_type="2", length_m="10").json()
    assert same["unit"]["price"] == "₹4.62"
    assert post(client, tier="dealer", product="thermal", item_id="custom", roll_type="2").status_code == 422
    assert post(client, tier="dealer", product="thermal", item_id="custom", length_m="15").status_code == 422
    assert post(client, tier="dealer", product="thermal", item_id="custom", roll_type="2", length_m="0").status_code == 422


def test_lowest_price_when_floors_are_set(client):
    from backend.database import async_session_factory
    from backend.models import PricingSetting

    async def floors(add):
        async with async_session_factory() as db:
            for k, v in (("floor_dealer", "1.1"), ("floor_retail", "1.25")):
                if add:
                    await db.merge(PricingSetting(key=k, value=Decimal(v)))
                else:
                    await db.delete(await db.get(PricingSetting, k))
            await db.commit()

    asyncio.run(floors(True))
    try:
        # thermal t2-a cost 3.85: dealer 4.62, lowest x1.1 = 4.235 -> 4.24 (rounded half up)
        d = post(client, tier="dealer", product="thermal", item_id="t2-a", boxes=2, freight="250").json()
        assert d["unit"]["price"] == "₹4.62" and d["unit"]["lowest"] == "₹4.24"
        assert d["total"]["lowest_total"] == "₹1,098.00"  # 200 x 4.24 + 250
        r = post(client, tier="retail", product="ribbon", item_id="rib-a").json()
        assert r["unit"]["price"] == "₹150.00" and r["unit"]["lowest"] == "₹125.00"
        lab = post(client, tier="dealer", product="labels", item_id="chromo", length_mm="50", width_mm="30", labels_per_roll=1000).json()
        assert lab["unit"]["lowest"] == "₹73.22"  # 52*32/500*0.02 = 0.06656 a label, x1000 x1.1
    finally:
        asyncio.run(floors(False))


def test_72_gsm_paper(client):
    from backend.database import async_session_factory
    from backend.models import PricingSetting

    async def paper(add):
        async with async_session_factory() as db:
            if add:
                await db.merge(PricingSetting(key="thermal_paper_rate_72", value=Decimal("6")))
            else:
                await db.delete(await db.get(PricingSetting, "thermal_paper_rate_72"))
            await db.commit()

    # not set up: only 55 gsm is offered, and 72 gsm is refused
    assert client.get("/staff/quote/options", headers=KEY).json()["papers"] == [{"id": "55", "name": "55 gsm"}]
    assert post(client, tier="dealer", product="thermal", item_id="t2-a", gsm="72").status_code == 422
    asyncio.run(paper(True))
    try:
        opts = client.get("/staff/quote/options", headers=KEY)
        assert [p["id"] for p in opts.json()["papers"]] == ["55", "72"] and "rate" not in opts.text
        # t2-a at 72 gsm: cost = (50*10/1000*6 + 1) * 1.1 = 4.4; dealer x1.2 = 5.28; same box count as 55 gsm
        d = post(client, tier="dealer", product="thermal", item_id="t2-a", gsm="72", boxes=1).json()
        assert d["title"] == "50 × 10 · 2 inch roll · 72 gsm"
        assert d["unit"]["price"] == "₹5.28" and d["unit"]["note"] == "100 rolls a box"
        c = post(client, tier="dealer", product="thermal", item_id="custom", roll_type="2", length_m="10", gsm="72").json()
        assert c["unit"]["price"] == "₹5.28"
        # 55 gsm is the default and keeps its own rate
        assert post(client, tier="dealer", product="thermal", item_id="t2-a").json()["unit"]["price"] == "₹4.62"
        assert post(client, tier="dealer", product="thermal", item_id="t2-a", gsm="80").status_code == 422
    finally:
        asyncio.run(paper(False))


def test_computer_paper(client):
    from backend.database import async_session_factory
    from backend.models import PricingSetting
    rates = {"computer_paper_rate": "50", "computer_divisor": "1000", "computer_mcont": "10",
             "computer_ab_margin": "20", "computer_margin": "1.2", "computer_floor": "1.1"}

    async def setup(add):
        async with async_session_factory() as db:
            for k, v in rates.items():
                if add:
                    await db.merge(PricingSetting(key=k, value=Decimal(v)))
                else:
                    await db.delete(await db.get(PricingSetting, k))
            await db.commit()

    body = dict(tier="dealer", product="computer", item_id="computer", length_in="10", width_in="12", paper_gsm=55)
    # not set up: not offered, and refused
    assert client.get("/staff/quote/options", headers=KEY).json()["computer"] is None
    assert post(client, **body).status_code == 422
    asyncio.run(setup(True))
    try:
        opts = client.get("/staff/quote/options", headers=KEY)
        assert opts.json()["computer"] == {"gsm": [55, 72], "sheets": [1000, 900]} and "rate" not in opts.text
        # per 1000 sheets: 10*12*55*50/1000 = 330, + 10 + 20 = 360; x1.2 = 432.00, lowest x1.1 = 396.00,
        # the same for dealer and retail
        d = post(client, **body, packets=5, freight="100").json()
        assert d["title"] == "Computer paper 10 × 12 in · 55 gsm · single part"
        assert d["unit"] == {"name": "packet", "price": "₹432.00", "note": "1,000 sheets a packet", "lowest": "₹396.00"}
        assert d["total"]["quantity"] == "5 packets × ₹432.00" and d["total"]["total"] == "₹2,260.00"
        assert d["total"]["lowest_total"] == "₹2,080.00"
        assert d["moq"] is None
        r = post(client, **{**body, "tier": "retail"}).json()["unit"]
        assert r["price"] == "₹432.00" and r["lowest"] == "₹396.00"
        # 900 sheets: 360 x 0.9 = 324; x1.2 = 388.80
        assert post(client, **body, sheets=900).json()["unit"]["price"] == "₹388.80"
        # 72 gsm: 10*12*72*50/1000 = 432, + 30 = 462; x1.2 = 554.40
        assert post(client, **{**body, "paper_gsm": 72}).json()["unit"]["price"] == "₹554.40"
        assert post(client, **{**body, "paper_gsm": 60}).status_code == 422
        assert post(client, **{**body, "paper_gsm": None}).status_code == 422
        assert post(client, **body, sheets=500).status_code == 422
    finally:
        asyncio.run(setup(False))
