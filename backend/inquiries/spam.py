"""Is a website enquiry a program's, not a person's? Every one so far (Nov and Dec 2026) had one long word of random
letters as the name and another as the message ("qWxRtBnMzKpLd"). Both must look like that before an enquiry is held
back, so a person with an odd name, or a one-word message, always gets through."""
import re

from ..schemas import InquiryCreate


def _random_letters(text: str, length: int, switches: int) -> bool:
    """One word of letters whose case jumps from small to capital again and again."""
    return bool(re.fullmatch(rf"[A-Za-z]{{{length},}}", text)) and len(re.findall(r"[a-z][A-Z]", text)) >= switches


def is_spam(i: InquiryCreate) -> bool:
    if (i.reference_code or "").strip():
        return True
    return _random_letters(i.full_name.strip(), 12, 3) and _random_letters((i.message or "").strip(), 10, 2)
