"""CRM tables, step 1: staff logins, their sessions, login attempts and the audit log.

Times are UTC, stored without a time zone (as the rest of this database)."""
from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, Numeric, String, Text, UniqueConstraint, Uuid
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
    takes_enquiries: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)       # website enquiries go to these people in turn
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
    lost_reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)      # also why a lead is not interested
    lost_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    customer_type: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)     # retail or dealer
    gstin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    credit_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assigned_to: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_by: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    next_followup_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    followup_time: Mapped[Optional[str]] = mapped_column(String(5), nullable=True)      # "16:00" when they named a time (Indian time)
    rate_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)                # the day they were last given a rate
    shop_lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True)             # where the shop is: from the first visit
    shop_lng: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    shop_visit: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)        # that visit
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
    checked: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)            # a visit an admin looked at: ok or bad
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
    items: Mapped[Optional[str]] = mapped_column(Text, nullable=True)                   # JSON: what was ordered, each with its quantity, rate and quoted price
    quoted: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)           # the rate they had been told when it was sold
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
    # where the order is (orders.py); none on a sale from before orders were followed
    stage: Mapped[Optional[str]] = mapped_column(String(12), nullable=True, index=True)
    stage_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    stage_due: Mapped[Optional[date]] = mapped_column(Date, nullable=True)            # the next step must be done by this day
    stage_note: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    ship_by: Mapped[Optional[date]] = mapped_column(Date, nullable=True)              # the day promised to the customer
    transport: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    bilty_no: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    boxes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Sample(Base):
    """Samples given to a lead. state: sent (find out on due_on whether they came), arrived (ask on due_on how they
    printed), done (result: good or bad)."""
    __tablename__ = "crm_samples"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lead_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("crm_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="SET NULL"), nullable=True)
    what: Mapped[str] = mapped_column(String(200), nullable=False)
    how: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)             # courier and its number, or by hand
    rate: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)            # the rate told with them
    sent_on: Mapped[date] = mapped_column(Date, nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default="sent", index=True)
    due_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    arrived_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    result: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Notification(Base):
    """News for one person (a lead given, a sale to approve, the evening's summary). What is due is not kept here: it is
    worked out each time (limits.py), so it goes away by itself once done. key: the same news is told once."""
    __tablename__ = "crm_notifications"
    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_crm_notifications_key"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="CASCADE"), nullable=False, index=True)
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    body: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    link: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)            # the CRM screen, after the #
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class PushDevice(Base):
    """A phone or computer that asked for notifications: its address at the browser's own push service, and the keys that
    lock each message so only that browser can read it."""
    __tablename__ = "crm_push_devices"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("staff_users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint: Mapped[str] = mapped_column(String(1000), nullable=False, unique=True)
    p256dh: Mapped[str] = mapped_column(String(200), nullable=False)
    auth: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Backup(Base):
    """A copy of the CRM's data as a zip (backup.py). The last few are kept."""
    __tablename__ = "crm_backups"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    made_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    rows: Mapped[int] = mapped_column(Integer, nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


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
                                         Sale, Payment, Followup, Option, Document, Sample, Notification, PushDevice, Backup)]
