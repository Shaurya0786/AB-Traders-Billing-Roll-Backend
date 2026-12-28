"""Quotation and proforma PDFs, the spam check on enquiries, and the calling rules. Everything here is made up."""
import os
import sqlite3
from datetime import date, timedelta
from decimal import Decimal

import pytest

from test_crm_leads import admin, bearer, new_lead, person, reason  # noqa: F401 (admin is a fixture)
from test_staff_quote import pricing  # noqa: F401 (a fixture: made-up rates)

GSTIN_DL = "07AAAAA0000A1Z"   # the check character is added below


def with_check(g14):
    from backend.crm.common import good_gstin
    return next(g14 + c for c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" if good_gstin(g14 + c))


def save_quote(client, tok, lead, **kw):
    body = {"tier": "retail", "product": "ribbon", "item_id": "rib-a", "rolls": 10, **kw}
    r = client.post(f"/crm/leads/{lead['id']}/quotes", headers=bearer(tok), json=body)
    assert r.status_code == 201, r.text
    return r.json()["quote"]


def make(client, tok, lead, quotes, kind="quotation", buyer=None, **kw):
    lines = [q if "rate" in q or "title" in q and "quote_id" not in q and "id" not in q else {"quote_id": q["id"]} for q in quotes]
    return client.post(f"/crm/leads/{lead['id']}/documents", headers=bearer(tok),
                       json={"kind": kind, "lines": lines, "buyer": {"firm": "Test Mart", **(buyer or {})}, **kw})


def set_floor(value):
    import asyncio
    from backend.database import async_session_factory
    from backend.models import PricingSetting

    async def go():
        async with async_session_factory() as db:
            for k in ("floor_retail", "floor_dealer"):
                row = await db.get(PricingSetting, k)
                if value is None and row:
                    await db.delete(row)
                elif value is not None:
                    await db.merge(PricingSetting(key=k, value=Decimal(value)))
            await db.commit()
    asyncio.run(go())


def pdf_text(client, tok, doc_id):
    fitz = pytest.importorskip("pymupdf")
    r = client.get(f"/crm/documents/{doc_id}/pdf", headers=bearer(tok))
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content[:5] == b"%PDF-"
    with fitz.open(stream=r.content, filetype="pdf") as d:
        return "\n".join(p.get_text() for p in d), len(d)


def test_quotation_from_a_saved_quote(client, admin):
    tok, _ = person(client, admin, "docsa", "office")
    lead = new_lead(client, tok, "9000039001")
    q = save_quote(client, tok, lead)
    r = make(client, tok, lead, [q], buyer={"city": "Test Town"}, freight="100")
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["number"].startswith("QT/") and d["number"].endswith("/001")
    unit = Decimal(q["unit_price"].split(" ")[0].lstrip("₹").replace(",", ""))
    assert Decimal(d["total"]) == ((unit * 10 + 100) * Decimal("1.18")).quantize(Decimal("0.01"))
    page = client.get(f"/crm/leads/{lead['id']}", headers=bearer(tok)).json()
    assert page["documents"][0]["number"] == d["number"] and page["lead"]["city"] == "Test Town"
    assert page["lead"]["next_followup_on"] == d["next_followup_on"] is not None   # a price was sent: follow up
    assert page["timeline"][0]["kind"] == "quote" and d["number"] in page["timeline"][0]["remark"]
    text, _ = pdf_text(client, tok, d["id"])
    for x in ("Quotation", d["number"], "Test Mart", "Wax ribbon", "GST 18%", "Freight", "Rupees "):
        assert x in text, x
    assert "Retail" not in text and "Pay to" not in text and "tax invoice" not in text
    # numbers run on, and apart for each kind
    assert make(client, tok, lead, [q]).json()["number"].endswith("/002")
    assert make(client, admin, lead, [q], "proforma", {"state": "03"}).json()["number"].endswith("/001")


def test_gst_by_state_and_gstin(client, admin):
    tok, _ = person(client, admin, "docsb")
    lead = new_lead(client, tok, "9000039002")
    q = save_quote(client, tok, lead)
    r = make(client, tok, lead, [q], "proforma")
    assert r.status_code == 422 and reason(r) == "state_required"
    r = make(client, tok, lead, [q], "proforma", {"gstin": GSTIN_DL + "?"})
    assert r.status_code == 422 and reason(r) == "bad_gstin"
    text, _ = pdf_text(client, tok, make(client, admin, lead, [q], "proforma", {"state": "03"}).json()["id"])
    assert "CGST 9%" in text and "SGST 9%" in text and "IGST" not in text and "Not a tax invoice" in text
    good = with_check(GSTIN_DL)
    # the GSTIN decides the state, whatever was picked
    text, _ = pdf_text(client, tok, make(client, admin, lead, [q], "proforma", {"gstin": good.lower(), "state": "03"}).json()["id"])
    assert "IGST 18%" in text and "CGST" not in text and "Delhi (07)" in text and good in text


def test_rates_only_quotation(client, admin):
    tok, _ = person(client, admin, "docsc")
    lead = new_lead(client, tok, "9000039003")
    q = save_quote(client, tok, lead, rolls=None)
    r = make(client, tok, lead, [q])
    assert r.status_code == 201 and r.json()["total"] is None
    text, _ = pdf_text(client, tok, r.json()["id"])
    assert "Prices are before GST. GST 18% extra." in text and "Total" not in text and "Quantity" not in text
    r = make(client, tok, lead, [q], "proforma", {"state": "03"})
    assert r.status_code == 422 and reason(r) == "quantity_required"


def test_quotation_at_several_quantities_with_specs(client, admin):
    lead = new_lead(client, admin, "9000039011")
    lines = [{"title": "Plain labels", "detail": "Label size: 100 mm × 75 mm\nLabels per roll: 500", "rate": "11", "unit": "roll", "hsn": "48211020"},
             {"title": "Coloured labels", "detail": "Label size: 100 mm × 75 mm\nLabels per roll: 500", "rate": "13", "unit": "roll", "hsn": "48211020"}]
    r = make(client, admin, lead, lines, quantities=[150, 100, 100], note="Colour: ₹1 extra per roll.", buyer={"dept": "Stores"})
    assert r.status_code == 201 and r.json()["total"] is None, r.text
    text, pages = pdf_text(client, admin, r.json()["id"])
    for x in ("Quotation for Plain labels, Coloured labels", "100 rolls", "150 rolls", "₹1,100", "₹1,650", "₹1,300", "₹1,950", "₹11.00",
              "Label size", "48211020", "Colour: ₹1 extra per roll.", "Stores", "Authorised signatory"):
        assert x in text, x
    assert pages == 1 and text.count("Labels per roll") == 1   # the same details are said once
    lines[1]["unit"] = "kg"
    r = make(client, admin, lead, lines, quantities=[100])
    assert r.status_code == 422 and reason(r) == "mixed_units"
    assert make(client, admin, lead, lines, quantities=[0]).status_code == 422
    # a proforma has one quantity for each item, never a choice of them
    del lines[1]
    r = make(client, admin, lead, [{**lines[0], "quantity": "100"}], "proforma", {"state": "03"}, quantities=[100, 150])
    assert Decimal(r.json()["total"]) == Decimal("1298.00")


def test_proforma_is_the_challan_too(client, admin):
    lead = new_lead(client, admin, "9000039012")
    lines = [{"title": "Continuous stationery", "quantity": "5", "unit": "box", "rate": r, "hsn": "4820"} for r in ("100", "200")]
    r = make(client, admin, lead, lines, "proforma", {"state": "10"}, vehicle="pb10ab1234", mark="Lot 7")
    assert r.status_code == 201, r.text
    text, _ = pdf_text(client, admin, r.json()["id"])
    for x in ("Delivery challan /", "Proforma invoice", "PB10AB1234", "Lot 7", "5 boxes", "10 boxes", "4820", "Taxable value", "Original for consignee",
              "Subject to Ludhiana jurisdiction", "Bihar (10)"):
        assert x in text, x
    # a quotation is not a challan
    text, _ = pdf_text(client, admin, make(client, admin, lead, lines, vehicle="PB10AB1234").json()["id"])
    assert "challan" not in text and "PB10AB1234" not in text and "jurisdiction" not in text


def test_staff_ask_and_an_admin_approves_a_proforma(client, admin):
    tok, _ = person(client, admin, "docsk")
    other, _ = person(client, admin, "docsl")
    lead = new_lead(client, tok, "9000039013")
    q = save_quote(client, tok, lead)
    ask = lambda: make(client, tok, lead, [q], "proforma", {"state": "03"}).json()
    home = lambda t: [x for x in client.get("/crm/home", headers=bearer(t)).json()["to_log"]["documents"] if x["lead"]["id"] == lead["id"]]
    post = lambda t, d, what, **b: client.post(f"/crm/documents/{d['id']}/{what}", headers=bearer(t), json=b)
    pdf = lambda t, d: client.get(f"/crm/documents/{d['id']}/pdf", headers=bearer(t))

    d = ask()
    assert d["lines"][0]["about"]                       # the size, for the admin who checks it
    assert d["approval"] == "pending" and d["number"] is None and Decimal(d["total"]) > 0
    # nothing to send yet; an admin sees a draft, with no bank account on it
    assert pdf(tok, d).status_code == 409 and reason(pdf(tok, d)) == "not_approved"
    text, _ = pdf_text(client, admin, d["id"])
    assert "Draft, not approved" in text and "Pay to" not in text
    assert [x["id"] for x in home(admin)] == [d["id"]] == [x["id"] for x in home(tok)] and home(other) == []
    # only an admin decides
    assert post(tok, d, "approve").status_code == 403 and post(tok, d, "reject", reason="x").status_code == 403
    r = post(admin, d, "approve")
    assert r.status_code == 200 and r.json()["approval"] == "approved" and "/" in r.json()["number"], r.text
    text, _ = pdf_text(client, tok, d["id"])
    assert r.json()["number"] in text and "Draft" not in text
    assert home(admin) == [] and home(tok)[0]["approval"] == "approved"
    assert post(admin, d, "approve").status_code == 409 and post(admin, d, "reject", reason="late").status_code == 409

    # sent back: the reason is shown, and it never had a number, so the numbers have no gap
    no = ask()
    assert post(admin, no, "reject", reason="").status_code == 422
    assert post(admin, no, "reject", reason="Rate is too low").json()["reject_reason"] == "Rate is too low"
    assert pdf(tok, no).status_code == 409 and post(admin, no, "approve").status_code == 409
    nxt = post(admin, ask(), "approve").json()
    assert int(nxt["number"][-3:]) == int(r.json()["number"][-3:]) + 1

    # taken back: only by the person who asked, only while it waits
    d = ask()
    gone = lambda t, x: client.delete(f"/crm/documents/{x['id']}", headers=bearer(t)).status_code
    assert gone(other, d) == 404 and gone(tok, d) == 200 and gone(tok, d) == 404 and gone(tok, nxt) == 409


def test_staff_cannot_go_below_the_lowest_or_type_items(client, admin):
    tok, _ = person(client, admin, "docsd")
    lead = new_lead(client, tok, "9000039004")
    q = save_quote(client, tok, lead)
    told = Decimal(q["unit_price"].split(" ")[0].lstrip("₹").replace(",", ""))
    # no lowest price set: the quoted price stands
    r = make(client, tok, lead, [{"quote_id": q["id"], "rate": str(told - 1)}])
    assert r.status_code == 422 and reason(r) == "below_lowest"
    set_floor("1.05")   # the ribbon costs 100: 105 is the lowest
    try:
        assert make(client, tok, lead, [{"quote_id": q["id"], "rate": "104.99"}]).status_code == 422
        r = make(client, tok, lead, [{"quote_id": q["id"], "rate": "105"}])
        assert r.status_code == 201 and Decimal(r.json()["total"]) == Decimal("1239.00")
        assert make(client, admin, lead, [{"quote_id": q["id"], "rate": "90"}]).status_code == 201   # an admin may
    finally:
        set_floor(None)
    hand = {"title": "Resin ribbon", "rate": "250", "quantity": "2", "unit": "roll"}
    r = make(client, tok, lead, [hand])
    assert r.status_code == 403
    r = make(client, admin, lead, [hand])
    assert r.status_code == 201 and Decimal(r.json()["total"]) == Decimal("590.00")


def test_only_the_leads_person_sees_its_documents(client, admin):
    a, _ = person(client, admin, "docse")
    b, _ = person(client, admin, "docsf")
    lead, other = new_lead(client, a, "9000039005"), new_lead(client, b, "9000039006")
    q = save_quote(client, a, lead)
    d = make(client, a, lead, [q]).json()
    assert client.get(f"/crm/documents/{d['id']}/pdf").status_code == 401
    assert client.get(f"/crm/documents/{d['id']}/pdf", headers=bearer(b)).status_code == 404
    assert make(client, b, lead, [q]).status_code == 404
    r = make(client, b, other, [q])                       # someone else's quote on my lead
    assert r.status_code == 422 and reason(r) == "bad_quote"
    assert client.get(f"/crm/documents/{d['id']}/pdf", headers=bearer(admin)).status_code == 200


def test_firm_terms_and_hsn_are_fixed(client, admin, monkeypatch):
    from backend.crm import documents
    lead = new_lead(client, admin, "9000039007")
    q = save_quote(client, admin, lead)
    assert client.get(f"/crm/leads/{lead['id']}", headers=bearer(admin)).json()["quotes"][0]["hsn"] == ""     # no code known for ribbon
    pdf = lambda kind, **line: pdf_text(client, admin, make(client, admin, lead, [{**line, "quote_id": q["id"], "rate": "500"}], kind, {"state": "03"}).json()["id"])[0]
    for kind in ("quotation", "proforma"):
        text = pdf(kind)
        for x in ("A B Traders", "Samrala Chowk", "+91 97793 46288", "info@thermalpaperlabels.com", "www.thermalpaperlabels.com",
                  "GSTIN 03ABMPD5870E1ZW", "Delivery and payment terms: as mutually agreed."):
            assert x in text, (kind, x)
        assert "Valid till" not in text and "HSN" not in text
    assert "9612" in pdf("proforma", hsn="9612")            # picked when the PDF is made
    monkeypatch.setenv("FIRM_ADDRESS", "Test Road, Ludhiana")
    monkeypatch.setenv("FIRM_PHONE", "0000-1112223")
    monkeypatch.setattr(documents, "VALID_DAYS", 7)
    text = pdf("quotation")
    assert "Test Road, Ludhiana" in text and "0000-1112223" in text and "Valid till" in text


def test_bank_details_come_only_from_the_environment(client, admin, monkeypatch):
    tok, _ = person(client, admin, "docsm")
    lead = new_lead(client, tok, "9000039014")
    q = save_quote(client, tok, lead)
    setup = lambda t: client.get("/crm/documents/setup", headers=bearer(t)).json()
    env = {"ACCOUNT_NAME": "Test Firm", "NAME": "Test Bank", "ACCOUNT_NO": "1234 5678 9012", "IFSC": "test0000001", "UPI": ""}
    for k in env:
        monkeypatch.delenv(f"BANK_{k}", raising=False)
    d = make(client, admin, lead, [q], "proforma", {"state": "03"}).json()
    assert "Pay to" not in pdf_text(client, tok, d["id"])[0]
    assert setup(tok)["has_bank"] is False and "not set" in setup(admin)["bank_problem"] and setup(tok)["bank_problem"] == ""

    for k, v in env.items():
        monkeypatch.setenv(f"BANK_{k}", v)
    text, _ = pdf_text(client, tok, d["id"])
    for x in ("Pay to", "Test Firm", "Test Bank", "123456789012", "TEST0000001"):
        assert x in text, x
    assert "Pay to" not in pdf_text(client, tok, make(client, tok, lead, [q]).json()["id"])[0]       # not on a quotation
    wait = make(client, tok, lead, [q], "proforma", {"state": "03"}).json()
    assert "Pay to" not in pdf_text(client, admin, wait["id"])[0]                                    # not on a draft
    # no page is given the whole number, and it is not in the database
    assert setup(tok)["has_bank"] is True and "9012" not in str(setup(admin)) and "9012" not in str(setup(tok))
    import asyncio
    from sqlalchemy import select
    from backend.crm.models import Document
    from backend.database import async_session_factory

    async def kept():
        async with async_session_factory() as db:
            return list((await db.execute(select(Document.data))).scalars())
    assert not any("123456789012" in x for x in asyncio.run(kept()))

    # a mistyped account is never printed
    for k, v in (("IFSC", "ABC"), ("ACCOUNT_NO", "12345"), ("UPI", "nobody")):
        monkeypatch.setenv(f"BANK_{k}", v)
        assert setup(admin)["has_bank"] is False and f"BANK_{k}" in setup(admin)["bank_problem"]
        assert "Pay to" not in pdf_text(client, tok, d["id"])[0]
        monkeypatch.setenv(f"BANK_{k}", env[k])


def test_hsn_codes_are_a_list(client, admin):
    add = lambda v: client.post("/crm/options", headers=bearer(admin), json={"kind": "hsn", "value": v})
    codes = lambda: [o["value"] for o in client.get("/crm/options", headers=bearer(admin)).json()["lists"]["hsn"]]
    assert codes()[:2] == ["48211020 Labels", "4820 Computer stationery"]
    for bad in ("Labels", "123 Short", "4820Computer", "123456789 Long"):
        assert add(bad).status_code == 422, bad
    assert add("9612 Test ribbon").status_code == 201 and add("9612 test ribbon").status_code == 409
    assert "9612 Test ribbon" in codes()


def test_a_new_list_is_filled_beside_old_ones(client, admin):
    import asyncio
    from sqlalchemy import delete, func, select
    from backend.crm.models import Option
    from backend.crm.options import seed_defaults
    from backend.database import async_session_factory

    async def run():
        async with async_session_factory() as db:
            count = lambda *w: select(func.count()).select_from(Option).where(*w)
            others = (await db.execute(count(Option.kind != "hsn"))).scalar_one()
            await db.execute(delete(Option).where(Option.kind == "hsn"))
            await db.commit()
            for _ in range(2):   # the second start adds nothing more
                await seed_defaults(db)
                assert (await db.execute(count(Option.kind == "hsn"))).scalar_one() == 2
            assert (await db.execute(count(Option.kind != "hsn"))).scalar_one() == others
    asyncio.run(run())


def test_long_document_runs_to_more_pages(client, admin):
    lead = new_lead(client, admin, "9000039008")
    lines = [{"title": f"Item {i} " + "with a long name " * 8, "rate": "10", "quantity": "5", "unit": "box"} for i in range(1, 26)]
    r = make(client, admin, lead, lines, note="A note. " * 40)
    assert r.status_code == 201, r.text
    text, pages = pdf_text(client, admin, r.json()["id"])
    assert pages >= 2 and "Item 25" in text and f"Page {pages}" in text


def test_words_years_and_gstin_check():
    from backend.crm.common import good_gstin
    from backend.crm.documents import amount_words, fiscal_year
    assert amount_words(Decimal("125000.50")) == "Rupees one lakh twenty five thousand and fifty paise only"
    assert amount_words(Decimal("10000000")) == "Rupees one crore only" and amount_words(Decimal("719")) == "Rupees seven hundred nineteen only"
    assert fiscal_year(date(2027, 3, 31)) == "26-27" and fiscal_year(date(2027, 4, 1)) == "27-28"
    assert good_gstin("03ABMPD5870E1ZW") and not good_gstin("03ABMPD5870E1ZX")   # the firm's own, printed on the website


# ---------- calling ----------

def test_no_answer_spacing_wrong_number_and_required_date(client, admin):
    from backend.crm.common import today
    tok, _ = person(client, admin, "docsh")
    lead = new_lead(client, tok, "9000039009")

    def log(outcome, **kw):
        return client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok),
                           json={"kind": "call", "outcome": outcome, "remark": "Not picked", **kw})
    for n, days in enumerate((1, 2, 7, 15, 15), 1):
        l = log("no_answer").json()["lead"]
        assert l["next_followup_on"] == (today() + timedelta(days=days)).isoformat() and l["no_answer_count"] == n
    assert l["temperature"] == "cold"
    for o in ("interested", "call_back"):
        r = log(o, followup_on="none")
        assert r.status_code == 422 and reason(r) == "followup_required"
    l = log("wrong_number", remark="Wrong number").json()["lead"]
    assert l["status"] == "not_interested" and l["next_followup_on"] is None and l["no_answer_count"] == 0


def test_last_remark_and_leads_with_no_date_on_home(client, admin):
    tok, _ = person(client, admin, "docsi")
    lead = new_lead(client, tok, "9000039010")
    for remark in ("Asked for rates", "Wants 3 inch rolls"):
        client.post(f"/crm/leads/{lead['id']}/activities", headers=bearer(tok), json={"kind": "call", "outcome": "interested", "remark": remark})
    row = client.get("/crm/leads", headers=bearer(tok)).json()["leads"][0]
    assert row["last_remark"]["text"] == "Wants 3 inch rolls"
    home = client.get("/crm/home", headers=bearer(tok)).json()
    assert home["followups"]["no_date"] == []
    r = client.patch(f"/crm/leads/{lead['id']}", headers=bearer(tok), json={"clear_followup": True})
    assert r.status_code == 422 and reason(r) == "followup_required"          # an open lead keeps a date
    with sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1]) as c:   # one from before that rule
        c.execute("UPDATE crm_leads SET next_followup_on = NULL WHERE id = ?", (lead["id"].replace("-", ""),))
    home = client.get("/crm/home", headers=bearer(tok)).json()
    assert [(b["id"], b["last_remark"]["text"]) for b in home["followups"]["no_date"]] == [(lead["id"], "Wants 3 inch rolls")]


# ---------- spam ----------

def test_spam_enquiries_make_no_lead(client, admin):
    from backend.inquiries.router import limiter
    limiter.reset()

    def leads():
        return client.get("/crm/leads?assigned_to=none&source=Website", headers=bearer(admin)).json()["total"]

    def ask(**kw):
        r = client.post("/inquiries", json={"full_name": "Test Person", "email": "a@example.com", "phone_number": "9000039020",
                                            "message": "Need rolls", **kw}, headers={"x-forwarded-for": "10.9.8.7"})
        assert r.status_code == 201, r.text   # a program is told nothing
        assert "reference_code" not in r.text
    n = leads()
    ask(full_name="qWxRtBnMzKpLdVeQa", message="zXcVbNmAsDfGhJk", phone_number="9000039021")
    ask(reference_code="anything", phone_number="9000039022")
    assert leads() == n
    ask(full_name="McDonaldDeSouza", message="Rolls", phone_number="9000039023")      # an odd name, a one-word message: a person
    ask(phone_number="9000039024")
    assert leads() == n + 2
    limiter.reset()
