from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import uuid4
from sqlalchemy import String, Integer, Float, Text, DateTime, Boolean, ForeignKey, Numeric
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.postgresql import UUID

from .database import Base

class Product(Base):
    __tablename__ = "products"
    
    id: Mapped[uuid4] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    price_per_roll: Mapped[float] = mapped_column(Float, nullable=False)
    image_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    category: Mapped[str] = mapped_column(String(255), nullable=False)
    category_slug: Mapped[str] = mapped_column(String(255), nullable=False)
    features: Mapped[Optional[str]] = mapped_column(Text, nullable=True) # JSON string or delimiter separated
    specifications: Mapped[Optional[str]] = mapped_column(Text, nullable=True) # JSON string or delimiter separated

class Inquiry(Base):
    __tablename__ = "inquiries"
    
    id: Mapped[uuid4] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4, index=True)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    phone_number: Mapped[str] = mapped_column(String(20), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    
    # Generic inquiry fields
    product_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    estimated_quantity: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    
    # Custom Quote specific fields
    is_custom_quote: Mapped[bool] = mapped_column(Boolean, default=False)
    roll_width: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    roll_diameter: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    exact_quantity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class SiteStatistic(Base):
    __tablename__ = "site_statistics"
    
    id: Mapped[uuid4] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4, index=True)
    key: Mapped[str] = mapped_column(String(50), unique=True, index=True) # e.g., 'experience_years'
    value: Mapped[str] = mapped_column(String(50)) # e.g., '15+'


class InquiryItem(Base):
    """A product in an enquiry (from the website's cart): the product's slug, its name when the enquiry was sent,
    and the boxes asked for. Kept as text, not a link to products, so the record stays readable after a product
    is renamed or removed."""
    __tablename__ = "inquiry_items"

    id: Mapped[uuid4] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    inquiry_id: Mapped[uuid4] = mapped_column(UUID(as_uuid=True), ForeignKey("inquiries.id", ondelete="CASCADE"), index=True, nullable=False)
    product_slug: Mapped[str] = mapped_column(String(255), nullable=False)
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    boxes: Mapped[int] = mapped_column(Integer, nullable=False)


class PricingSetting(Base):
    """One number the staff quote uses (a rate, a margin, the GST rate, a minimum order), by name. The owner edits
    these in Supabase; they never leave the server (the quote endpoint returns worked-out prices only)."""
    __tablename__ = "pricing_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class PricingItem(Base):
    """A choice in the staff quote, with its own numbers: a thermal roll size (kind 'thermal': roll_type '2' or '3',
    length_m, per_box), a label material (kind 'label': base_price = rate), a ribbon size (kind 'ribbon':
    base_price per roll) or butter paper (kind 'butter': base_price per kg).
    The lowest prices staff may offer are pricing_settings floor_dealer and floor_retail (cost x each); optional."""
    __tablename__ = "pricing_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    roll_type: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # the roll's paper length in metres, as priced (the database column is named length_mm)
    length_m: Mapped[Optional[Decimal]] = mapped_column("length_mm", Numeric(10, 2), nullable=True)
    per_box: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    base_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
