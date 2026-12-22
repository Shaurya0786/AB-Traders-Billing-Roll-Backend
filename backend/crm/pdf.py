"""Draws a quotation or proforma invoice (documents.py) as an A4 PDF, in RajSon's red and yellow. It only prints what it
is given: no sums here."""
from datetime import date
from decimal import Decimal
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from ..quotes.service import count, inr

ASSETS = Path(__file__).parent / "assets"
RED, YELLOW, INK, MUTED = (196, 35, 26), (255, 211, 77), (28, 28, 30), (90, 90, 96)
LINE, SOFT, WHITE = (222, 222, 226), (247, 246, 244), (255, 255, 255)
M, W = 14, 182                        # margin; the width between the margins (A4 is 210 mm)


def day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%B %Y}"


def rs(text: str) -> str:
    return inr(Decimal(text))


def short(text: str) -> str:
    """An amount without its .00"""
    return rs(text).removesuffix(".00")


def qty(text: str) -> str:
    whole, _, frac = text.partition(".")
    return count(int(whole)) + (f".{frac}" if frac else "")


def plural(unit: str) -> str:
    """roll -> rolls, box -> boxes; kg stays kg."""
    if unit.lower() in ("kg", "gm", "g") or unit.endswith("s"):
        return unit
    return unit + ("es" if unit.endswith(("x", "ch", "sh")) else "s")


class Page(FPDF):
    def __init__(self, d: dict):
        super().__init__(format="A4")
        self.d = d = {**d, "number": d["number"] or "Draft, not approved"}   # no number: still waiting for an admin
        self.add_font("F", "", ASSETS / "Figtree-Regular.ttf")
        self.add_font("F", "B", ASSETS / "Figtree-Bold.ttf")
        self.c_margin = 0
        self.set_margins(M, 14, M)
        self.set_auto_page_break(True, 20)
        self.set_title(f"{d['title']} {d['number']}")
        self.set_author(d["seller"]["name"])
        self.add_page()

    def ink(self, size: float, bold: bool = False, color=INK) -> None:
        self.set_font("F", "B" if bold else "", size)
        self.set_text_color(*color)

    def lines(self, w: float, text: str, size: float, bold: bool = False) -> list:
        """The text broken to fit a width."""
        self.ink(size, bold)
        return self.multi_cell(w, 5, text, dry_run=True, output="LINES") if text else []

    def block(self, x: float, w: float, rows: list, align: str = "L") -> None:
        """Rows of (text, size, bold, colour) one under another in a column; empty ones are skipped."""
        for text, size, bold, color in rows:
            if text:
                self.set_x(x)
                self.ink(size, bold, color)
                self.multi_cell(w, size * 0.5, text, align=align, new_x=XPos.LEFT, new_y=YPos.NEXT)

    def room(self, h: float) -> None:
        if self.will_page_break(h):
            self.add_page()

    def heading(self, text: str, keep: float = 20) -> None:
        """A section's heading, never left alone at the foot of a page."""
        self.room(keep)
        self.ink(10.5, True, RED)
        self.cell(W, 5.5, text)
        self.ln(7)

    def footer(self) -> None:
        self.set_y(-13)
        self.ink(8, color=MUTED)
        text = f"{self.d['title']} {self.d['number']}"
        if self.d["kind"] == "proforma":
            text = " · ".join(x for x in (self.d["number"], "Original for consignee", "Not a tax invoice", self.d["jurisdiction"]) if x)
        self.cell(W - 25, 5, text)
        self.cell(25, 5, f"Page {self.page_no()}", align="R")


def band(p: Page) -> None:
    """The red band across the top: the logo on white, the firm, and what this paper is."""
    d, s = p.d, p.d["seller"]
    about = [(s["address"], 8.5, False, WHITE), (s["phone"], 8.5, False, WHITE), (s["email"], 8.5, False, WHITE),
             (f"GSTIN {s['gstin']}", 8.5, True, WHITE)]
    title = d["title"].replace(" / ", " /\n")
    # as tall as the firm's lines need, so a long address never runs out of the red
    high = max(42, 48 if "\n" in title else 0, 27 + 4.25 * sum(len(p.lines(78, t, size, bold)) for t, size, bold, _ in about)
               + 10 * (len(p.lines(78, s["name"], 20, True)) - 1))
    p.set_fill_color(*RED)
    p.rect(0, 0, 210, high, style="F")
    p.set_fill_color(*WHITE)
    p.rect(M, 9, 38, 24, style="F", round_corners=True, corner_radius=2.5)
    p.image(ASSETS / "rajson-logo.png", x=M + 3, y=14, w=32)       # 326 x 141: 13.8 mm high
    p.set_y(9)
    p.block(M + 44, 78, [(s["name"], 20, True, WHITE)])
    p.ln(1.2)
    p.block(M + 44, 78, about)
    p.set_y(9)
    p.block(M + W - 58, 58, [(title, 14 if "\n" in title else 18, True, WHITE)], "R")
    p.ln(1.2)
    p.block(M + W - 58, 58, [(f"No. {d['number']}" if "/" in d["number"] else d["number"], 9.5, True, WHITE), (day(d["date"]), 9.5, False, WHITE)], "R")
    if s.get("website"):
        p.ink(8.5, True)
        w = p.get_string_width(s["website"]) + 7
        y = max(30, p.get_y() + 1.5)
        p.set_fill_color(*YELLOW)
        p.rect(M + W - w, y, w, 6.5, style="F", round_corners=True, corner_radius=1.5)
        p.set_xy(M + W - w, y)
        p.cell(w, 6.5, s["website"], align="C", link=f"https://{s['website']}")
    p.set_y(high + 8)


def buyer(p: Page) -> None:
    d, b = p.d, p.d["buyer"]
    where = ", ".join(x for x in (b["address"], b["city"] if b["city"].lower() not in b["address"].lower() else "") if x)
    top = p.get_y()
    p.block(M, 118, [
        ("Prepared for" if d["kind"] == "quotation" else "Bill to", 9, True, RED), (b["firm"] or b["name"], 13, True, INK),
        (b["name"] if b["firm"] else "", 10, False, INK), (b["dept"], 10, False, INK), (where, 10, False, INK),
        (" · ".join(x for x in (f"{b['state_name']} ({b['state']})" if b["state"] else "", b["phone"]) if x), 10, False, INK),
        (f"GSTIN {b['gstin']}" if b["gstin"] else "", 10, True, INK)])
    end = p.get_y()
    p.set_y(top)
    low = top
    for name, value in (("Valid till", day(d["valid_till"]) if d["valid_till"] else ""), ("Vehicle no.", d["vehicle"]), ("Private mark", d["mark"])):
        if value:
            p.block(M + W - 58, 58, [(name, 9, True, RED), (value, 11, True, INK)], "R")
            low = p.get_y()
            p.ln(1.5)
    p.set_y(max(end, low) + 6)
    if d["subject"]:
        p.block(M, W, [(d["subject"], 11, True, INK)])
        p.ln(1.5)
        p.block(M, W, [(d["intro"], 10, False, INK)])
        p.ln(5)


def specs(p: Page) -> bool:
    """A quotation's product details: a box for each different product, its size and make in a grid. Items that differ
    only in name and price share one box. Too many different ones: none here, they go under each item's name."""
    groups: list = []
    for l in p.d["lines"]:
        rows = l["specs"] + ([["HSN", l["hsn"]]] if l["hsn"] else [])
        same = next((g for g in groups if g[1] == rows), None)
        if same:
            same[0].append(l["title"])
        elif rows:
            groups.append(([l["title"]], rows))
    if p.d["kind"] != "quotation" or not groups or len(groups) > 4:
        return False
    p.heading("Product details", 32)
    pad = 4
    for titles, rows in groups:
        across = 5 if len(rows) == 5 else 4           # five in one row, not one alone on the next
        w = (W - 2 * pad) / across
        name = p.lines(W - 2 * pad, ", ".join(dict.fromkeys(titles)), 10.5, True)
        grid = [rows[i:i + across] for i in range(0, len(rows), across)]
        tall = [max(len(p.lines(w - 3, v, 10, True)) for _, v in g) * 4.8 + 7 for g in grid]
        h = len(name) * 5.2 + sum(tall) + 6
        p.room(h)
        y = p.get_y()
        p.set_fill_color(*SOFT)
        p.rect(M, y, W, h, style="F", round_corners=True, corner_radius=2)
        p.set_y(y + 3.5)
        p.block(M + pad, W - 2 * pad, [("\n".join(name), 10.5, True, INK)])
        y += 3.5 + len(name) * 5.2 + 1
        for g, t in zip(grid, tall):
            for i, (k, v) in enumerate(g):
                p.set_y(y)
                p.block(M + pad + i * w, w - 3, [(k, 8.5, False, MUTED), (v, 10, True, INK)])
            y += t
        p.set_y(y + 1.5 + 2)
    p.ln(3)
    return True


def prices(p: Page, details_shown: bool) -> None:
    d = p.d
    lines, options = d["lines"], d["options"]
    hsn = not details_shown and any(l["hsn"] for l in lines)
    # the columns to the right of the item: heading, width, and each line's text (with a small line under it)
    cols = []
    if hsn:
        cols.append(("HSN", 22, [(l["hsn"], "") for l in lines]))
    if any(l["quantity"] for l in lines):
        cols.append(("Quantity", 30, [(f"{qty(l['quantity'])} {l['unit_words']}", "") for l in lines]))
    cols.append(("Rate", 28, [(rs(l["rate"]), f"per {l['unit']}") for l in lines]))
    for o in options:
        cols.append((f"{qty(o['quantity'])} {plural(lines[0]['unit'])}", 30, [(short(a), "") for a in o["amounts"]]))
    if d["total"] is not None:
        cols.append(("Amount", 32, [(rs(l["amount"]), "") for l in lines]))
    no = 8 if d["kind"] == "proforma" else 0            # a proforma numbers its items
    item_w = W - sum(c[1] for c in cols) - 6 - no

    def top() -> None:
        p.set_fill_color(*INK)
        y = p.get_y()
        p.rect(M, y, W, 8, style="F")
        p.ink(9, True, WHITE)
        p.set_xy(M + 3, y)
        if no:
            p.cell(no, 8, "No.")
        p.cell(item_w, 8, "Item")
        for name, w, _ in cols:
            p.cell(w, 8, name, align="R")
        p.set_y(y + 8)

    if d["kind"] == "quotation":
        p.heading("Prices", 30)
    top()
    for i, l in enumerate(lines):
        more = "" if details_shown else " · ".join(v if k in ("Size", "Label size", "Material", "Paper", "Packing", "Type", "Item", "Details") else f"{k}: {v}"
                                                   for k, v in l["specs"])
        name, under = p.lines(item_w - 4, l["title"], 10.5, True), p.lines(item_w - 4, more, 8.5)
        h = max(len(name) * 5.2 + len(under) * 4.3, 9.6) + 5
        if p.will_page_break(h):
            p.add_page()
            top()
        y = p.get_y()
        if no:
            p.set_xy(M + 3, y + 2.5)
            p.ink(10.5)
            p.cell(no, 5.2, str(i + 1))
        p.set_y(y + 2.5)
        p.block(M + 3 + no, item_w - 4, [("\n".join(name), 10.5, True, INK), ("\n".join(under), 8.5, False, MUTED)])
        x = M + 3 + no + item_w
        for _, w, texts in cols:
            p.set_xy(x, y + 2.5)
            p.ink(10.5, bool(options) or texts is cols[-1][2])
            p.cell(w, 5.2, texts[i][0], align="R")
            p.set_xy(x, y + 7.7)
            p.ink(8.5, color=MUTED)
            p.cell(w, 4.3, texts[i][1], align="R")
            x += w
        p.set_draw_color(*LINE)
        p.set_line_width(0.25)
        p.line(M, y + h, M + W, y + h)
        p.set_y(y + h)
    p.ln(3)
    if d["total"] is None:
        freight = f"Freight {short(d['freight'])} extra." if Decimal(d["freight"]) else "Freight extra, as applicable."
        p.block(M, W, [(f"Prices are before GST. GST {d['gst_percent']}% extra. {freight}", 10, False, INK)])
        p.ln(5)


def totals(p: Page) -> None:
    d = p.d
    if d["total"] is None:
        return
    rows = [("Goods", d["goods"]), ("Freight", d["freight"])] if Decimal(d["freight"]) else []
    rows.append(("Taxable value", str(Decimal(d["goods"]) + Decimal(d["freight"]))))
    rows += [(t["name"], t["amount"]) for t in d["taxes"]]
    p.room(6 * len(rows) + 24)
    x, w = M + W - 86, 86
    if d["kind"] == "proforma" and len(d["lines"]) > 1 and len({l["unit"] for l in d["lines"]}) == 1:
        n = sum(Decimal(l["quantity"]) for l in d["lines"])
        p.ink(10, color=MUTED)
        p.set_x(M + 3)
        p.cell(26, 6, "Total quantity")
        p.ink(10, True)
        p.cell(50, 6, f"{qty(format(n.normalize(), 'f'))} {plural(d['lines'][0]['unit']) if n != 1 else d['lines'][0]['unit']}")
    for name, amount in rows:
        p.set_x(x + 4)
        p.ink(10, color=MUTED)
        p.cell(w - 44, 6, name)
        p.ink(10)
        p.cell(37, 6, rs(amount), align="R")
        p.ln(6)
    p.ln(1.5)
    y = p.get_y()
    p.set_fill_color(*YELLOW)
    p.rect(x, y, w, 11, style="F", round_corners=True, corner_radius=2)
    p.set_xy(x + 4, y)
    p.ink(11, True)
    p.cell(w - 44, 11, "Total with GST")
    p.ink(13, True)
    p.cell(37, 11, rs(d["total"]), align="R")
    p.set_y(y + 13)
    p.block(M, W - 3, [(d["words"], 9, False, MUTED)], "R")
    p.ln(4)


def bank(p: Page) -> None:
    b = p.d["bank"]
    if not b:
        return
    rows = [(k, v) for k, v in (("Account name", b["account_name"]), ("Bank", b["bank"]), ("Account number", b["account_no"]),
                                ("IFSC", b["ifsc"]), ("UPI", b["upi"])) if v]
    p.heading("Pay to", 9 + 5.6 * len(rows))
    for k, v in rows:
        p.ink(10, color=MUTED)
        p.cell(34, 5.6, k)
        p.ink(10, True)
        p.cell(W - 34, 5.6, v)
        p.ln(5.6)
    p.ln(4)


def terms(p: Page) -> None:
    if p.d["terms"]:
        p.heading("Terms and conditions", 16)
        for x in p.d["terms"]:
            tall = len(p.lines(W - 5, x, 10)) * 5
            if tall < 200:
                p.room(tall)
            y = p.get_y()
            p.set_fill_color(*RED)
            p.ellipse(M + 0.4, y + 1.8, 1.4, 1.4, style="F")
            p.block(M + 5, W - 5, [(x, 10, False, INK)])
            p.ln(0.8)
        p.ln(3)
    if p.d["closing"]:
        p.block(M, W, [(p.d["closing"], 10, False, INK)])
        p.ln(4)


def sign(p: Page) -> None:
    p.room(34)
    p.block(M + W - 70, 70, [(f"For {p.d['seller']['name']}", 10.5, True, INK)], "R")
    p.ln(15)                                      # room for a signature and stamp
    p.set_draw_color(*LINE)
    p.set_line_width(0.3)
    p.line(M + W - 52, p.get_y(), M + W, p.get_y())
    p.ln(1.5)
    p.block(M + W - 70, 70, [("Authorised signatory", 9, False, MUTED), (f"Prepared by {p.d['by']}", 8.5, False, MUTED)], "R")


def render(d: dict) -> bytes:
    p = Page(d)
    band(p)
    buyer(p)
    prices(p, specs(p))
    totals(p)
    bank(p)
    terms(p)
    sign(p)
    return bytes(p.output())
