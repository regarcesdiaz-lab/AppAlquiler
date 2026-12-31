"""'Enviar recordatorio ahora': the owner asks, the send validator decides (rule 4).

The text comes from the catalog (whatsapp_templates.toml) and always matches what the owner sees:
``reminder_template`` picks it from the visible state. That also holds for the rule set's
``reminder_sequence``: a step only says *when* to write; if that day falls within the grace days,
the notice is the gentle one.

Unlike the sequence, a manual reminder never waits for the next contact window: outside it, the
owner gets the reason and the next valid time.
"""

import datetime as dt
import uuid

from sqlalchemy.orm import Session

from app.channels.assisted import debt_text
from app.core.timezone import local_today
from app.domain.formatting import format_days, format_dop, format_long_date
from app.domain.ledger import ZERO, DebitKind
from app.domain.messaging_rules import BlockReason, MessageKind
from app.domain.rule_templates import LateFeeType
from app.domain.visible_status import VisibleState
from app.models import Lease, Message, Organization
from app.models.enums import ActorType
from app.services import messaging
from app.services.lease_state import LeaseState, load_lease_state
from app.services.messaging import SendBlockedError, lease_params, recipient_for_lease, send

REASON_TEXT = {
    BlockReason.NO_CONSENT: "no hay consentimiento vigente para escribirle",
    BlockReason.CONSENT_REVOKED: "el inquilino pidió no recibir avisos",
    BlockReason.SUNDAY: "hoy es domingo",
    BlockReason.HOLIDAY: "hoy es feriado",
    BlockReason.DAY_OFF: "hoy no es día de contacto en tus reglas",
    BlockReason.OUTSIDE_HOURS: "estamos fuera del horario de contacto",
    BlockReason.DAILY_LIMIT: "ya recibió el máximo de recordatorios de hoy",
    BlockReason.WEEKLY_LIMIT: "ya recibió el máximo de recordatorios de esta semana",
    BlockReason.ACTIVE_PROMISE: "tiene una fecha de pago acordada",
    BlockReason.PENDING_PAYMENT: "envió un comprobante que falta confirmar",
    BlockReason.RECEIPT_TO_REVIEW: "envió un comprobante que falta revisar",
}


class NothingToRemindError(Exception):
    pass


class ReminderBlockedError(Exception):
    def __init__(
        self,
        reasons: tuple[BlockReason, ...],
        next_contact_time: dt.datetime | None,
        tenant_name: str = "",
    ) -> None:
        super().__init__(", ".join(reasons))
        self.reasons = reasons
        self.next_contact_time = next_contact_time
        self.tenant_name = tenant_name

    def message(self) -> str:
        if BlockReason.PENDING_PAYMENT in self.reasons:
            # The one block the owner fixes right away: say what to do.
            return (
                f"{self.tenant_name} envió un comprobante. "
                "Confírmalo o recházalo antes de enviarle un recordatorio."
            )
        if BlockReason.RECEIPT_TO_REVIEW in self.reasons:
            return (
                f"{self.tenant_name} envió un comprobante. "
                "Revísalo antes de enviarle un recordatorio."
            )
        reasons = ", ".join(REASON_TEXT[r] for r in self.reasons)
        return f"No podemos enviar el recordatorio ahora: {reasons}."


def _charges_late_fee(state: LeaseState) -> bool:
    """Both the contract and the rules must say so: a notice never announces another thing."""
    rules = state.rules
    return (
        state.lease.late_fee_agreed
        and rules.late_fee_type != LateFeeType.NONE
        and rules.late_fee_value > 0
    )


def reminder_template(state: LeaseState, unit: str) -> tuple[str, dict[str, str]]:
    """Which notice fits the lease today, and its own variables. ``unit``: "Apto 302"."""
    total = format_dop(state.status.amount_due)
    # Overdue for the owner: the firm notice. Never before the grace days are over.
    if state.visible.state == VisibleState.OVERDUE:
        return "aviso_firme", {"dias": format_days(state.visible.days_late), "monto": total}
    promise = state.active_promise
    if promise is not None and promise.promised_date >= state.today:
        # The rules only allow it on the agreed day. It is about everything owed.
        return "aviso_fecha_acordada", {"monto": total}

    # Still on time: only what is due on the oldest date, not the months that come after.
    due = state.next_due_on() or state.today
    debits = [d for d in state.allocation.open_debits() if d.debit.due_on == due]
    amount = sum((d.outstanding for d in debits), ZERO)
    partial = any(d.paid > 0 for d in debits)
    rent = all(d.debit.kind == DebitKind.RENT for d in debits)
    params = {
        "monto": format_dop(amount),
        "deuda": debt_text(unit, amount, partial=partial, rent=rent),
        "fecha": format_long_date(due),
    }
    if due > state.today:
        return "aviso_amable", params
    if due == state.today:
        return "aviso_dia_pago", params
    if not _charges_late_fee(state):
        return "aviso_gracia", params
    last_day = due + dt.timedelta(days=state.grace_days)
    return "aviso_gracia_mora", params | {"hasta": format_long_date(last_day)}


def send_reminder_now(db: Session, lease: Lease, org: Organization, user_id: uuid.UUID) -> Message:
    today = local_today(org.timezone)
    state = load_lease_state(db, lease, today, org.timezone)
    if state.status.amount_due <= 0:
        raise NothingToRemindError
    to = recipient_for_lease(db, lease)
    if state.has_reported_payment:
        # A receipt waits for the owner's decision: reminding the tenant now would be unfair.
        raise ReminderBlockedError((BlockReason.PENDING_PAYMENT,), None, to.tenant_name)
    shared = lease_params(db, to)
    template, own_params = reminder_template(state, shared["unidad"])
    due = state.next_due_on()
    try:
        return send(
            db,
            to,
            MessageKind.COLLECTION_REMINDER,
            template=template,
            params=shared | own_params,
            actor=ActorType.OWNER,
            user_id=user_id,
            wait_for_window=False,
            details={"due_on": due.isoformat()} if due else None,
        )
    except SendBlockedError as blocked:
        raise ReminderBlockedError(
            blocked.reasons, blocked.next_contact_time, to.tenant_name
        ) from None


def refresh_ready_reminder(db: Session, lease: Lease, org: Organization, reason: str) -> None:
    """The balance changed: a reminder waiting for the owner must not carry the old number.

    It is cancelled when what it asked for is paid: nothing is owed, or what is left is a later
    charge that hasn't come due. Otherwise it stays in the list with today's amount.
    """
    notices = messaging.ready_reminders(db, lease)
    if not notices:
        return
    state = load_lease_state(db, lease, local_today(org.timezone), org.timezone)
    due = state.next_due_on()
    to = recipient_for_lease(db, lease)
    shared = lease_params(db, to)
    for message in notices:
        asked_for = message.payload.get("due_on")
        later = due is not None and due >= state.today and due.isoformat() != asked_for
        if due is None or later:
            messaging.cancel_notice(db, message, lease, reason)
            continue
        template, own_params = reminder_template(state, shared["unidad"])
        messaging.rewrite_notice(db, message, to, template, shared | own_params, reason)
