"""The tenant's door in v1: a chat with the owner's own WhatsApp, as a link and as a QR.

The greeting says who writes and from where, so the owner knows without asking. It carries no
token, balance, amount or id: anybody who sees it only learns what the tenant would say.
"""

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.channels.assisted import wa_me_url
from app.channels.whatsapp.templates import catalog, render
from app.models import Lease, Organization
from app.services.messaging import lease_params, owner_user, recipient_for_lease
from app.services.portal import qr_png_data_uri


class ContactPhoneMissingError(Exception):
    pass


@dataclass(frozen=True)
class ContactLink:
    url: str
    text: str
    qr_png: str


def default_phone(db: Session, org: Organization) -> str | None:
    owner = owner_user(db, org.id)
    return owner.whatsapp_phone if owner else None


def contact_phone(db: Session, org: Organization) -> str | None:
    """Where the tenants of this organization write: its own number, or the owner's."""
    return org.contact_phone or default_phone(db, org)


def contact_link(db: Session, lease: Lease) -> ContactLink:
    to = recipient_for_lease(db, lease)
    phone = contact_phone(db, to.org)
    if phone is None:
        raise ContactPhoneMissingError
    params = lease_params(db, to)
    text = render(
        catalog().phrases.greeting,
        {"nombre": params["nombre"], "apartamento": params["apartamento"].removesuffix(".")},
    )
    url = wa_me_url(phone, text)
    return ContactLink(url, text, qr_png_data_uri(url))
