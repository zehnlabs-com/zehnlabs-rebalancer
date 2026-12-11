"""Readiness vocabulary shared by the dashboard, the Gateway monitor, and checks."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Optional, Protocol

from pydantic import BaseModel, ConfigDict


class ReadinessState(StrEnum):
    CHECKING = "checking"
    MISSING = "missing"
    UNVERIFIED = "unverified"
    READY = "ready"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"
    DEGRADED = "degraded"


class ExternalReadiness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: ReadinessState
    message: str


class ReadinessError(ValueError):
    """Safe operational readiness error suitable for dashboard rendering."""


class GatewayStatus(BaseModel):
    """The latest cached IBKR Gateway probe result.

    `accounts` is the managed-Account list from the last successful probe and is
    deliberately kept across failures so onboarding does not flap while the
    Gateway is down. `checked_at` is the completion time of the last attempt,
    successful or not; `None` means no attempt has completed in this process.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: ReadinessState
    message: str
    accounts: tuple[str, ...] = ()
    checked_at: Optional[datetime] = None

    def ready_within(self, *, now: datetime, max_age_seconds: float) -> bool:
        """Ready only when the last attempt succeeded and is fresh."""

        if self.state is not ReadinessState.READY or self.checked_at is None:
            return False
        age = (now - self.checked_at).total_seconds()
        return 0 <= age <= max_age_seconds


class GatewayStatusSource(Protocol):
    max_age_seconds: float

    def status(self) -> GatewayStatus: ...
