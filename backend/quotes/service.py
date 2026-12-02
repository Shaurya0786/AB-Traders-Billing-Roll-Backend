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
        """The choices for the staff page: names, sizes and box counts. No rates."""
        settings, items = await self._load()
        by_kind = lambda k: [i for i in items if i.kind == k]
        return {
            "gst_percent": float(settings["gst_rate"] * 100),
            "tiers": [{"id": k, "name": v} for k, v in TIER_NAMES.items()],
            "thermal": [
                {"id": t, "name": name, "note": note,
                 "sizes": [{"id": i.id, "label": i.label, "per_box": i.per_box} for i in by_kind("thermal") if i.roll_type == t]}
                for t, (name, note) in ROLL_TYPES.items()
            ],
            "labels": [{"id": i.id, "label": i.label} for i in by_kind("label")],
            "ribbon": [{"id": i.id, "label": i.label} for i in by_kind("ribbon")],
            "butter": [{"id": i.id, "label": i.label} for i in by_kind("butter")],
            "moq": {
                "thermal": f"Dealer order: minimum {count(settings['thermal_moq_boxes'])} boxes or billing of at least {inr(settings['dealer_moq_billing'])}.",
                "labels": f"Dealer order: minimum {count(settings['label_moq_rolls'])} rolls or billing of at least {inr(settings['dealer_moq_billing'])}.",
            },
        }

    async def quote(self, q: QuoteRequest) -> dict:
        s, items = await self._load()
        kind = {"thermal": "thermal", "labels": "label", "ribbon": "ribbon", "butter": "butter"}[q.product]
        item = next((i for i in items if i.id == q.item_id and i.kind == kind), None)
        if not item:
            raise HTTPException(status_code=422, detail="Pick a size or material from the list.")
        margin = s[f"margin_{q.tier}"]
        tier = TIER_NAMES[q.tier]
        moq = None

        if q.product == "thermal":
            if item.roll_type not in ROLL_TYPES or item.length_mm is None or not item.per_box:
                raise HTTPException(status_code=503, detail=f"Pricing item {item.id} is incomplete.")
            area = s[f"thermal_width_{item.roll_type}"] * Decimal(item.length_mm) / 1000
            cost = (area * s["thermal_paper_rate"] + s[f"thermal_fixed_{item.roll_type}"]) * s["thermal_builtin"]
            unit = money(cost * margin)
            unit_name = "roll"
            title = f"{item.label} · {ROLL_TYPES[item.roll_type][0]} roll"
            unit_note = f"{item.per_box} rolls a box"
            qty = qty_text = None
            if q.boxes:
                qty = q.boxes * item.per_box
                qty_text = f"{count(q.boxes)} boxes × {item.per_box} = {count(qty)} rolls × {inr(unit)}"

        elif q.product == "labels":
            if q.length_mm is None or q.width_mm is None:
                raise HTTPException(status_code=422, detail="Enter the label's length and width.")
            if not q.labels_per_roll:
                raise HTTPException(status_code=422, detail="Enter the labels per roll.")
            if item.base_price is None:
                raise HTTPException(status_code=503, detail=f"Pricing item {item.id} has no rate.")
            per_label = ((q.length_mm + s["label_extra_length"]) * (q.width_mm + s["label_extra_width"])
                         / s["label_divisor"]) * Decimal(item.base_price) * margin
            unit = money(per_label * q.labels_per_roll)
            unit_name = "roll"
            title = f"{plain(q.length_mm)} × {plain(q.width_mm)} mm · {item.label} · {count(q.labels_per_roll)} labels a roll"
            unit_note = f"₹{per_label.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)} a label"
            qty = q.rolls
            qty_text = f"{count(q.rolls)} rolls × {inr(unit)}" if q.rolls else None

        elif q.product == "ribbon":
            if item.base_price is None:
                raise HTTPException(status_code=503, detail=f"Pricing item {item.id} has no price.")
            unit = money(Decimal(item.base_price) * margin)
            unit_name = "ribbon roll"
            title = f"Wax ribbon {item.label} mm"
            unit_note = None
            qty = q.rolls
            qty_text = f"{count(q.rolls)} rolls × {inr(unit)}" if q.rolls else None

        else:  # butter
            if item.base_price is None:
                raise HTTPException(status_code=503, detail=f"Pricing item {item.id} has no price.")
            unit = money(Decimal(item.base_price) * margin)
            unit_name = "kg"
            title = item.label
            unit_note = "Sold by weight"
            qty = q.kg
            qty_text = f"{plain(q.kg)} kg × {inr(unit)}" if q.kg else None

        # GST is not worked out here: the quote shows prices before GST and says "+ 18% GST" on its own line.
        result = {
            "tier": tier,
            "title": title,
            "gst_percent": float(s["gst_rate"] * 100),
            "unit": {"name": unit_name, "price": inr(unit), "note": unit_note},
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
        return result
