"""Small helpers shared by the CRM routes."""
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from fastapi import HTTPException

IST = timezone(timedelta(hours=5, minutes=30))


def err(status: int, message: str, reason: str, **extra) -> HTTPException:
    """An error the page can show as it is (message) and act on (reason)."""
    return HTTPException(status_code=status, detail={"message": message, "reason": reason, **extra})


def today() -> date:
    """Today in India: follow-ups, sales and months go by the Indian date."""
    return datetime.now(IST).date()


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def money_text(x) -> Optional[str]:
    return f"{Decimal(x):.2f}" if x is not None else None


def parse_money(text) -> Optional[Decimal]:
    """₹1,23,456.78, "45000", "Rs. 4,500/-" -> Decimal; None when there is no number."""
    if text is None:
        return None
    if isinstance(text, (int, float, Decimal)):
        return Decimal(str(text)).quantize(Decimal("0.01"))
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(text))
    if not m:
        return None
    try:
        return Decimal(m.group(0).replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def cell(v) -> str:
    """A spreadsheet cell that cannot run as a formula (a remark typed as "=..." stays text)."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


# GST state codes: the first two digits of a GSTIN
STATES = {
    "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh", "05": "Uttarakhand",
    "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim",
    "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur", "15": "Mizoram", "16": "Tripura", "17": "Meghalaya",
    "18": "Assam", "19": "West Bengal", "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh",
    "24": "Gujarat", "26": "Dadra and Nagar Haveli and Daman and Diu", "27": "Maharashtra", "29": "Karnataka", "30": "Goa",
    "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu", "34": "Puducherry", "35": "Andaman and Nicobar Islands",
    "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh",
}


def good_gstin(g: str) -> bool:
    """15 characters in the GST pattern, with the right last (check) character: a mistyped one is caught."""
    if not re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", g) or g[:2] not in STATES:
        return False
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    total = 0
    for i, ch in enumerate(g[:14]):
        n = chars.index(ch) * (1 + i % 2)
        total += n // 36 + n % 36
    return chars[-total % 36] == g[14]


def clean_gstin(text: Optional[str]) -> Optional[str]:
    """A customer's GST number as it is saved: capitals, no spaces; None when empty. A mistyped one is refused."""
    g = re.sub(r"\s", "", text or "").upper()
    if g and not good_gstin(g):
        raise err(422, "Check the GST number: it is not a valid one. Leave it empty if you do not have it.", "bad_gstin")
    return g or None
