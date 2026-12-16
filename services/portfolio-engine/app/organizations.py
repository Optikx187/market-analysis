"""Organization membership and deny-by-default role authorization."""

import datetime
import hashlib
import re
import secrets
import uuid
from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import DEFAULT_USER_KEY, current_user_key
from app.financial import POSTGRESQL_STORAGE
from app.models import (
    Organization,
    OrganizationAccessAudit,
    OrganizationInvitation,
    OrganizationMembership,
    User,
    _utc_now,
)

OWNER = "owner"
ADMIN = "admin"
OPERATOR = "operator"
ANALYST = "analyst"
VIEWER = "viewer"
ROLES = (OWNER, ADMIN, OPERATOR, ANALYST, VIEWER)
INVITABLE_ROLES = (ADMIN, OPERATOR, ANALYST, VIEWER)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    OWNER: frozenset({
        "organization.read",
        "organization.update",
        "members.read",
        "members.invite",
        "members.update",
        "members.remove",
        "audit.read",
        "operations.execute",
        "analysis.run",
        "watchlist.read",
        "watchlist.write",
        "price_alerts.read",
        "price_alerts.write",
        "notifications.read",
        "notifications.write",
    }),
    ADMIN: frozenset({
        "organization.read",
        "organization.update",
        "members.read",
        "members.invite",
        "members.update",
        "members.remove",
        "audit.read",
        "operations.execute",
        "analysis.run",
        "watchlist.read",
        "watchlist.write",
        "price_alerts.read",
        "price_alerts.write",
        "notifications.read",
        "notifications.write",
    }),
    OPERATOR: frozenset({
        "organization.read",
        "members.read",
        "operations.execute",
        "analysis.run",
        "watchlist.read",
        "watchlist.write",
        "price_alerts.read",
        "price_alerts.write",
        "notifications.read",
        "notifications.write",
    }),
    ANALYST: frozenset({
        "organization.read",
        "members.read",
        "analysis.run",
        "watchlist.read",
        "watchlist.write",
        "price_alerts.read",
        "price_alerts.write",
        "notifications.read",
        "notifications.write",
    }),
    VIEWER: frozenset({
        "organization.read",
        "members.read",
        "watchlist.read",
        "price_alerts.read",
        "notifications.read",
    }),
}


def parse_organization_id(value: object):
    try:
        parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise HTTPException(404, "Organization not found") from exc
    return parsed if POSTGRESQL_STORAGE else str(parsed)


def _user_id(user_key: str):
    try:
        return uuid.UUID(user_key) if POSTGRESQL_STORAGE else int(user_key)
    except (TypeError, ValueError) as exc:
        raise HTTPException(403, "A registered account is required") from exc


def _slug(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if not normalized:
        normalized = "organization"
    suffix = secrets.token_hex(4)
    prefix = normalized[: 100 - len(suffix) - 1]
    return f"{prefix}-{suffix}"


def _organization_name(
    *,
    username: str,
    display_name: str,
    requested_name: str | None,
) -> str:
    if requested_name is not None:
        return requested_name.strip()[:200]
    suffix = " workspace"
    label = display_name.strip() or username
    return f"{label[: 200 - len(suffix)]}{suffix}"


async def create_owned_organization(
    db: AsyncSession,
    *,
    user_key: str,
    username: str,
    display_name: str,
    organization_name: str | None = None,
) -> Organization:
    name = _organization_name(
        username=username,
        display_name=display_name,
        requested_name=organization_name,
    )
    organization = Organization(
        slug=_slug(name if organization_name is not None else username),
        name=name,
        created_by_user_key=user_key,
    )
    db.add(organization)
    await db.flush()
    db.add(OrganizationMembership(
        organization_id=organization.id,
        user_key=user_key,
        username=username,
        role=OWNER,
        is_active=True,
    ))
    return organization


async def lock_organization(
    db: AsyncSession,
    *,
    organization_id,
) -> Organization:
    organization = (
        await db.execute(
            select(Organization)
            .where(
                Organization.id == organization_id,
                Organization.is_active.is_(True),
            )
            .with_for_update()
        )
    ).scalars().first()
    if organization is None:
        raise HTTPException(404, "Organization not found")
    return organization


async def revoke_pending_invitations(
    db: AsyncSession,
    *,
    organization_id,
    invitee_username: str,
    exclude_invitation_id=None,
    protected_roles: Iterable[str] = (),
) -> None:
    conditions = [
        OrganizationInvitation.organization_id == organization_id,
        OrganizationInvitation.invitee_username == invitee_username,
        OrganizationInvitation.accepted_at.is_(None),
        OrganizationInvitation.revoked_at.is_(None),
    ]
    if exclude_invitation_id is not None:
        conditions.append(OrganizationInvitation.id != exclude_invitation_id)
    protected = tuple(protected_roles)
    if protected:
        conditions.append(OrganizationInvitation.role.not_in(protected))
    await db.execute(
        update(OrganizationInvitation)
        .where(*conditions)
        .values(revoked_at=_utc_now())
    )


async def record_access(
    db: AsyncSession,
    *,
    organization_id,
    action: str,
    outcome: str,
    required_roles: Iterable[str] = (),
    detail: str = "",
) -> None:
    db.add(OrganizationAccessAudit(
        organization_id=organization_id,
        actor_user_key=current_user_key() or DEFAULT_USER_KEY,
        action=action,
        outcome=outcome,
        required_roles=",".join(sorted(required_roles)),
        detail=detail[:1000],
    ))
    await db.flush()


async def require_permission(
    db: AsyncSession,
    *,
    organization_id,
    permission: str,
) -> OrganizationMembership:
    user_key = current_user_key() or DEFAULT_USER_KEY
    result = await db.execute(
        select(OrganizationMembership)
        .join(
            Organization,
            Organization.id == OrganizationMembership.organization_id,
        )
        .where(
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.user_key == user_key,
            OrganizationMembership.is_active.is_(True),
            Organization.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    membership = result.scalars().first()
    role = membership.role if membership else None
    if membership is None or permission not in ROLE_PERMISSIONS.get(role, frozenset()):
        required_roles = [
            candidate
            for candidate, permissions in ROLE_PERMISSIONS.items()
            if permission in permissions
        ]
        await record_access(
            db,
            organization_id=organization_id,
            action=permission,
            outcome="denied",
            required_roles=required_roles,
            detail="No active membership with the required role",
        )
        await db.commit()
        raise HTTPException(403, "Organization access denied")
    return membership


async def list_organizations(db: AsyncSession) -> list[dict[str, object]]:
    user_key = current_user_key() or DEFAULT_USER_KEY
    result = await db.execute(
        select(Organization, OrganizationMembership)
        .join(
            OrganizationMembership,
            OrganizationMembership.organization_id == Organization.id,
        )
        .where(
            OrganizationMembership.user_key == user_key,
            OrganizationMembership.is_active.is_(True),
            Organization.is_active.is_(True),
        )
        .order_by(Organization.name, Organization.id)
    )
    return [
        organization_dict(organization, membership.role)
        for organization, membership in result.all()
    ]


def organization_dict(
    organization: Organization,
    role: str,
) -> dict[str, object]:
    return {
        "id": str(organization.id),
        "slug": organization.slug,
        "name": organization.name,
        "role": role,
        "permissions": sorted(ROLE_PERMISSIONS.get(role, frozenset())),
        "created_at": organization.created_at,
    }


def membership_dict(
    membership: OrganizationMembership,
) -> dict[str, object]:
    return {
        "id": str(membership.id),
        "organization_id": str(membership.organization_id),
        "user_key": membership.user_key,
        "username": membership.username,
        "role": membership.role,
        "is_active": membership.is_active,
        "joined_at": membership.joined_at,
    }


async def create_invitation(
    db: AsyncSession,
    *,
    organization_id,
    invitee_username: str,
    role: str,
) -> tuple[OrganizationInvitation, str]:
    actor = await require_permission(
        db,
        organization_id=organization_id,
        permission="members.invite",
    )
    await lock_organization(db, organization_id=organization_id)
    actor = await require_permission(
        db,
        organization_id=organization_id,
        permission="members.invite",
    )
    if role not in INVITABLE_ROLES:
        raise HTTPException(422, "Invitation role is not permitted")
    if actor.role == ADMIN and role == ADMIN:
        raise HTTPException(403, "Only an owner can invite an administrator")

    user = (
        await db.execute(
            select(User).where(
                User.username == invitee_username,
                User.is_active.is_(True),
            )
        )
    ).scalars().first()
    if user is None:
        raise HTTPException(404, "Active registered user not found")
    user_key = str(user.id)
    existing = (
        await db.execute(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_key == user_key,
                OrganizationMembership.is_active.is_(True),
            )
        )
    ).scalars().first()
    if existing is not None:
        raise HTTPException(409, "User is already an active member")

    now = _utc_now()
    if actor.role != OWNER:
        protected_invitation = (
            await db.execute(
                select(OrganizationInvitation.id).where(
                    OrganizationInvitation.organization_id == organization_id,
                    OrganizationInvitation.invitee_username == invitee_username,
                    OrganizationInvitation.role == ADMIN,
                    OrganizationInvitation.accepted_at.is_(None),
                    OrganizationInvitation.revoked_at.is_(None),
                    OrganizationInvitation.expires_at > now,
                )
            )
        ).scalar_one_or_none()
        if protected_invitation is not None:
            raise HTTPException(
                403,
                "Only an owner can replace an administrator invitation",
            )
    await revoke_pending_invitations(
        db,
        organization_id=organization_id,
        invitee_username=invitee_username,
        protected_roles=(ADMIN,) if actor.role != OWNER else (),
    )
    token = secrets.token_urlsafe(32)
    invitation = OrganizationInvitation(
        organization_id=organization_id,
        invitee_username=invitee_username,
        role=role,
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        invited_by_user_key=current_user_key() or DEFAULT_USER_KEY,
        expires_at=now + datetime.timedelta(days=7),
    )
    db.add(invitation)
    await db.commit()
    await db.refresh(invitation)
    return invitation, token


async def accept_invitation(
    db: AsyncSession,
    *,
    token: str,
) -> OrganizationMembership:
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    invitation = (
        await db.execute(
            select(OrganizationInvitation).where(
                OrganizationInvitation.token_hash == token_hash,
            )
        )
    ).scalars().first()
    now = _utc_now()
    if (
        invitation is None
        or invitation.revoked_at is not None
        or invitation.accepted_at is not None
        or invitation.expires_at <= now
    ):
        raise HTTPException(404, "Invitation is invalid or expired")

    user_key = current_user_key() or DEFAULT_USER_KEY
    user = await db.get(User, _user_id(user_key))
    if user is None or user.username != invitation.invitee_username:
        raise HTTPException(403, "Invitation belongs to another account")

    await lock_organization(
        db,
        organization_id=invitation.organization_id,
    )
    now = _utc_now()
    claim = await db.execute(
        update(OrganizationInvitation)
        .where(
            OrganizationInvitation.id == invitation.id,
            OrganizationInvitation.accepted_at.is_(None),
            OrganizationInvitation.revoked_at.is_(None),
            OrganizationInvitation.expires_at > now,
        )
        .values(accepted_at=now)
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount != 1:
        await db.rollback()
        raise HTTPException(404, "Invitation is invalid or expired")
    invitation.accepted_at = now

    membership = (
        await db.execute(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == invitation.organization_id,
                OrganizationMembership.user_key == user_key,
            )
        )
    ).scalars().first()
    if membership is None:
        membership = OrganizationMembership(
            organization_id=invitation.organization_id,
            user_key=user_key,
            username=user.username,
            role=invitation.role,
            is_active=True,
            invited_by_user_key=invitation.invited_by_user_key,
        )
        db.add(membership)
    else:
        membership.role = invitation.role
        membership.is_active = True
        membership.invited_by_user_key = invitation.invited_by_user_key
        membership.joined_at = now
    await revoke_pending_invitations(
        db,
        organization_id=invitation.organization_id,
        invitee_username=invitation.invitee_username,
        exclude_invitation_id=invitation.id,
    )
    await db.commit()
    await db.refresh(membership)
    return membership


async def active_owner_count(
    db: AsyncSession,
    *,
    organization_id,
) -> int:
    value = await db.scalar(
        select(func.count(OrganizationMembership.id)).where(
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.role == OWNER,
            OrganizationMembership.is_active.is_(True),
        )
    )
    return int(value or 0)
