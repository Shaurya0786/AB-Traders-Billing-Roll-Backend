"""Staff quote: every price is worked out here, from the numbers in pricing_settings and pricing_items.
The response carries worked-out prices only, never the rates or margins behind them.

Money: Decimal throughout. A unit price (per roll, per kg) is rounded to paise first; the goods total is that
rounded unit price times the quantity, so the lines add up the way a bill does. Prices are before GST: the quote
gives the GST rate (from gst_rate) to show as "+ 18% GST", not a GST amount. Freight, typed by staff, is its own line."""
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException
from sqlalchemy import select

from ..database import session
from ..models import PricingItem, PricingSetting
from .schemas import QuoteRequest

PAISA = Decimal("0.01")
ROLL_TYPES = {"2": ("2 inch", "57 mm wide"), "3": ("3 inch", "79 mm wide")}
TIER_NAMES = {"dealer": "Dealer", "retail": "Retail"}
# thermal paper weights and the setting holding each one's paper rate; 72 gsm is optional (no row: not offered)
PAPERS = {"55": "thermal_paper_rate", "72": "thermal_paper_rate_72"}
# computer paper (single part), priced per 1000 sheets; offered only once all of these are set
COMPUTER = ["computer_paper_rate", "computer_divisor", "computer_mcont", "computer_ab_margin", "computer_margin"]
SHEETS = (1000, 900)
COMPUTER_GSM = (55, 72)

# every setting the quote needs; a missing one is a set-up mistake, reported by name
REQUIRED = [
    "gst_rate", "margin_dealer", "margin_retail", "dealer_moq_billing",
    "thermal_paper_rate", "thermal_builtin", "thermal_width_2", "thermal_width_3",
    "thermal_fixed_2", "thermal_fixed_3", "thermal_moq_boxes",
    "label_extra_length", "label_extra_width", "label_divisor", "label_moq_rolls",
]


def money(x: Decimal) -> Decimal:
    return x.quantize(PAISA, rounding=ROUND_HALF_UP)


def inr(x: Decimal) -> str:
    """₹ with Indian digit grouping: 1,23,456.78"""
    s = f"{money(x):.2f}"
    whole, frac = s.split(".")
    neg = whole.startswith("-")
    whole = whole.lstrip("-")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{'-' if neg else ''}₹{whole}.{frac}"


def count(n) -> str:
    return inr(Decimal(n))[1:-3]


def plain(d: Decimal) -> str:
    return format(d.normalize(), "f")


class QuoteService:
    async def _load(self):
        settings = {s.key: Decimal(s.value) for s in (await session.execute(select(PricingSetting))).scalars()}
        missing = [k for k in REQUIRED if k not in settings]
        if missing:
            raise HTTPException(status_code=503, detail=f"Pricing is not set up: missing {', '.join(missing)}.")
        items = (await session.execute(
            select(PricingItem).where(PricingItem.active.is_(True)).order_by(PricingItem.sort_order, PricingItem.label)
        )).scalars().all()
        return settings, items

    async def options(self) -> dict:
        """The choices for the staff page: names, sizes and box counts. No rates. Thermal also takes a custom length
        (item_id "custom", with roll_type and length_m) and a paper weight (gsm, from papers)."""
        settings, items = await self._load()
        by_kind = lambda k: [i for i in items if i.kind == k]
        return {
            "gst_percent": float(settings["gst_rate"] * 100),
            "tiers": [{"id": k, "name": v} for k, v in TIER_NAMES.items()],
            "papers": [{"id": g, "name": f"{g} gsm"} for g, k in PAPERS.items() if k in settings],
            "thermal": [
                {"id": t, "name": name, "note": note,
                 "sizes": [{"id": i.id, "label": i.label, "per_box": i.per_box} for i in by_kind("thermal") if i.roll_type == t]}
                for t, (name, note) in ROLL_TYPES.items()
            ],
            "labels": [{"id": i.id, "label": i.label} for i in by_kind("label")],
            "ribbon": [{"id": i.id, "label": i.label} for i in by_kind("ribbon")],
            "butter": [{"id": i.id, "label": i.label} for i in by_kind("butter")],
            "computer": {"gsm": list(COMPUTER_GSM), "sheets": list(SHEETS)} if all(k in settings for k in COMPUTER) else None,
            "moq": {
                "thermal": f"Dealer order: minimum {count(settings['thermal_moq_boxes'])} boxes or billing of at least {inr(settings['dealer_moq_billing'])}.",
                "labels": f"Dealer order: minimum {count(settings['label_moq_rolls'])} rolls or billing of at least {inr(settings['dealer_moq_billing'])}.",
            },
        }

    @staticmethod
    def _rolls_a_box(items, roll_type: str, length_m: Decimal) -> int:
        """Rolls in a box for a custom length, estimated from the preset sizes of the same roll type: a box holds
        about the same metres of paper whatever the roll size, so rolls a box = (metres a box) / (metres a roll),
        with metres a box the average over the presets."""
        presets = [i for i in items if i.kind == "thermal" and i.roll_type == roll_type and i.per_box and i.length_m]
        if not presets:
            raise HTTPException(status_code=503, detail="No preset sizes to estimate the rolls a box from.")
        metres_a_box = sum(Decimal(i.length_m) * i.per_box for i in presets) / len(presets)
        return max(1, int((metres_a_box / length_m).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))

    async def quote(self, q: QuoteRequest) -> dict:
        return (await self.priced(q))[0]

    async def priced(self, q: QuoteRequest) -> tuple[dict, dict]:
        """The quote as the page shows it, and its plain numbers for the server's own use (a document's lines and the
        lowest-price check): unit, lowest and qty as Decimals, never sent to the page."""
        s, items = await self._load()
        margin = s[f"margin_{q.tier}"]
        floor = s.get(f"floor_{q.tier}")  # lowest price = cost x this; optional (no row: no lowest shown)
        tier = TIER_NAMES[q.tier]
        custom = q.product == "thermal" and q.item_id == "custom"
        if custom or q.product == "computer":
            item = None
        else:
            kind = {"thermal": "thermal", "labels": "label", "ribbon": "ribbon", "butter": "butter"}[q.product]
            item = next((i for i in items if i.id == q.item_id and i.kind == kind), None)
            if not item:
                raise HTTPException(status_code=422, detail="Pick a size or material from the list.")

        # cost: one unit (a roll, a ribbon roll, a kg) before the dealer or retail margin
        if q.product == "thermal":
            paper_rate = s.get(PAPERS[q.gsm])
            if paper_rate is None:
                raise HTTPException(status_code=422, detail=f"{q.gsm} gsm paper is not priced yet.")
            if custom:
                if q.roll_type not in ROLL_TYPES:
                    raise HTTPException(status_code=422, detail="Pick 2 inch or 3 inch.")
                if not q.length_m:
                    raise HTTPException(status_code=422, detail="Enter the roll length in metres.")
                roll_type, length_m = q.roll_type, q.length_m
                per_box = self._rolls_a_box(items, roll_type, length_m)
                width = ROLL_TYPES[roll_type][1].split(" ")[0]
                title = f"{width} mm × {plain(length_m)} m (custom) · {ROLL_TYPES[roll_type][0]} roll · {q.gsm} gsm"
                unit_note = f"About {per_box} rolls a box (estimated from your sizes)"
            else:
                if item.roll_type not in ROLL_TYPES or item.length_m is None or not item.per_box:
                    raise HTTPException(status_code=503, detail=f"Pricing item {item.id} is incomplete.")
                roll_type, length_m, per_box = item.roll_type, Decimal(item.length_m), item.per_box
                title = f"{item.label} · {ROLL_TYPES[roll_type][0]} roll · {q.gsm} gsm"
                unit_note = f"{per_box} rolls a box"
            area = s[f"thermal_width_{roll_type}"] * length_m / 1000
            cost = (area * paper_rate + s[f"thermal_fixed_{roll_type}"]) * s["thermal_builtin"]
            unit_name = "roll"
            qty = q.boxes * per_box if q.boxes else None
            unit = money(cost * margin)
            qty_text = f"{count(q.boxes)} boxes × {per_box} = {count(qty)} rolls × {inr(unit)}" if qty else None

        elif q.product == "labels":
            if q.length_mm is None or q.width_mm is None:
                raise HTTPException(status_code=422, detail="Enter the label's length and width.")
            if not q.labels_per_roll:
                raise HTTPException(status_code=422, detail="Enter the labels per roll.")
            if item.base_price is None:
                raise HTTPException(status_code=503, detail=f"Pricing item {item.id} has no rate.")
            label_cost = ((q.length_mm + s["label_extra_length"]) * (q.width_mm + s["label_extra_width"])
                          / s["label_divisor"]) * Decimal(item.base_price)
            cost = label_cost * q.labels_per_roll
            unit_name = "roll"
            title = f"{plain(q.length_mm)} × {plain(q.width_mm)} mm · {item.label} · {count(q.labels_per_roll)} labels a roll"
            unit_note = f"₹{(label_cost * margin).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)} a label"
            qty = q.rolls
            unit = money(cost * margin)
            qty_text = f"{count(q.rolls)} rolls × {inr(unit)}" if q.rolls else None

        elif q.product == "computer":
            # single part, per 1000 sheets: (length x width in inches x gsm x paper rate) / divisor, plus M/cont and the
            # AB margin; the office's own margin (computer_margin) is part of this formula, the same for dealer and retail
            if not all(k in s for k in COMPUTER):
                raise HTTPException(status_code=422, detail="Computer paper is not priced yet.")
            if q.length_in is None or q.width_in is None or q.paper_gsm is None:
                raise HTTPException(status_code=422, detail="Enter the sheet size in inches and pick the gsm.")
            sheets = q.sheets or 1000
            per_1000 = (q.length_in * q.width_in * q.paper_gsm * s["computer_paper_rate"] / s["computer_divisor"]
                        + s["computer_mcont"] + s["computer_ab_margin"])
            cost = per_1000 * sheets / 1000
            margin = s["computer_margin"]
            floor = s.get("computer_floor")  # lowest = cost x this, dealer and retail alike; optional
            unit_name = "packet"
            title = f"Computer paper {plain(q.length_in)} × {plain(q.width_in)} in · {q.paper_gsm} gsm · single part"
            unit_note = f"{count(sheets)} sheets a packet"
            unit = money(cost * margin)
            qty = q.packets
            qty_text = f"{count(q.packets)} packets × {inr(unit)}" if q.packets else None

        else:  # ribbon, butter
            if item.base_price is None:
                raise HTTPException(status_code=503, detail=f"Pricing item {item.id} has no price.")
            cost = Decimal(item.base_price)
            unit = money(cost * margin)
            if q.product == "ribbon":
                unit_name, title, unit_note, qty = "ribbon roll", f"Wax ribbon {item.label} mm", None, q.rolls
                qty_text = f"{count(q.rolls)} rolls × {inr(unit)}" if q.rolls else None
            else:
                unit_name, title, unit_note, qty = "kg", item.label, "Sold by weight", q.kg
                qty_text = f"{plain(q.kg)} kg × {inr(unit)}" if q.kg else None

        lowest = money(cost * floor) if floor is not None else None

        # GST is not worked out here: the quote shows prices before GST and says "+ 18% GST" on its own line.
        result = {
            "tier": tier,
            "title": title,
            "gst_percent": float(s["gst_rate"] * 100),
            "unit": {"name": unit_name, "price": inr(unit), "note": unit_note,
                     "lowest": inr(lowest) if lowest is not None else None},
            "total": None,
            "moq": None,
        }
        if qty:
            goods = money(unit * Decimal(qty))
            freight = money(q.freight)
            result["total"] = {
                "quantity": qty_text,
                "goods": inr(goods),
                "freight": inr(freight),
                "total": inr(goods + freight),
                # the lowest staff may agree to for this order: the lowest unit price, the same freight
                "lowest_total": inr(money(lowest * Decimal(qty)) + freight) if lowest is not None else None,
            }
            if q.tier == "dealer" and q.product in ("thermal", "labels"):
                if q.product == "thermal":
                    ok = q.boxes >= s["thermal_moq_boxes"] or goods >= s["dealer_moq_billing"]
                    rule = f"{count(s['thermal_moq_boxes'])} boxes"
                else:
                    ok = q.rolls >= s["label_moq_rolls"] or goods >= s["dealer_moq_billing"]
                    rule = f"{count(s['label_moq_rolls'])} rolls"
                result["moq"] = {"ok": ok, "message": None if ok else
                                 f"Below the dealer minimum: needs {rule} or billing of at least {inr(s['dealer_moq_billing'])} (before GST)."}
        return result, {"unit": unit, "lowest": lowest, "qty": Decimal(qty) if qty else None, "unit_name": unit_name}
