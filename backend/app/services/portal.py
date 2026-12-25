"""The tenant's personal link: created, derived, opened, replaced and revoked here.

The token is a key to one lease, so it is never stored anywhere: not in ``portal_links`` (only
its SHA-256 and a random nonce), not in messages, events or job payloads. It is derived every
time it is needed:

    token = base64url(HMAC-SHA256(PORTAL_LINK_KEY, link id + nonce))      256 bits, 43 characters

A copy of the database opens nothing without PORTAL_LINK_KEY, and changing that key kills every
link at once (``resolve`` derives the token again with the current key). ``ensure_link`` then
makes a new one the next time a notice or the QR needs it.
"""

import base64
import datetime as dt
import hashlib
import hmac
import io
import re
import secrets
import uuid
from dataclasses import dataclass

import segno
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.channels.whatsapp.templates import portal_base_url
from app.core.config import get_settings
from app.core.security import hash_token
from app.core.timezone import business_zone, utc_now
from app.models import Lease, Organization, PortalLink, Tenant
from app.models.enums import ActorType
from app.services.timeline import record_event

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
QR_SCALE = 8


@dataclass(frozen=True)
class OpenLink:
    link: PortalLink
    lease: Lease
    org: Organization


def _derive(link_id: uuid.UUID, nonce: str) -> str:
    digest = hmac.new(
        get_settings().portal_key.encode(), f"portal:{link_id}:{nonce}".encode(), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _active_link(db: Session, lease: Lease) -> PortalLink | None:
    return db.scalar(
        select(PortalLink).where(
            PortalLink.organization_id == lease.organization_id,
            PortalLink.lease_id == lease.id,
            PortalLink.revoked_at.is_(None),
        )
    )


def _works(link: PortalLink) -> bool:
    """False when PORTAL_LINK_KEY changed after the link was made."""
    return hmac.compare_digest(hash_token(_derive(link.id, link.nonce)), link.token_hash)


def token_for(link: PortalLink) -> str:
    return _derive(link.id, link.nonce)


def url_for(link: PortalLink) -> str:
    return f"{portal_base_url()}{token_for(link)}"


def _create(db: Session, lease: Lease, actor: ActorType, user_id: uuid.UUID | None) -> PortalLink:
    link_id, nonce = uuid.uuid4(), secrets.token_urlsafe(32)
    # Two requests at once (a notice and the QR): the second one uses the first one's link.
    created = db.execute(
        pg_insert(PortalLink)
        .values(
            id=link_id,
            organization_id=lease.organization_id,
            lease_id=lease.id,
            nonce=nonce,
            token_hash=hash_token(_derive(link_id, nonce)),
        )
        .on_conflict_do_nothing()
        .returning(PortalLink.id)
    ).scalar()
    link = _active_link(db, lease)
    assert link is not None
    if created is not None:
        record_event(
            db,
            lease.organization_id,
            "portal.link_created",
            lease=lease,
            actor=actor,
            user_id=user_id,
            portal_link_id=link.id,
        )
    return link


def ensure_link(
    db: Session,
    lease: Lease,
    actor: ActorType = ActorType.SYSTEM,
    user_id: uuid.UUID | None = None,
) -> PortalLink:
    """The lease's working link, made now if there is none. Only for active leases."""
    if not get_settings().PORTAL_ENABLED:
        raise RuntimeError("The portal is off (PORTAL_ENABLED): no links are made")
    if not lease.is_active:
        raise ValueError("An ended lease has no portal link")
    link = _active_link(db, lease)
    if link is not None and _works(link):
        return link
    if link is not None:
        revoke(db, lease, "key_changed")
    return _create(db, lease, actor, user_id)


def revoke(
    db: Session,
    lease: Lease,
    reason: str,
    actor: ActorType = ActorType.SYSTEM,
    user_id: uuid.UUID | None = None,
) -> bool:
    link = _active_link(db, lease)
    if link is None:
        return False
    link.revoked_at = utc_now()
    db.flush()
    record_event(
        db,
        lease.organization_id,
        "portal.link_revoked",
        lease=lease,
        actor=actor,
        user_id=user_id,
        portal_link_id=link.id,
        reason=reason,
    )
    return True


def regenerate(
    db: Session,
    lease: Lease,
    reason: str,
    actor: ActorType = ActorType.OWNER,
    user_id: uuid.UUID | None = None,
) -> PortalLink:
    """A new link; the previous one stops working right away."""
    revoke(db, lease, reason, actor, user_id)
    return ensure_link(db, lease, actor, user_id)


def phone_changed(db: Session, tenant: Tenant, user_id: uuid.UUID) -> None:
    """The old link may be in someone else's WhatsApp: it stops working and a new one is made."""
    for lease in db.scalars(
        select(Lease).where(
            Lease.organization_id == tenant.organization_id,
            Lease.tenant_id == tenant.id,
            Lease.is_active,
        )
    ).all():
        if _active_link(db, lease) is None:
            continue
        if get_settings().PORTAL_ENABLED:
            regenerate(db, lease, "phone_changed", ActorType.OWNER, user_id)
        else:
            revoke(db, lease, "phone_changed", ActorType.OWNER, user_id)


def resolve(db: Session, token: str | None) -> OpenLink | None:
    """The lease a token opens, or None for any reason (the caller always answers the same)."""
    if not token or not TOKEN_RE.fullmatch(token):
        return None
    link = db.scalar(
        select(PortalLink).where(
            PortalLink.token_hash == hash_token(token), PortalLink.revoked_at.is_(None)
        )
    )
    if link is None or not hmac.compare_digest(_derive(link.id, link.nonce), token):
        return None
    lease = db.scalar(
        select(Lease).where(
            Lease.id == link.lease_id,
            Lease.organization_id == link.organization_id,
            Lease.is_active,
        )
    )
    org = db.get(Organization, link.organization_id)
    if lease is None or org is None:
        return None
    return OpenLink(link, lease, org)


def record_opened(db: Session, opened: OpenLink, now: dt.datetime | None = None) -> None:
    """ "El inquilino abrió su cuenta": in the timeline at most once per local day."""
    now = now or utc_now()
    zone = business_zone(opened.org.timezone)
    last = opened.link.last_opened_at
    opened.link.last_opened_at = now
    db.flush()
    if last is None or last.astimezone(zone).date() != now.astimezone(zone).date():
        record_event(
            db,
            opened.org.id,
            "portal.opened",
            lease=opened.lease,
            actor=ActorType.TENANT,
            portal_link_id=opened.link.id,
        )


def qr_png_data_uri(url: str) -> str:
    buffer = io.BytesIO()
    segno.make(url, error="m", micro=False).save(buffer, kind="png", scale=QR_SCALE, border=4)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
