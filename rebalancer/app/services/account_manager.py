"""Complete-set Account validation, persistence, discovery, and Signal reconciliation."""

from __future__ import annotations

import asyncio
import logging
from typing import Optional, Protocol, Sequence

from app_config import AppConfig
from pydantic import BaseModel, ConfigDict
from rebalance_calculator import (
    REPLACEMENT_SETS,
    Targets,
    apply_replacements,
    validate_and_scale,
)

from ..accounts import (
    AccountConfig,
    AccountRegistry,
    export_accounts_yaml,
    parse_accounts_yaml,
    validate_account_set,
)
from ..allocations import (
    AllocationsAuthenticationError,
    AllocationsClient,
    AllocationsUnavailable,
    StrategyCatalogEntry,
)
from ..presentation import format_strategy_name
from ..readiness import (
    ExternalReadiness,
    GatewayStatus,
    GatewayStatusSource,
    ReadinessError,
    ReadinessState,
)
from ..settings import RuntimeSettings
from ..state.sqlite import SQLiteState


_RECONCILIATION_DEGRADED_ERROR = (
    "Signal subscriptions are unavailable. The service will retry automatically."
)


class ReplacementSetInfo(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    rules: int


class DiscoveryResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    accounts: tuple[str, ...]
    strategies: tuple[StrategyCatalogEntry, ...]
    replacement_sets: tuple[ReplacementSetInfo, ...]


class AccountAddAvailability(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool
    checking: bool
    message: str


class AccountSaveResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    accounts: tuple[AccountConfig, ...]
    degraded_error: Optional[str] = None


class SubscriberStatus(BaseModel):
    """Safe, dashboard-facing state reported by the Signal subscriber."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    running: bool
    ably_connected: bool
    strategies_count: int
    strategies: tuple[str, ...]
    degraded_error: Optional[str] = None


class SignalSubscriber(Protocol):
    async def reconcile(
        self, strategies: dict[str, list[AccountConfig]]
    ) -> None: ...

    async def get_status(self) -> SubscriberStatus: ...


class AccountManager:
    """Owns the boundary between submitted Account forms and committed state."""

    def __init__(
        self,
        *,
        config: AppConfig,
        settings: RuntimeSettings,
        state: SQLiteState,
        registry: AccountRegistry,
        subscriber: SignalSubscriber,
        gateway: GatewayStatusSource,
        logger: Optional[logging.Logger] = None,
    ):
        self.config = config
        self.settings = settings
        self.state = state
        self.registry = registry
        self.subscriber = subscriber
        self.gateway = gateway
        self.logger = logger or logging.getLogger(__name__)
        self.degraded_error: Optional[str] = None
        self._reconcile_task: Optional[asyncio.Task[None]] = None
        self._reconcile_generation = 0
        self._reconcile_waiters: list[tuple[int, asyncio.Future[bool]]] = []
        self._stopping = False
        self._strategy_catalog: tuple[StrategyCatalogEntry, ...] = ()
        self._catalog_fetched = False
        self.zehnlabs_readiness = self._initial_zehnlabs_readiness()

    def load_committed(self) -> None:
        self.registry.refresh(
            self.state.list_accounts(self.settings.trading_mode),
            self.settings.trading_mode,
        )

    async def start(self) -> None:
        self.load_committed()
        if self.registry.accounts:
            await self._reconcile_or_degrade()

    async def stop(self) -> None:
        self._stopping = True
        task, self._reconcile_task = self._reconcile_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for _generation, waiter in self._reconcile_waiters:
            if not waiter.done():
                waiter.set_result(False)
        self._reconcile_waiters.clear()

    def has_enabled_accounts(self) -> bool:
        """Whether any enabled Account of the current mode needs the Gateway."""

        return bool(self.registry.accounts)

    def gateway_status(self) -> GatewayStatus:
        return self.gateway.status()

    @property
    def gateway_max_age_seconds(self) -> float:
        return self.gateway.max_age_seconds

    async def refresh_zehnlabs_readiness(self) -> None:
        """Refresh the Strategy catalog once, for the Add-accounts flow."""

        try:
            await self.refresh_strategy_catalog()
        except ReadinessError:
            return
        except Exception:
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.UNAVAILABLE,
                message="Zehnlabs readiness could not be determined.",
            )
            self.logger.warning("Zehnlabs readiness refresh failed unexpectedly.")

    def begin_zehnlabs_refresh(self) -> bool:
        if self.zehnlabs_readiness.state == ReadinessState.CHECKING:
            return False
        self.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.CHECKING,
            message="Checking Zehnlabs API-key access.",
        )
        return True


    async def refresh_strategy_catalog(self) -> tuple[StrategyCatalogEntry, ...]:
        if not self.settings.zehnlabs_api_key.strip():
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.MISSING,
                message="Zehnlabs API key is missing.",
            )
            raise ReadinessError(self.zehnlabs_readiness.message)
        try:
            async with AllocationsClient(
                self.settings.allocations_base_url,
                self.settings.zehnlabs_api_key,
                self.config.api.allocation_timeout_seconds,
            ) as client:
                strategies = await client.fetch_catalog()
        except AllocationsAuthenticationError:
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.REJECTED,
                message="Zehnlabs rejected the configured API key.",
            )
            raise ReadinessError(self.zehnlabs_readiness.message) from None
        except AllocationsUnavailable:
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.UNAVAILABLE,
                message="Zehnlabs connectivity could not be verified.",
            )
            raise ReadinessError(self.zehnlabs_readiness.message) from None
        self.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.READY,
            message="Zehnlabs API-key access is verified.",
        )
        self._strategy_catalog = tuple(strategies)
        self._catalog_fetched = True
        return self._strategy_catalog

    def strategy_catalog(self) -> tuple[StrategyCatalogEntry, ...]:
        return self._strategy_catalog

    def replacement_sets(self) -> tuple[ReplacementSetInfo, ...]:
        return tuple(
            ReplacementSetInfo(name=name, rules=len(rules))
            for name, rules in sorted(REPLACEMENT_SETS.items())
        )

    def discovery_result(self) -> Optional[DiscoveryResult]:
        """The managed Accounts and Strategy catalog available to add.

        Managed Accounts come from the Gateway monitor's latest successful probe;
        the Strategy catalog comes from the login-triggered read. Both must be
        present, so a Gateway outage never invents or discards Accounts.
        """

        accounts = self.gateway_status().accounts
        if not accounts or not self._catalog_fetched:
            return None
        return DiscoveryResult(
            accounts=accounts,
            strategies=self._strategy_catalog,
            replacement_sets=self.replacement_sets(),
        )

    def account_add_availability(self) -> AccountAddAvailability:
        discovery = self.discovery_result()
        if discovery is None:
            checking = self.zehnlabs_readiness.state == ReadinessState.CHECKING
            if checking:
                message = "Checking for accounts to add."
            elif self.gateway_status().checked_at is None:
                message = "Waiting for IBKR Gateway account discovery."
            else:
                message = (
                    "Account discovery is unavailable. The service will retry "
                    "automatically."
                )
            return AccountAddAvailability(
                enabled=False,
                checking=checking,
                message=message,
            )
        stored = {
            account.account_id
            for account in self.state.list_accounts(self.settings.trading_mode)
        }
        if not discovery.strategies:
            return AccountAddAvailability(
                enabled=False,
                checking=False,
                message="No Strategies are available to assign.",
            )
        if set(discovery.accounts) - stored:
            return AccountAddAvailability(
                enabled=True,
                checking=False,
                message="Accounts discovered through the Gateway are available to add.",
            )
        return AccountAddAvailability(
            enabled=False,
            checking=False,
            message="No accounts available to add.",
        )

    def strategy_display_name(self, strategy_name: str) -> str:
        return next(
            (
                strategy.long_name
                for strategy in self._strategy_catalog
                if strategy.name == strategy_name
            ),
            format_strategy_name(strategy_name),
        )

    async def save(self, accounts: Sequence[AccountConfig]) -> AccountSaveResult:
        candidate = list(accounts)
        validate_account_set(candidate, expected_mode=self.settings.trading_mode)
        existing = {
            account.account_id: account
            for account in self.state.list_accounts(self.settings.trading_mode)
        }
        discovered = set(self.gateway_status().accounts)
        undiscovered = sorted(
            account.account_id
            for account in candidate
            if account.account_id not in existing
            and account.account_id not in discovered
        )
        if undiscovered:
            raise ValueError(
                "Discover managed IBKR accounts before adding: " + ", ".join(undiscovered)
            )
        await self._verify_allocations(
            [
                account
                for account in candidate
                if (
                    (previous := existing.get(account.account_id)) is None
                    or account.strategy_name != previous.strategy_name
                    or (account.enabled and not previous.enabled)
                )
            ]
        )
        self.state.replace_accounts(self.settings.trading_mode, candidate)
        self.load_committed()
        await self._reconcile_or_degrade()
        return AccountSaveResult(
            accounts=tuple(candidate), degraded_error=self.degraded_error
        )

    async def import_yaml(self, document: str) -> AccountSaveResult:
        accounts = parse_accounts_yaml(document)
        validate_account_set(accounts)
        await self._verify_allocations(accounts)
        self.state.replace_all_accounts(accounts)
        self.load_committed()
        await self._reconcile_or_degrade()
        return AccountSaveResult(accounts=tuple(accounts), degraded_error=self.degraded_error)

    def export_yaml(self) -> str:
        return export_accounts_yaml(self.state.list_accounts())

    async def subscriber_status(self) -> SubscriberStatus:
        return await self.subscriber.get_status()

    async def _verify_allocations(self, accounts: Sequence[AccountConfig]) -> None:
        if accounts and not self.settings.zehnlabs_api_key.strip():
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.MISSING,
                message="Zehnlabs API key is missing.",
            )
            raise ValueError(
                "Cannot verify strategies because the Zehnlabs API key is missing."
            )
        selected = sorted({account.strategy_name for account in accounts})
        fetched: dict[str, Targets] = {}
        if selected:
            async with AllocationsClient(
                self.settings.allocations_base_url,
                self.settings.zehnlabs_api_key,
                self.config.api.allocation_timeout_seconds,
            ) as client:
                for strategy in selected:
                    display_name = self.strategy_display_name(strategy)
                    try:
                        fetched[strategy] = validate_and_scale(await client.fetch(strategy))
                    except AllocationsAuthenticationError:
                        self.zehnlabs_readiness = ExternalReadiness(
                            state=ReadinessState.REJECTED,
                            message="Zehnlabs rejected the configured API key.",
                        )
                        raise ValueError(
                            f"Strategy '{display_name}' could not be validated because "
                            "the Zehnlabs key was rejected."
                        ) from None
                    except AllocationsUnavailable:
                        self.zehnlabs_readiness = ExternalReadiness(
                            state=ReadinessState.UNAVAILABLE,
                            message="Zehnlabs connectivity could not be verified.",
                        )
                        raise ValueError(
                            f"Strategy '{display_name}' could not be validated."
                        ) from None
                    except Exception as exc:
                        raise ValueError(
                            f"Strategy '{display_name}' could not be validated."
                        ) from exc
        if selected:
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.READY,
                message="Zehnlabs API-key access is verified.",
            )
        for account in accounts:
            targets = fetched[account.strategy_name]
            if account.replacement_set is not None:
                try:
                    apply_replacements(
                        targets.weights, REPLACEMENT_SETS[account.replacement_set]
                    )
                except Exception as exc:
                    display_name = self.strategy_display_name(account.strategy_name)
                    raise ValueError(
                        f"Strategy '{display_name}' is invalid with Replacement Set "
                        f"'{account.replacement_set}'."
                    ) from exc

    def _desired(self) -> dict[str, list[AccountConfig]]:
        return {
            strategy: self.registry.for_strategy(strategy)
            for strategy in self.registry.strategies()
        }

    async def _reconcile_or_degrade(self) -> None:
        if self._stopping:
            return
        self._reconcile_generation += 1
        generation = self._reconcile_generation
        waiter = asyncio.get_running_loop().create_future()
        self._reconcile_waiters.append((generation, waiter))
        if self._reconcile_task is None or self._reconcile_task.done():
            self._reconcile_task = asyncio.create_task(self._reconcile_loop())
        await waiter

    async def _reconcile_loop(self) -> None:
        try:
            while not self._stopping:
                generation = self._reconcile_generation
                try:
                    self.load_committed()
                    await self.subscriber.reconcile(self._desired())
                    self.degraded_error = None
                    succeeded = True
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.degraded_error = _RECONCILIATION_DEGRADED_ERROR
                    self.logger.warning(
                        "Signal subscription still degraded: %s", self.degraded_error
                    )
                    succeeded = False
                self._resolve_reconcile_waiters(generation, succeeded)
                if succeeded:
                    if self._reconcile_generation == generation:
                        return
                    continue
                await asyncio.sleep(self.config.service.error_recovery_delay_seconds)
        finally:
            waiters, self._reconcile_waiters = self._reconcile_waiters, []
            for _generation, waiter in waiters:
                if not waiter.done():
                    waiter.set_result(False)
            if self._reconcile_task is asyncio.current_task():
                self._reconcile_task = None

    def _resolve_reconcile_waiters(self, generation: int, succeeded: bool) -> None:
        pending: list[tuple[int, asyncio.Future[bool]]] = []
        for requested, waiter in self._reconcile_waiters:
            if requested <= generation:
                if not waiter.done():
                    waiter.set_result(succeeded)
            else:
                pending.append((requested, waiter))
        self._reconcile_waiters = pending

    def _initial_zehnlabs_readiness(self) -> ExternalReadiness:
        if not self.settings.zehnlabs_api_key.strip():
            return ExternalReadiness(
                state=ReadinessState.MISSING,
                message="Zehnlabs API key is missing.",
            )
        return ExternalReadiness(
            state=ReadinessState.UNVERIFIED,
            message="Zehnlabs API-key access has not been verified.",
        )
