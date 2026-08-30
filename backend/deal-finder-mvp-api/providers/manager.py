"""Priority failover, provider health, and true per-request single-flight."""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .base import COOLDOWN_STATUSES, Provider, ProviderResult, ProviderStatus

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN = {
    ProviderStatus.RATE_LIMITED: 300.0,
    ProviderStatus.TIMEOUT: 60.0,
    ProviderStatus.PROVIDER_ERROR: 120.0,
}
MAX_CONSECUTIVE_FAILURES = 3
MAX_COOLDOWN_SECONDS = 24 * 60 * 60
DEFAULT_SEARCH_BUDGET_SECONDS = 20.0
DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 8.0


@dataclass
class ProviderHealth:
    name: str
    cooldown_until: float = 0.0
    consecutive_failures: int = 0
    last_success: float = 0.0
    last_failure: float = 0.0
    last_status: Optional[ProviderStatus] = None
    total_calls: int = 0
    total_successes: int = 0

    def is_available(self, now: float) -> bool:
        return now >= self.cooldown_until

    def state(self, now: float, *, configured: bool = True) -> str:
        if not configured:
            return "UNCONFIGURED"
        if self.last_status == ProviderStatus.AUTH_ERROR:
            return "FAILED"
        if not self.is_available(now):
            return "RATE_LIMITED" if self.last_status == ProviderStatus.RATE_LIMITED else "COOLDOWN"
        if (
            self.last_status in {ProviderStatus.PROVIDER_ERROR, ProviderStatus.TIMEOUT}
            and self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES
        ):
            return "FAILED"
        return "ACTIVE"

    def record_result(self, result: ProviderResult, now: float) -> None:
        self.total_calls += 1
        self.last_status = result.status

        if result.status == ProviderStatus.SUCCESS:
            self.consecutive_failures = 0
            self.cooldown_until = 0.0
            self.last_success = now
            self.total_successes += 1
            return

        if result.status == ProviderStatus.NO_PRODUCTS:
            self.consecutive_failures = 0
            self.cooldown_until = 0.0
            return

        if result.status == ProviderStatus.AUTH_ERROR:
            self.consecutive_failures += 1
            self.last_failure = now
            self.cooldown_until = now + 600.0
            return

        if result.status not in COOLDOWN_STATUSES:
            return

        self.consecutive_failures += 1
        self.last_failure = now
        cooldown = result.retry_after
        if cooldown is None or not math.isfinite(cooldown) or cooldown <= 0:
            cooldown = DEFAULT_COOLDOWN[result.status]
        cooldown = min(cooldown, MAX_COOLDOWN_SECONDS)
        self.cooldown_until = now + cooldown
        logger.warning(
            "Provider '%s' cooldown %.0fs (status=%s, failures=%d)",
            self.name,
            cooldown,
            result.status.value,
            self.consecutive_failures,
        )

    def snapshot(self, now: float, *, configured: bool = True) -> Dict[str, Any]:
        return {
            "provider": self.name,
            "state": self.state(now, configured=configured),
            "cooldown_remaining": max(0.0, round(self.cooldown_until - now, 1)),
            "consecutive_failures": self.consecutive_failures,
            "last_status": self.last_status.value if self.last_status else None,
            "total_calls": self.total_calls,
            "total_successes": self.total_successes,
        }


class ProviderManager:
    """Try configured providers in order and return the first usable result."""

    def __init__(
        self,
        providers: List[Provider],
        clock=time.monotonic,
        *,
        search_budget: float = DEFAULT_SEARCH_BUDGET_SECONDS,
        max_attempt_timeout: float = DEFAULT_ATTEMPT_TIMEOUT_SECONDS,
    ):
        self._providers = providers
        self._clock = clock
        self._search_budget = max(0.1, float(search_budget))
        self._max_attempt_timeout = max(0.1, float(max_attempt_timeout))
        self._health = {provider.name: ProviderHealth(provider.name) for provider in providers}
        self._inflight: Dict[str, asyncio.Task[ProviderResult]] = {}

    @property
    def providers(self) -> List[Provider]:
        return self._providers

    @staticmethod
    def _configured(provider: Provider) -> bool:
        try:
            return provider.is_configured()
        except Exception:
            logger.exception("Provider '%s' configuration check failed", provider.name)
            return False

    def health_snapshot(self) -> List[Dict[str, Any]]:
        now = self._clock()
        snapshots: List[Dict[str, Any]] = []
        for provider in self._providers:
            snapshot = self._health[provider.name].snapshot(
                now, configured=self._configured(provider)
            )
            # Providers holding several interchangeable credentials can report
            # per-credential availability. Values are never included.
            key_health = getattr(provider, "key_health", None)
            if callable(key_health):
                try:
                    snapshot["keys"] = key_health()
                except Exception:
                    logger.debug("Provider '%s' key health unavailable", provider.name)
            snapshots.append(snapshot)
        return snapshots

    def force_cooldown(self, name: str, seconds: float) -> None:
        if name in self._health and math.isfinite(seconds) and seconds > 0:
            self._health[name].cooldown_until = self._clock() + min(seconds, MAX_COOLDOWN_SECONDS)

    async def _execute_provider(
        self,
        provider: Provider,
        query: str,
        *,
        limit: int,
        country: str,
        timeout: float,
    ) -> ProviderResult:
        try:
            result = await asyncio.wait_for(
                provider.search(
                    query,
                    limit=limit,
                    country=country,
                    timeout=timeout,
                ),
                timeout=timeout,
            )
            if not isinstance(result, ProviderResult):
                raise TypeError("provider did not return ProviderResult")
        except asyncio.TimeoutError:
            result = ProviderResult(
                provider.name,
                ProviderStatus.TIMEOUT,
                detail="provider attempt exceeded its timeout budget",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Provider '%s' raised unexpectedly", provider.name)
            result = ProviderResult(
                provider.name,
                ProviderStatus.PROVIDER_ERROR,
                detail=f"unexpected provider failure: {type(exc).__name__}",
            )
        result.provider = provider.name
        self._health[provider.name].record_result(result, self._clock())
        return result

    async def _singleflight(
        self,
        provider: Provider,
        query: str,
        *,
        limit: int,
        country: str,
        timeout: float,
    ) -> ProviderResult:
        key = f"{provider.name}:{query.strip().casefold()}:{limit}:{country.casefold()}"
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                self._execute_provider(
                    provider,
                    query,
                    limit=limit,
                    country=country,
                    timeout=timeout,
                )
            )
            self._inflight[key] = task

            def cleanup(done: asyncio.Task[ProviderResult], request_key: str = key) -> None:
                if self._inflight.get(request_key) is done:
                    self._inflight.pop(request_key, None)

            task.add_done_callback(cleanup)
        result = await asyncio.shield(task)
        return copy.deepcopy(result)

    async def search(
        self,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
    ) -> ProviderResult:
        attempted = False
        saw_rate_limit = False
        saw_timeout = False
        saw_error = False
        saw_no_products = False
        deadline = self._clock() + self._search_budget

        for provider in self._providers:
            health = self._health[provider.name]
            if not self._configured(provider):
                continue

            now = self._clock()
            if not health.is_available(now):
                saw_rate_limit |= health.last_status == ProviderStatus.RATE_LIMITED
                saw_timeout |= health.last_status == ProviderStatus.TIMEOUT
                saw_error |= health.last_status in {
                    ProviderStatus.PROVIDER_ERROR,
                    ProviderStatus.AUTH_ERROR,
                }
                logger.debug(
                    "Skipping '%s' (cooldown %.0fs)",
                    provider.name,
                    health.cooldown_until - now,
                )
                continue

            remaining = deadline - self._clock()
            if remaining <= 0:
                saw_timeout = True
                break
            attempted = True
            attempt_timeout = min(
                self._max_attempt_timeout,
                provider.default_timeout,
                remaining,
            )
            result = await self._singleflight(
                provider,
                query,
                limit=max(1, limit),
                country=country,
                timeout=attempt_timeout,
            )
            logger.info(
                "provider=%s query=%r status=%s http=%s products=%d",
                provider.name,
                query,
                result.status.value,
                result.http_status,
                len(result.products),
            )

            if result.ok:
                return result
            saw_rate_limit |= result.status == ProviderStatus.RATE_LIMITED
            saw_timeout |= result.status == ProviderStatus.TIMEOUT
            saw_no_products |= result.status == ProviderStatus.NO_PRODUCTS
            saw_error |= result.status in {
                ProviderStatus.PROVIDER_ERROR,
                ProviderStatus.AUTH_ERROR,
            }

        if saw_rate_limit:
            return ProviderResult(
                "manager", ProviderStatus.RATE_LIMITED, detail="provider rate limit prevented a live result"
            )
        if saw_timeout:
            return ProviderResult(
                "manager", ProviderStatus.TIMEOUT, detail="provider timeout prevented a live result"
            )
        if saw_error:
            return ProviderResult(
                "manager", ProviderStatus.PROVIDER_ERROR, detail="provider failure prevented a live result"
            )
        if saw_no_products:
            return ProviderResult(
                "manager", ProviderStatus.NO_PRODUCTS, detail="no products from available providers"
            )
        detail = "no providers configured" if not attempted else "no providers available"
        return ProviderResult("manager", ProviderStatus.PROVIDER_ERROR, detail=detail)


_manager: Optional[ProviderManager] = None


def get_manager() -> ProviderManager:
    global _manager
    if _manager is None:
        from .rapidapi import RapidAPIProvider
        from .scraper_provider import ScraperProvider
        from .searchapi import SearchApiProvider

        _manager = ProviderManager(
            [
                RapidAPIProvider(),
                SearchApiProvider(),
                ScraperProvider(),
            ]
        )
    return _manager
