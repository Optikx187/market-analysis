"""Entitlement and quota hooks for tenant analysis subscriptions."""

from __future__ import annotations

from typing import Protocol

from app.analysis_modules import AnalysisModuleDefinition


class AnalysisEntitlementPolicy(Protocol):
    def permits(
        self,
        *,
        tenant_id: str,
        user_key: str,
        definition: AnalysisModuleDefinition,
    ) -> bool:
        ...

    def validate_enable(
        self,
        *,
        tenant_id: str,
        user_key: str,
        definition: AnalysisModuleDefinition,
        enabled_module_keys: set[str],
    ) -> None:
        ...


class PermissiveAnalysisEntitlementPolicy:
    """Default local policy; commercial limits plug into this boundary."""

    def permits(
        self,
        *,
        tenant_id: str,
        user_key: str,
        definition: AnalysisModuleDefinition,
    ) -> bool:
        return True

    def validate_enable(
        self,
        *,
        tenant_id: str,
        user_key: str,
        definition: AnalysisModuleDefinition,
        enabled_module_keys: set[str],
    ) -> None:
        return None
