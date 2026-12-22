"""CRM tables, step 1: staff logins, their sessions, login attempts and the audit log.

Times are UTC, stored without a time zone (as the rest of this database)."""
from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base

KINDS = ("admin", "office", "field")


class StaffUser(Base):
    """A person who logs in to the CRM. kind: admin (sees and manages everything; the owner and whoever runs the CRM), office or field staff.
    An admin sets each person's password; password_hash is scrypt (see auth.py), the password is never stored."""
    __tablename__ = "staff_users"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    login: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)  # lower case
    email: Mapped[Optional[str]] = mapped_column(String(254), nullable=True)                 # optional, lower case
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    daily_leads: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)   # new leads from the bank each day
    daily_sheet_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)   # ...only of this sheet type
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class StaffSession(Base):
    """One login. Only a SHA-256 of the session code is kept. A person has at most one open session: a new login
    ends the old one. ended_reason says why a session stopped, so the old device can be told."""
    __tablename__ = "staff_sessions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    user_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # logout, new_login, deactivated (archived), password_reset
    ended_reason: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    device: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class LoginAttempt(Base):
    """Every login try, kept to lock a login name after repeated wrong passwords (counted in the database, so the
    limit holds on Vercel, where memory is not shared between requests)."""
    __tablename__ = "staff_login_attempts"
    __table_args__ = (Index("ix_staff_login_attempts_login_at", "login", "at"), Index("ix_staff_login_attempts_ip_at", "ip", "at"))

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    login: Mapped[str] = mapped_column(String(64), nullable=False)
    ip: Mapped[str] = mapped_column(String(64), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AuditLog(Base):
    """Who did what, and when: logins, staff changes and (later) every change to leads, sales and payments.
    detail is JSON text; it never holds a password or a session code."""
    __tablename__ = "crm_audit_log"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    entity: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    entity_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


STATUSES = ("new", "interested", "followup", "not_interested", "won", "lost")
TEMPERATURES = ("hot", "warm", "cold")


class Lead(Base):
    """A firm or person we sell to: a lead until it buys, a customer after (status won and sales). Fields match the
    owner's lead sheet; only a phone number (on a contact) is required. Each lead belongs to one person
    (assigned_to); website enquiries arrive unassigned, for an admin to assign."""
    __tablename__ = "crm_leads"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    firm: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    industry: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    sheet_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)       # the kind of list it came in on
    sheet: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)            # the list itself (import name)
    product: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)          # the requirement
    quantity_value: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)   # as staff wrote it
    price_quoted: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)     # from the sheet; new quotes are rows in crm_quotes
    other_products: Mapped[Optional[str]] = mapped_column(Text, nullable=True)          # other products needed, a note
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="new", index=True)
    temperature: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    lost_reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    lost_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    customer_type: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)     # retail or dealer
    gstin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    credit_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assigned_to: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    next_followup_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    last_contact_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_contact_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    no_answer_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)    # calls in a row with no answer
    given_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)       # when it last left the lead bank
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Contact(Base):
    """A person at a lead, with their phone. phone is the cleaned number (see phones.py) and is unique across every
    lead: the same number can never be a second lead."""
    __tablename__ = "crm_contacts"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    phone: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    phone_display: Mapped[str] = mapped_column(String(40), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Activity(Base):
    """One entry on a lead's timeline. kind: call, visit, whatsapp, meeting (logged by staff, with an outcome and a
    required remark), note, enquiry, import, quote, sale, payment, status. A call or visit can be started first
    (state pending: it waits in "To log") and logged after."""
    __tablename__ = "crm_activities"
    __table_args__ = (Index("ix_crm_activities_lead_at", "lead_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default="done")      # pending or done
    outcome: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    remark: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    lng: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    accuracy_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ref_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)            # the quote, sale or payment
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Quote(Base):
    """A staff calculator quote saved to a lead. The prices were worked out on the server when it was saved."""
    __tablename__ = "crm_quotes"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    tier: Mapped[str] = mapped_column(String(20), nullable=False)
    unit_price: Mapped[str] = mapped_column(String(40), nullable=False)               # as shown, e.g. ₹8.20 per roll
    quantity: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)   # goods, before GST and freight
    freight: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    request: Mapped[str] = mapped_column(Text, nullable=False)                          # JSON of the choices
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Sale(Base):
    """A sale closed, with its amount before GST and how much of it has been paid. payment_status: pending, part or
    received; due_on: when payment is due (sale date + the customer's credit days).
    approval: a sale logged by office or field staff is a request (pending) until an admin approves it; only
    approved sales count anywhere (sales, payments pending, reports, reorders). An admin's own sale is approved
    as it is saved. A rejected request stays on the lead's history with its reason."""
    __tablename__ = "crm_sales"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    closed_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    sale_on: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    products: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)           # the lead's source when sold
    quote_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("crm_quotes.id", ondelete="SET NULL"), nullable=True)
    received: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0"))
    payment_status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")
    due_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    followup_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)          # the after-sale follow-up asked for
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    approval: Mapped[str] = mapped_column(String(10), nullable=False, default="approved", index=True)
    decided_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Document(Base):
    """A quotation or proforma invoice made for a lead. data is everything printed on it (seller, customer, lines, tax,
    terms) as JSON, kept as it was that day, so the same PDF comes out later whatever changes since. The bank account is
    not kept here: it comes from the environment (documents.py).
    Numbers run 1, 2, 3 in each financial year (April to March), apart for each kind.
    approval: a proforma made by office or field staff is a request (pending), with no number and no PDF to send, until
    an admin approves it. Quotations, and what an admin makes, are approved as they are made."""
    __tablename__ = "crm_documents"
    __table_args__ = (UniqueConstraint("kind", "fy", "seq", name="uq_crm_documents_number"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)                       # quotation or proforma
    fy: Mapped[Optional[str]] = mapped_column(String(5), nullable=True)                 # 26-27; these three: once approved
    seq: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    number: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)            # QT/26-27/001
    approval: Mapped[str] = mapped_column(String(10), nullable=False, default="approved", index=True)
    decided_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    total: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)     # with GST; none: a rates-only quotation
    data: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Payment(Base):
    """Money received against a sale."""
    __tablename__ = "crm_payments"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    sale_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_sales.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    received_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Followup(Base):
    """Every follow-up date a lead was given, and what became of it: done (a call, visit, WhatsApp, meeting or sale
    was logged; on time if by the due day), moved (the date was changed or removed without one), or closed (the lead
    was lost or merged, or an approved sale set the after-sale one). The lead's next_followup_on is the one still open.
    kind: lead, or after_sale (the lead was already a customer)."""
    __tablename__ = "crm_followups"
    __table_args__ = (Index("ix_crm_followups_due", "due_on"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    set_on: Mapped[date] = mapped_column(Date, nullable=False)                         # Indian date it was set
    set_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    result: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)            # None while open
    closed_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)             # Indian date
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    closed_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    owner_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True, index=True)  # whose it was when closed
    moved_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)


class Option(Base):
    """The admins' editable lists: source, industry, product, remark (ready remarks) and lost_reason."""
    __tablename__ = "crm_options"
    __table_args__ = (Index("ix_crm_options_kind_value", "kind", "value", unique=True),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    value: Mapped[str] = mapped_column(String(100), nullable=False)
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


# tables that hold CRM data; Postgres gets row-level security switched on for each (main.py), so Supabase's
# public REST API cannot read them. The backend's own database login is not affected.
CRM_TABLES = [m.__tablename__ for m in (StaffUser, StaffSession, LoginAttempt, AuditLog, Lead, Contact, Activity, Quote,
                                         Sale, Payment, Followup, Option, Document)]
