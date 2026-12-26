import hashlib
import json
import uuid
from datetime import datetime, time, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from database import get_db
from destinations import Audience, _read_audience, _write_audience
from fastapi import APIRouter, Depends, HTTPException, Response
from models import (
    NotificationDestination,
    NotificationRoutingDefaultDestination,
    NotificationRoutingPolicy,
    NotificationRoutingRule,
    NotificationRoutingRuleDestination,
)
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/api/notify/routes", tags=["routing"])


class RoutingConditions(BaseModel):
    event_types: list[str] = Field(default_factory=list, max_length=50)
    analysis_modules: list[str] = Field(default_factory=list, max_length=50)
    severities: list[str] = Field(default_factory=list, max_length=10)
    tickers: list[str] = Field(default_factory=list, max_length=100)
    tags: list[str] = Field(default_factory=list, max_length=50)
    strategies: list[str] = Field(default_factory=list, max_length=50)
    horizons: list[str] = Field(default_factory=list, max_length=20)

    @field_validator(
        "event_types",
        "analysis_modules",
        "severities",
        "tags",
        "strategies",
        "horizons",
    )
    @classmethod
    def normalize_lower(cls, values: list[str]) -> list[str]:
        return sorted({value.strip().lower() for value in values if value.strip()})

    @field_validator("tickers")
    @classmethod
    def normalize_tickers(cls, values: list[str]) -> list[str]:
        return sorted({value.strip().upper() for value in values if value.strip()})


class RoutingPolicyUpdate(BaseModel):
    unmatched_behavior: Literal["drop", "default_destinations"] = "drop"
    default_destination_ids: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=50,
    )
    timezone: str = Field(default="UTC", min_length=1, max_length=80)
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None
    critical_bypass_quiet_hours: bool = True
    cooldown_seconds: int = Field(default=0, ge=0, le=604800)
    deduplication_window_seconds: int = Field(
        default=300,
        ge=0,
        le=604800,
    )

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        try:
            ZoneInfo(cleaned)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be a valid IANA timezone") from exc
        return cleaned

    @field_validator("quiet_hours_start", "quiet_hours_end")
    @classmethod
    def valid_clock(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        try:
            return time.fromisoformat(value.strip()).strftime("%H:%M")
        except ValueError as exc:
            raise ValueError("quiet hours must use HH:MM") from exc

    @model_validator(mode="after")
    def valid_quiet_hours(self) -> "RoutingPolicyUpdate":
        if (self.quiet_hours_start is None) != (self.quiet_hours_end is None):
            raise ValueError("quiet hours require both start and end")
        if (
            self.quiet_hours_start is not None
            and self.quiet_hours_start == self.quiet_hours_end
        ):
            raise ValueError("quiet hours start and end must differ")
        if (
            self.unmatched_behavior == "default_destinations"
            and not self.default_destination_ids
        ):
            raise ValueError(
                "default_destinations requires at least one destination"
            )
        return self


class RoutingPolicyResponse(BaseModel):
    tenant_id: uuid.UUID
    user_key: str
    unmatched_behavior: Literal["drop", "default_destinations"]
    default_destination_ids: list[uuid.UUID]
    timezone: str
    quiet_hours_start: str | None
    quiet_hours_end: str | None
    critical_bypass_quiet_hours: bool
    cooldown_seconds: int
    deduplication_window_seconds: int
    created_at: datetime | None
    updated_at: datetime | None


class RoutingRuleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    priority: int = Field(ge=0, le=1000000)
    enabled: bool = True
    conditions: RoutingConditions = Field(default_factory=RoutingConditions)
    destination_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)
    cooldown_seconds: int | None = Field(default=None, ge=0, le=604800)
    deduplication_window_seconds: int | None = Field(
        default=None,
        ge=0,
        le=604800,
    )

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class RoutingRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    priority: int | None = Field(default=None, ge=0, le=1000000)
    enabled: bool | None = None
    conditions: RoutingConditions | None = None
    destination_ids: list[uuid.UUID] | None = Field(
        default=None,
        min_length=1,
        max_length=50,
    )
    cooldown_seconds: int | None = Field(default=None, ge=0, le=604800)
    deduplication_window_seconds: int | None = Field(
        default=None,
        ge=0,
        le=604800,
    )

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class RoutingRuleResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    user_key: str
    name: str
    priority: int
    enabled: bool
    conditions: RoutingConditions
    destination_ids: list[uuid.UUID]
    cooldown_seconds: int | None
    deduplication_window_seconds: int | None
    created_at: datetime
    updated_at: datetime


class RoutingConfigurationResponse(BaseModel):
    policy: RoutingPolicyResponse
    rules: list[RoutingRuleResponse]


class RoutingPreviewEvent(BaseModel):
    event_type: str = Field(min_length=1, max_length=160)
    analysis_module: str | None = Field(default=None, max_length=120)
    severity: str = Field(default="info", min_length=1, max_length=30)
    ticker: str | None = Field(default=None, max_length=30)
    tags: list[str] = Field(default_factory=list, max_length=50)
    strategy: str | None = Field(default=None, max_length=120)
    horizon: str | None = Field(default=None, max_length=30)
    occurred_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    deduplication_key: str | None = Field(default=None, max_length=300)


class RoutingDestinationSummary(BaseModel):
    id: uuid.UUID
    name: str
    provider: str


class RoutingRuleExplanation(BaseModel):
    rule_id: uuid.UUID
    name: str
    priority: int
    matched: bool
    reasons: list[str]


class RoutingPreviewResponse(BaseModel):
    outcome: Literal["route", "drop", "suppressed"]
    matched_rule_id: uuid.UUID | None
    matched_rule_name: str | None
    destinations: list[RoutingDestinationSummary]
    explanations: list[RoutingRuleExplanation]
    quiet_hours_active: bool
    critical_bypass_applied: bool
    cooldown_seconds: int
    deduplication_window_seconds: int
    deduplication_key: str
    reason: str


def _default_policy(audience: Audience) -> RoutingPolicyResponse:
    return RoutingPolicyResponse(
        tenant_id=audience.tenant_id,
        user_key=audience.user_key,
        unmatched_behavior="drop",
        default_destination_ids=[],
        timezone="UTC",
        quiet_hours_start=None,
        quiet_hours_end=None,
        critical_bypass_quiet_hours=True,
        cooldown_seconds=0,
        deduplication_window_seconds=300,
        created_at=None,
        updated_at=None,
    )


async def _destination_ids(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    destination_ids: list[uuid.UUID],
) -> list[uuid.UUID]:
    unique_ids = list(dict.fromkeys(destination_ids))
    if not unique_ids:
        return []
    found = (
        await db.scalars(
            select(NotificationDestination.id).where(
                NotificationDestination.tenant_id == tenant_id,
                NotificationDestination.id.in_(unique_ids),
            )
        )
    ).all()
    if set(found) != set(unique_ids):
        raise HTTPException(400, "One or more destinations are unavailable")
    return unique_ids


async def _serialize_policy(
    db: AsyncSession,
    audience: Audience,
    row: NotificationRoutingPolicy | None,
) -> RoutingPolicyResponse:
    if row is None:
        return _default_policy(audience)
    defaults = (
        await db.scalars(
            select(NotificationRoutingDefaultDestination.destination_id).where(
                NotificationRoutingDefaultDestination.tenant_id
                == audience.tenant_id
            )
        )
    ).all()
    return RoutingPolicyResponse(
        tenant_id=row.tenant_id,
        user_key=row.user_key,
        unmatched_behavior=row.unmatched_behavior,
        default_destination_ids=sorted(defaults, key=str),
        timezone=row.timezone,
        quiet_hours_start=row.quiet_hours_start,
        quiet_hours_end=row.quiet_hours_end,
        critical_bypass_quiet_hours=row.critical_bypass_quiet_hours,
        cooldown_seconds=row.cooldown_seconds,
        deduplication_window_seconds=row.deduplication_window_seconds,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _serialize_rule(
    db: AsyncSession,
    row: NotificationRoutingRule,
) -> RoutingRuleResponse:
    destinations = (
        await db.scalars(
            select(NotificationRoutingRuleDestination.destination_id).where(
                NotificationRoutingRuleDestination.rule_id == row.id,
                NotificationRoutingRuleDestination.tenant_id == row.tenant_id,
            )
        )
    ).all()
    return RoutingRuleResponse(
        id=row.id,
        tenant_id=row.tenant_id,
        user_key=row.user_key,
        name=row.name,
        priority=row.priority,
        enabled=row.enabled,
        conditions=RoutingConditions.model_validate(row.conditions or {}),
        destination_ids=sorted(destinations, key=str),
        cooldown_seconds=row.cooldown_seconds,
        deduplication_window_seconds=row.deduplication_window_seconds,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _owned_rule(
    db: AsyncSession,
    rule_id: uuid.UUID,
    audience: Audience,
) -> NotificationRoutingRule:
    row = await db.scalar(
        select(NotificationRoutingRule).where(
            NotificationRoutingRule.id == rule_id,
            NotificationRoutingRule.tenant_id == audience.tenant_id,
        )
    )
    if row is None:
        raise HTTPException(404, "Notification routing rule not found")
    return row


@router.get("", response_model=RoutingConfigurationResponse)
async def get_routing_configuration(
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    policy = await db.get(NotificationRoutingPolicy, audience.tenant_id)
    rules = (
        await db.scalars(
            select(NotificationRoutingRule)
            .where(NotificationRoutingRule.tenant_id == audience.tenant_id)
            .order_by(
                NotificationRoutingRule.priority,
                NotificationRoutingRule.id,
            )
        )
    ).all()
    return RoutingConfigurationResponse(
        policy=await _serialize_policy(db, audience, policy),
        rules=[await _serialize_rule(db, row) for row in rules],
    )


@router.put("/policy", response_model=RoutingPolicyResponse)
async def update_routing_policy(
    payload: RoutingPolicyUpdate,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    destination_ids = await _destination_ids(
        db,
        audience.tenant_id,
        payload.default_destination_ids,
    )
    now = datetime.now(timezone.utc)
    row = await db.get(NotificationRoutingPolicy, audience.tenant_id)
    if row is None:
        row = NotificationRoutingPolicy(
            tenant_id=audience.tenant_id,
            user_key=audience.user_key,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    for field, value in payload.model_dump(
        exclude={"default_destination_ids"}
    ).items():
        setattr(row, field, value)
    row.user_key = audience.user_key
    row.updated_at = now
    await db.execute(
        delete(NotificationRoutingDefaultDestination).where(
            NotificationRoutingDefaultDestination.tenant_id
            == audience.tenant_id
        )
    )
    for destination_id in destination_ids:
        db.add(
            NotificationRoutingDefaultDestination(
                tenant_id=audience.tenant_id,
                destination_id=destination_id,
            )
        )
    await db.commit()
    return await _serialize_policy(db, audience, row)


@router.post("/rules", response_model=RoutingRuleResponse, status_code=201)
async def create_routing_rule(
    payload: RoutingRuleCreate,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    destination_ids = await _destination_ids(
        db,
        audience.tenant_id,
        payload.destination_ids,
    )
    now = datetime.now(timezone.utc)
    row = NotificationRoutingRule(
        id=uuid.uuid4(),
        tenant_id=audience.tenant_id,
        user_key=audience.user_key,
        name=payload.name,
        priority=payload.priority,
        enabled=payload.enabled,
        conditions=payload.conditions.model_dump(),
        cooldown_seconds=payload.cooldown_seconds,
        deduplication_window_seconds=payload.deduplication_window_seconds,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    for destination_id in destination_ids:
        db.add(
            NotificationRoutingRuleDestination(
                rule_id=row.id,
                destination_id=destination_id,
                tenant_id=audience.tenant_id,
            )
        )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            409,
            "Rule name and priority must be unique within the workspace",
        ) from exc
    return await _serialize_rule(db, row)


@router.patch("/rules/{rule_id}", response_model=RoutingRuleResponse)
async def update_routing_rule(
    rule_id: uuid.UUID,
    payload: RoutingRuleUpdate,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_rule(db, rule_id, audience)
    changes = payload.model_dump(exclude_unset=True)
    destination_ids = changes.pop("destination_ids", None)
    if destination_ids is not None:
        destination_ids = await _destination_ids(
            db,
            audience.tenant_id,
            destination_ids,
        )
        await db.execute(
            delete(NotificationRoutingRuleDestination).where(
                NotificationRoutingRuleDestination.rule_id == row.id,
                NotificationRoutingRuleDestination.tenant_id
                == audience.tenant_id,
            )
        )
        for destination_id in destination_ids:
            db.add(
                NotificationRoutingRuleDestination(
                    rule_id=row.id,
                    destination_id=destination_id,
                    tenant_id=audience.tenant_id,
                )
            )
    if "conditions" in changes:
        conditions = changes["conditions"]
        changes["conditions"] = (
            conditions.model_dump()
            if isinstance(conditions, RoutingConditions)
            else conditions
        )
    for field, value in changes.items():
        setattr(row, field, value)
    row.user_key = audience.user_key
    row.updated_at = datetime.now(timezone.utc)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            409,
            "Rule name and priority must be unique within the workspace",
        ) from exc
    return await _serialize_rule(db, row)


@router.delete("/rules/{rule_id}", status_code=204)
async def delete_routing_rule(
    rule_id: uuid.UUID,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_rule(db, rule_id, audience)
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)


def _match_conditions(
    conditions: RoutingConditions,
    event: RoutingPreviewEvent,
) -> tuple[bool, list[str]]:
    actual = {
        "event_types": event.event_type.strip().lower(),
        "analysis_modules": (event.analysis_module or "").strip().lower(),
        "severities": event.severity.strip().lower(),
        "tickers": (event.ticker or "").strip().upper(),
        "strategies": (event.strategy or "").strip().lower(),
        "horizons": (event.horizon or "").strip().lower(),
    }
    reasons: list[str] = []
    matched = True
    for selector, value in actual.items():
        expected = getattr(conditions, selector)
        if not expected:
            continue
        selector_match = value in expected
        matched = matched and selector_match
        reasons.append(
            f"{selector} {'matched' if selector_match else 'did not match'} "
            f"{value or '(missing)'}"
        )
    if conditions.tags:
        event_tags = {tag.strip().lower() for tag in event.tags}
        selected = sorted(event_tags.intersection(conditions.tags))
        tags_match = bool(selected)
        matched = matched and tags_match
        reasons.append(
            "tags matched " + ", ".join(selected)
            if tags_match
            else "tags did not match"
        )
    if not reasons:
        reasons.append("rule has no selectors and matches all events")
    return matched, reasons


def _quiet_hours_active(
    policy: RoutingPolicyResponse,
    occurred_at: datetime,
) -> bool:
    if policy.quiet_hours_start is None or policy.quiet_hours_end is None:
        return False
    instant = occurred_at
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local_clock = instant.astimezone(ZoneInfo(policy.timezone)).time()
    start = time.fromisoformat(policy.quiet_hours_start)
    end = time.fromisoformat(policy.quiet_hours_end)
    if start < end:
        return start <= local_clock < end
    return local_clock >= start or local_clock < end


def _deduplication_key(event: RoutingPreviewEvent) -> str:
    if event.deduplication_key:
        return event.deduplication_key
    payload = event.model_dump(
        exclude={"occurred_at", "deduplication_key"},
        mode="json",
    )
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:24]
    return f"notification:{event.event_type.strip().lower()}:{digest}"


async def evaluate_routing(
    event: RoutingPreviewEvent,
    audience: Audience,
    db: AsyncSession,
):
    policy_row = await db.get(NotificationRoutingPolicy, audience.tenant_id)
    policy = await _serialize_policy(db, audience, policy_row)
    rules = (
        await db.scalars(
            select(NotificationRoutingRule)
            .where(NotificationRoutingRule.tenant_id == audience.tenant_id)
            .order_by(
                NotificationRoutingRule.priority,
                NotificationRoutingRule.id,
            )
        )
    ).all()
    explanations: list[RoutingRuleExplanation] = []
    matched_rule: NotificationRoutingRule | None = None
    destination_ids: list[uuid.UUID] = []
    for rule in rules:
        if matched_rule is not None:
            explanations.append(
                RoutingRuleExplanation(
                    rule_id=rule.id,
                    name=rule.name,
                    priority=rule.priority,
                    matched=False,
                    reasons=[
                        "not evaluated because a higher-priority rule matched"
                    ],
                )
            )
            continue
        if not rule.enabled:
            explanations.append(
                RoutingRuleExplanation(
                    rule_id=rule.id,
                    name=rule.name,
                    priority=rule.priority,
                    matched=False,
                    reasons=["rule is disabled"],
                )
            )
            continue
        matched, reasons = _match_conditions(
            RoutingConditions.model_validate(rule.conditions or {}),
            event,
        )
        explanations.append(
            RoutingRuleExplanation(
                rule_id=rule.id,
                name=rule.name,
                priority=rule.priority,
                matched=matched,
                reasons=reasons,
            )
        )
        if matched:
            matched_rule = rule
            destination_ids = list(
                (
                    await db.scalars(
                        select(
                            NotificationRoutingRuleDestination.destination_id
                        ).where(
                            NotificationRoutingRuleDestination.rule_id
                            == rule.id,
                            NotificationRoutingRuleDestination.tenant_id
                            == audience.tenant_id,
                        )
                    )
                ).all()
            )
    reason = "Matched the first enabled rule in priority order"
    if matched_rule is None:
        if policy.unmatched_behavior == "default_destinations":
            destination_ids = list(policy.default_destination_ids)
            reason = "No rule matched; using explicit default destinations"
        else:
            reason = "No rule matched; workspace policy drops unmatched events"
    destinations = (
        (
            await db.scalars(
                select(NotificationDestination).where(
                    NotificationDestination.tenant_id == audience.tenant_id,
                    NotificationDestination.id.in_(destination_ids),
                    NotificationDestination.enabled.is_(True),
                )
            )
        ).all()
        if destination_ids
        else []
    )
    summaries = sorted(
        (
            RoutingDestinationSummary(
                id=destination.id,
                name=destination.name,
                provider=destination.provider,
            )
            for destination in destinations
        ),
        key=lambda destination: (destination.provider, destination.name),
    )
    quiet_active = _quiet_hours_active(policy, event.occurred_at)
    critical_bypass = (
        quiet_active
        and bool(summaries)
        and event.severity.strip().lower() == "critical"
        and policy.critical_bypass_quiet_hours
    )
    outcome: Literal["route", "drop", "suppressed"]
    if not summaries:
        outcome = "drop"
        if destination_ids:
            reason += "; all selected destinations are disabled or unavailable"
    elif quiet_active and not critical_bypass:
        outcome = "suppressed"
        summaries = []
        reason += "; suppressed by workspace quiet hours"
    else:
        outcome = "route"
        if critical_bypass:
            reason += "; critical severity bypassed quiet hours"
    return RoutingPreviewResponse(
        outcome=outcome,
        matched_rule_id=matched_rule.id if matched_rule else None,
        matched_rule_name=matched_rule.name if matched_rule else None,
        destinations=summaries,
        explanations=explanations,
        quiet_hours_active=quiet_active,
        critical_bypass_applied=critical_bypass,
        cooldown_seconds=(
            matched_rule.cooldown_seconds
            if matched_rule and matched_rule.cooldown_seconds is not None
            else policy.cooldown_seconds
        ),
        deduplication_window_seconds=(
            matched_rule.deduplication_window_seconds
            if matched_rule
            and matched_rule.deduplication_window_seconds is not None
            else policy.deduplication_window_seconds
        ),
        deduplication_key=_deduplication_key(event),
        reason=reason,
    )


@router.post("/preview", response_model=RoutingPreviewResponse)
async def preview_routing(
    event: RoutingPreviewEvent,
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    return await evaluate_routing(event, audience, db)
