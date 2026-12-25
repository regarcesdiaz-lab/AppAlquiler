"""Ajustes: the default rule set, the tone of the messages, the contact phone and bank accounts
(also used by onboarding).

The accounts and the phone go out in every notice, so changing them asks for the password again
(``require_recent_auth``): somebody with the owner's unlocked phone could redirect the rents."""

import uuid
from typing import Any

from fastapi import APIRouter, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import (
    CurrentAuth,
    DbSession,
    get_owned,
    is_first_run,
    require_recent_auth,
)
from app.api.errors import COMMON_RESPONSES, ErrorResponse, conflict, not_found
from app.core.config import get_settings
from app.domain.rule_templates import PRESETS, RuleTemplate
from app.models import AssistantProfile, BankAccount, Organization, RuleSet
from app.models.enums import NoticeChannel
from app.schemas.common import SensitiveIn
from app.schemas.settings import (
    AssistantIn,
    AssistantOut,
    BankAccountIn,
    BankAccountOut,
    BankAccountUpdate,
    ContactSettingsIn,
    ContactSettingsOut,
    NoticeSettingsIn,
    NoticeSettingsOut,
    RuleSetOut,
    RuleSetUpdate,
    RuleSetValues,
)
from app.services.contact_link import contact_phone, default_phone
from app.services.messaging import DEFAULT_ASSISTANT_NAME, notice_channel
from app.services.timeline import record_event

router = APIRouter(prefix="/settings", tags=["settings"], responses=COMMON_RESPONSES)

TEMPLATE_NAMES = {
    RuleTemplate.FLEXIBLE: "Flexible",
    RuleTemplate.STANDARD: "Estándar",
    RuleTemplate.STRICT: "Estricta",
}
RULE_FIELDS = tuple(RuleSetValues.model_fields)


def _preset_values(template: RuleTemplate) -> dict[str, Any]:
    preset = PRESETS[template]
    return {
        "name": TEMPLATE_NAMES[template],
        "template": template,
        "grace_days": preset.grace_days,
        "late_fee_type": preset.late_fee_type,
        "late_fee_value": preset.late_fee_value,
        "late_fee_frequency": preset.late_fee_frequency,
        "late_fee_cap_percent": preset.late_fee_cap_percent,
        "escalation_days": preset.escalation_days,
        "max_reminders_per_day": preset.max_reminders_per_day,
        "max_reminders_per_week": preset.max_reminders_per_week,
        "max_extension_days": preset.max_extension_days,
        "max_extensions_per_year": preset.max_extensions_per_year,
        "contact_start": preset.contact_start,
        "contact_end": preset.contact_end,
        "contact_days": list(preset.contact_days),
        "reminder_sequence": preset.reminder_sequence_json(),
    }


def _default_rule_set(db: DbSession, org_id: uuid.UUID) -> RuleSet | None:
    return db.scalar(select(RuleSet).where(RuleSet.organization_id == org_id, RuleSet.is_default))


def _rule_set_out(rule_set: RuleSet) -> RuleSetOut:
    return RuleSetOut.model_validate(
        {f: getattr(rule_set, f) for f in RULE_FIELDS}
        | {"id": rule_set.id, "is_default": rule_set.is_default}
    )


@router.get(
    "/rule-set",
    response_model=RuleSetOut,
    operation_id="getRuleSet",
    responses={404: {"model": ErrorResponse, "description": "Not configured yet"}},
)
def get_rule_set(auth: CurrentAuth, db: DbSession) -> RuleSetOut:
    rule_set = _default_rule_set(db, auth.org_id)
    if rule_set is None:
        raise not_found("Todavía no has elegido tus reglas de cobro.")
    return _rule_set_out(rule_set)


@router.put("/rule-set", response_model=RuleSetOut, operation_id="updateRuleSet")
def update_rule_set(data: RuleSetUpdate, auth: CurrentAuth, db: DbSession) -> RuleSetOut:
    rule_set = _default_rule_set(db, auth.org_id)
    if data.template is not None:
        values = _preset_values(data.template)
    elif rule_set is not None:
        values = {f: getattr(rule_set, f) for f in RULE_FIELDS}
    else:
        values = _preset_values(RuleTemplate.STANDARD)
    overrides = data.model_dump(exclude_unset=True, exclude={"template"})
    values.update(overrides)
    try:
        checked = RuleSetValues.model_validate(values)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from None

    stored = checked.model_dump(mode="python")
    stored["reminder_sequence"] = [s.model_dump() for s in checked.reminder_sequence]
    if rule_set is None:
        rule_set = RuleSet(organization_id=auth.org_id, is_default=True, **stored)
        db.add(rule_set)
    else:
        for field, value in stored.items():
            setattr(rule_set, field, value)
    db.flush()
    record_event(
        db,
        auth.org_id,
        "rules.updated",
        user_id=auth.user.id,
        template=checked.template.value,
        fields=sorted(overrides) if data.template is None else ["template", *sorted(overrides)],
    )
    db.commit()
    return _rule_set_out(rule_set)


@router.get("/assistant", response_model=AssistantOut, operation_id="getAssistant")
def get_assistant(auth: CurrentAuth, db: DbSession) -> AssistantOut:
    profile = db.scalar(
        select(AssistantProfile).where(AssistantProfile.organization_id == auth.org_id)
    )
    if profile is None:
        raise not_found("Todavía no has configurado tu asistente.")
    return AssistantOut.model_validate(profile)


@router.put("/assistant", response_model=AssistantOut, operation_id="updateAssistant")
def update_assistant(data: AssistantIn, auth: CurrentAuth, db: DbSession) -> AssistantOut:
    profile = db.scalar(
        select(AssistantProfile).where(AssistantProfile.organization_id == auth.org_id)
    )
    if profile is None:
        profile = AssistantProfile(
            organization_id=auth.org_id,
            display_name=data.display_name or DEFAULT_ASSISTANT_NAME,
            tone=data.tone,
        )
        db.add(profile)
    else:
        profile.display_name = data.display_name or profile.display_name
        profile.tone = data.tone
    db.flush()
    record_event(
        db,
        auth.org_id,
        "assistant.updated",
        user_id=auth.user.id,
        display_name=profile.display_name,
        tone=data.tone.value,
    )
    db.commit()
    return AssistantOut.model_validate(profile)


@router.get("/bank-accounts", response_model=list[BankAccountOut], operation_id="listBankAccounts")
def list_bank_accounts(
    auth: CurrentAuth, db: DbSession, include_inactive: bool = False
) -> list[BankAccountOut]:
    stmt = select(BankAccount).where(BankAccount.organization_id == auth.org_id)
    if not include_inactive:
        stmt = stmt.where(BankAccount.is_active)
    rows = db.scalars(stmt.order_by(BankAccount.created_at, BankAccount.id)).all()
    return [BankAccountOut.model_validate(r) for r in rows]


def _bank_conflict() -> Exception:
    return conflict("bank_account_exists", "Ya tienes esa cuenta registrada en ese banco.")


@router.post(
    "/bank-accounts",
    response_model=BankAccountOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createBankAccount",
    responses={403: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def create_bank_account(data: BankAccountIn, auth: CurrentAuth, db: DbSession) -> BankAccountOut:
    # Counting the deleted ones: deleting an account must not open this door again.
    any_account = select(BankAccount.id).where(BankAccount.organization_id == auth.org_id)
    if not is_first_run(db, auth.org_id) or db.scalar(any_account.limit(1)) is not None:
        require_recent_auth(auth, data.current_password)
    account = BankAccount(
        organization_id=auth.org_id, **data.model_dump(exclude={"current_password"})
    )
    db.add(account)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise _bank_conflict() from None
    record_event(
        db,
        auth.org_id,
        "bank_account.created",
        user_id=auth.user.id,
        bank_account_id=account.id,
        bank_name=account.bank_name,
    )
    db.commit()
    return BankAccountOut.model_validate(account)


@router.patch(
    "/bank-accounts/{bank_account_id}",
    response_model=BankAccountOut,
    operation_id="updateBankAccount",
    responses={403: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def update_bank_account(
    bank_account_id: uuid.UUID, data: BankAccountUpdate, auth: CurrentAuth, db: DbSession
) -> BankAccountOut:
    account = get_owned(db, BankAccount, bank_account_id, auth.org_id)
    require_recent_auth(auth, data.current_password)
    changes = data.model_dump(exclude_unset=True, exclude={"current_password"})
    for field, value in changes.items():
        if value is None and field != "alias":
            continue
        setattr(account, field, value)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise _bank_conflict() from None
    record_event(
        db,
        auth.org_id,
        "bank_account.updated",
        user_id=auth.user.id,
        bank_account_id=account.id,
        fields=sorted(changes),
    )
    db.commit()
    return BankAccountOut.model_validate(account)


@router.delete(
    "/bank-accounts/{bank_account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="deleteBankAccount",
    responses={403: {"model": ErrorResponse}},
)
def delete_bank_account(
    bank_account_id: uuid.UUID,
    auth: CurrentAuth,
    db: DbSession,
    data: SensitiveIn | None = None,
) -> Response:
    """Deactivates the account: payments may still point at it."""
    account = get_owned(db, BankAccount, bank_account_id, auth.org_id)
    require_recent_auth(auth, data.current_password if data else None)
    account.is_active = False
    record_event(
        db,
        auth.org_id,
        "bank_account.deactivated",
        user_id=auth.user.id,
        bank_account_id=account.id,
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _contact_out(db: DbSession, org: Organization) -> ContactSettingsOut:
    return ContactSettingsOut(
        contact_phone=org.contact_phone,
        owner_phone=default_phone(db, org),
        effective_phone=contact_phone(db, org),
    )


@router.get("/contact", response_model=ContactSettingsOut, operation_id="getContactSettings")
def get_contact_settings(auth: CurrentAuth, db: DbSession) -> ContactSettingsOut:
    """The WhatsApp where the tenants write to the owner."""
    org = db.get(Organization, auth.org_id)
    assert org is not None
    return _contact_out(db, org)


@router.put(
    "/contact",
    response_model=ContactSettingsOut,
    operation_id="updateContactSettings",
    responses={403: {"model": ErrorResponse}},
)
def update_contact_settings(
    data: ContactSettingsIn, auth: CurrentAuth, db: DbSession
) -> ContactSettingsOut:
    org = db.get(Organization, auth.org_id)
    assert org is not None
    if org.contact_phone != data.contact_phone:
        if contact_phone(db, org) is not None or not is_first_run(db, org.id):
            require_recent_auth(auth, data.current_password)
        org.contact_phone = data.contact_phone
        # The numbers stay out of the timeline: only that it changed, and when.
        record_event(db, org.id, "settings.contact_phone_changed", user_id=auth.user.id)
    db.commit()
    return _contact_out(db, org)


def _notices_out(org: Organization) -> NoticeSettingsOut:
    return NoticeSettingsOut(
        channel=notice_channel(org),
        automatic_available=get_settings().automatic_notices_available,
    )


@router.get("/notices", response_model=NoticeSettingsOut, operation_id="getNoticeSettings")
def get_notice_settings(auth: CurrentAuth, db: DbSession) -> NoticeSettingsOut:
    org = db.get(Organization, auth.org_id)
    assert org is not None
    return _notices_out(org)


@router.put(
    "/notices",
    response_model=NoticeSettingsOut,
    operation_id="updateNoticeSettings",
    responses={409: {"model": ErrorResponse}},
)
def update_notice_settings(
    data: NoticeSettingsIn, auth: CurrentAuth, db: DbSession
) -> NoticeSettingsOut:
    """Notices already prepared stay as they are; the next ones use the new channel."""
    org = db.get(Organization, auth.org_id)
    assert org is not None
    if data.channel == NoticeChannel.AUTOMATIC and not get_settings().automatic_notices_available:
        raise conflict(
            "automatic_not_available",
            "El envío automático todavía no está disponible. "
            "Por ahora envías los avisos desde tu WhatsApp.",
        )
    if org.notice_channel != data.channel:
        record_event(
            db,
            org.id,
            "settings.notice_channel_changed",
            user_id=auth.user.id,
            before=org.notice_channel.value,
            after=data.channel.value,
        )
        org.notice_channel = data.channel
    db.commit()
    return _notices_out(org)
