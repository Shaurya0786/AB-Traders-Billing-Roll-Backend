from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field


class QuoteRequest(BaseModel):
    """What the employee picked and typed. Only the fields of the chosen product are used."""
    tier: Literal["dealer", "retail"]
    product: Literal["thermal", "labels", "ribbon", "butter"]
    item_id: str = Field(..., min_length=1, max_length=64)  # thermal size, label material, ribbon size or butter item
    boxes: Optional[int] = Field(None, ge=1, le=100000)             # thermal
    length_mm: Optional[Decimal] = Field(None, gt=0, le=1000)        # labels
    width_mm: Optional[Decimal] = Field(None, gt=0, le=1000)         # labels
    labels_per_roll: Optional[int] = Field(None, ge=1, le=1000000)   # labels
    rolls: Optional[int] = Field(None, ge=1, le=1000000)             # labels, ribbon
    kg: Optional[Decimal] = Field(None, gt=0, le=100000)             # butter
    freight: Decimal = Field(Decimal("0"), ge=0, le=10000000)        # rupees, typed by the employee
