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
