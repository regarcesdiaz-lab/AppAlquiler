"""Enumerations stored as text columns with a CHECK constraint (not native PostgreSQL enums)."""

from enum import StrEnum

from app.domain.messaging_rules import MessageKind
from app.domain.property_types import PropertyType
from app.domain.rule_templates import LateFeeFrequency, LateFeeType, RuleTemplate

__all__ = [
    "AccountType",
    "ActorType",
    "AssistantTone",
    "AuthMethod",
    "ClientType",
    "ConsentMethod",
    "ContactType",
    "DevicePlatform",
    "DocumentType",
    "InboxItemStatus",
    "InboxItemType",
    "IssueStatus",
    "LateFeeFrequency",
    "LateFeeType",
    "LedgerEntryType",
    "MessageChannel",
    "MessageContentType",
    "MessageDirection",
    "MessageKind",
    "MessageStatus",
    "NoticeChannel",
    "PaymentMethod",
    "PaymentSource",
    "PaymentStatus",
    "PromiseCreator",
    "PromiseStatus",
    "PropertyType",
    "RuleTemplate",
    "UserRole",
]


class UserRole(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"


class DevicePlatform(StrEnum):
    IOS = "ios"
    ANDROID = "android"


class ClientType(StrEnum):
    """Which client signs in: the mobile app (bearer tokens) or the web panel (cookie)."""

    APP = "app"
    WEB = "web"


class AuthMethod(StrEnum):
    PASSWORD = "password"
    MAGIC_LINK = "magic_link"


class AccountType(StrEnum):
    SAVINGS = "savings"
    CHECKING = "checking"


class ConsentMethod(StrEnum):
    CONTRACT_CLAUSE = "contract_clause"
    WHATSAPP_REPLY = "whatsapp_reply"
    PORTAL = "portal"  # the tenant turned the notices back on from the portal
    OWNER_RECORDED = "owner_recorded"  # the tenant asked the owner to get them again


class LedgerEntryType(StrEnum):
    CHARGE = "charge"
    PAYMENT = "payment"
    LATE_FEE = "late_fee"
    ADJUSTMENT = "adjustment"


class PaymentStatus(StrEnum):
    REPORTED = "reported"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    VOIDED = "voided"  # recorded by mistake: a contrary movement cancels it in the ledger


class PaymentMethod(StrEnum):
    TRANSFER = "transfer"
    CASH = "cash"
    DEPOSIT = "deposit"
    OTHER = "other"


class PaymentSource(StrEnum):
    OWNER_RECORDED = "owner_recorded"  # "Registrar pago"
    # "¿Este mes ya está pagado?" when the tenant was added: nobody said when or how, so it has
    # no date and no method. Shown as "Pagado antes de usar la app".
    BEFORE_APP = "before_app"
    WHATSAPP_RECEIPT = "whatsapp_receipt"
    CARD_LINK = "card_link"
    OWNER_UPLOAD = "owner_upload"  # the tenant sent the receipt to the owner, who uploaded it


class PromiseStatus(StrEnum):
    ACTIVE = "active"
    KEPT = "kept"
    BROKEN = "broken"
    REPLACED = "replaced"  # the owner agreed another date


class PromiseCreator(StrEnum):
    TENANT = "tenant"
    OWNER = "owner"
    AGENT = "agent"


class AssistantTone(StrEnum):
    CORDIAL = "cordial"
    FORMAL = "formal"


class MessageChannel(StrEnum):
    WHATSAPP = "whatsapp"
    EMAIL = "email"
    PUSH = "push"
    ASSISTED = "assisted"  # prepared here, sent by the owner from their own WhatsApp
    PORTAL = "portal"  # written by the tenant on their portal page


class NoticeChannel(StrEnum):
    """How notices to tenants go out: from the central number, or by the owner's own hand."""

    AUTOMATIC = "automatic"
    ASSISTED = "assisted"


class MessageDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class MessageStatus(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"
    RECEIVED = "received"  # inbound messages only
    READY = "ready"  # assisted: waiting for the owner to send it
    EXPIRED = "expired"  # assisted: nobody sent it in time


class ContactType(StrEnum):
    """Who is on the other side of a message: a tenant (contact) or the owner (user)."""

    TENANT = "tenant"
    OWNER = "owner"


class MessageContentType(StrEnum):
    TEXT = "text"
    TEMPLATE = "template"  # approved WhatsApp template (business-initiated, any time)
    INTERACTIVE = "interactive"  # reply buttons or list (outbound), or a tap on them (inbound)
    IMAGE = "image"
    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"
    OTHER = "other"  # sticker, location, contacts, unsupported


class ActorType(StrEnum):
    SYSTEM = "system"
    AGENT = "agent"
    OWNER = "owner"
    TENANT = "tenant"


class IssueStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"


class DocumentType(StrEnum):
    LEASE_CONTRACT = "lease_contract"
    ID_CARD = "id_card"
    RECEIPT = "receipt"  # the transfer or deposit slip the tenant sent; never a payment by itself
    UNIT_CONDITION = "unit_condition"
    OTHER = "other"


class InboxItemType(StrEnum):
    PAYMENT_TO_CONFIRM = "payment_to_confirm"
    PAYMENT_UNMATCHED = "payment_unmatched"  # receipt to an unknown or inactive bank account
    PROMISE_TO_APPROVE = "promise_to_approve"
    PROMISE_BROKEN = "promise_broken"
    ISSUE_REPORTED = "issue_reported"
    TENANT_MESSAGE = "tenant_message"  # the assistant could not answer on its own
    CONSENT_REVOKED = "consent_revoked"
    NOTICE_READY = "notice_ready"  # an assisted notice the owner can send now
    RECEIPT_TO_REVIEW = "receipt_to_review"  # a receipt arrived and nobody has checked it
    OVERDUE_ESCALATION = "overdue_escalation"  # still unpaid after the rule set's escalation day


class InboxItemStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"
