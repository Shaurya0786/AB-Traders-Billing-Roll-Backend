from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field


class QuoteRequest(BaseModel):
    """What the employee picked and typed. Only the fields of the chosen product are used."""
    tier: Literal["dealer", "retail"]
    product: Literal["thermal", "labels", "ribbon", "butter", "computer"]
    item_id: str = Field(..., min_length=1, max_length=64)  # thermal size ("custom" for a typed length), label material, ribbon size or butter item
    roll_type: Optional[Literal["2", "3"]] = None                     # thermal, custom length
    length_m: Optional[Decimal] = Field(None, gt=0, le=2000)         # thermal, custom length: metres, as priced
    gsm: Literal["55", "72"] = "55"                                   # thermal paper weight
    boxes: Optional[int] = Field(None, ge=1, le=100000)             # thermal
    length_mm: Optional[Decimal] = Field(None, gt=0, le=1000)        # labels
    width_mm: Optional[Decimal] = Field(None, gt=0, le=1000)         # labels
    labels_per_roll: Optional[int] = Field(None, ge=1, le=1000000)   # labels
    rolls: Optional[int] = Field(None, ge=1, le=1000000)             # labels, ribbon
    kg: Optional[Decimal] = Field(None, gt=0, le=100000)             # butter
    length_in: Optional[Decimal] = Field(None, gt=0, le=100)        # computer paper: sheet length, inches
    width_in: Optional[Decimal] = Field(None, gt=0, le=100)         # computer paper: sheet width, inches
    paper_gsm: Optional[Literal[55, 72]] = None                     # computer paper
    sheets: Optional[Literal[1000, 900]] = None                     # computer paper: sheets a packet
    packets: Optional[int] = Field(None, ge=1, le=1000000)          # computer paper
    freight: Decimal = Field(Decimal("0"), ge=0, le=10000000)        # rupees, typed by the employee
