"""Phone numbers in one form, so the same number always matches.

Indian mobiles become their 10 digits: "+91 90000-12345", "090000 12345", "919000012345" and "9000012345" are
all 9000012345. Landlines keep their area code without the leading 0 (0161 2345678 -> 1612345678). Anything with
fewer than 8 digits is not a number we can call."""
import re
from typing import Optional


def clean(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if str(raw).strip().startswith("+") and not digits.startswith("91"):
        return digits if 8 <= len(digits) <= 15 else None   # a foreign number, kept whole
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 13 and digits.startswith("091"):
        digits = digits[3:]
    digits = digits.lstrip("0") if len(digits) == 11 and digits.startswith("0") else digits
    if len(digits) < 8 or len(digits) > 12:
        return None
    return digits


def split(raw: Optional[str]) -> list[str]:
    """A cell or field with more than one number ("90000 12345 / 90000 54321") -> each number as written."""
    if not raw:
        return []
    parts = re.split(r"[/,;|]|\s{2,}|\bor\b|\band\b", str(raw))
    return [p.strip() for p in parts if p and re.search(r"\d", p)]


def display(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw)).strip()[:40]
