"""Durable admission and settlement for provider calls within one owner run."""

import json
from datetime import UTC, datetime
from decimal import ROUND_UP, Decimal

from app.core.models import AIProvider, AIRun
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .errors import BudgetExceeded
from .models import ModelSpec, ProviderKind, ProviderRequest
from .providers import ClaudeAdapter, OpenRouterAdapter


async def remaining_monthly_budget(
    db: AsyncSession, owner_id: str, provider: AIProvider
) -> Decimal:
    policy = provider.model_policy_json or {}
    try:
        monthly_budget = Decimal(str(policy.get("monthly_budget", "100")))
    except (ValueError, TypeError, ArithmeticError):
        return Decimal(0)
    if not monthly_budget.is_finite() or monthly_budget <= 0:
        return Decimal(0)
    now_utc = datetime.now(UTC)
    month_start = now_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    spent = (
        await db.execute(
            select(func.coalesce(func.sum(AIRun.cost_estimate), 0)).where(
                AIRun.owner_id == owner_id,
                AIRun.provider_id == provider.id,
                AIRun.cost_estimate > 0,
                AIRun.updated_at >= month_start,
            )
        )
    ).scalar_one()
    return max(Decimal(0), monthly_budget - Decimal(str(spent or "0")))


class ProviderBudget:
    def __init__(self, db: AsyncSession, provider: AIProvider, run: AIRun):
        self.db = db
        self.provider = provider
        self.run = run
        self.run_limit: Decimal | None = None

    async def reserve(
        self, request: ProviderRequest, model: ModelSpec, limit: Decimal
    ) -> Decimal:
        if any(
            not rate.is_finite() or rate < 0
            for rate in (model.input_cost_per_1k, model.output_cost_per_1k)
        ):
            raise BudgetExceeded("Invalid provider token price")
        # Use the adapter's wire shape, including fenced messages, media, tool
        # definitions, tool arguments/results, and the provider's output floor.
        adapter = (
            ClaudeAdapter
            if model.provider == ProviderKind.CLAUDE
            else OpenRouterAdapter
        )
        payload = adapter.payload(request)
        input_bound = len(json.dumps(payload, ensure_ascii=True).encode()) + 128
        fee = Decimal(0)
        if request.web_search:
            fee = (
                Decimal("0.02")
                if model.provider == ProviderKind.CLAUDE
                else Decimal("0.007")
            )
            # Server-side search results can fill the model's input window.
            input_bound = max(input_bound, model.context_tokens)
        amount = (
            (
                input_bound * model.input_cost_per_1k
                + payload["max_tokens"] * model.output_cost_per_1k
            )
            / 1000
            + fee
        ).quantize(Decimal("0.00000001"), rounding=ROUND_UP)
        await self._lock_provider()
        await self.db.refresh(self.provider, ["model_policy_json"])
        available = await remaining_monthly_budget(
            self.db, self.run.owner_id, self.provider
        )
        charged = self.run.cost_estimate or Decimal(0)
        if self.run_limit is None:
            self.run_limit = limit
        if amount > min(limit, available) or charged + amount > self.run_limit:
            # A nested search can recover from this denial and keep working.
            await self.db.commit()
            raise BudgetExceeded("Provider call exceeds the available budget")
        self.run.provider_id = self.provider.id
        self.run.cost_estimate = charged + amount
        await self.db.commit()
        return amount

    async def settle(self, reserved: Decimal, cost: Decimal) -> None:
        await self._lock_provider()
        charge = cost.quantize(Decimal("0.00000001"), rounding=ROUND_UP)
        self.run.cost_estimate += charge - reserved
        await self.db.commit()

    async def _lock_provider(self) -> None:
        # SQLite ignores SELECT FOR UPDATE. A no-op UPDATE takes its writer
        # lock and PostgreSQL's row lock without changing sync metadata.
        await self.db.execute(
            update(AIProvider)
            .where(AIProvider.id == self.provider.id)
            .values(updated_at=AIProvider.updated_at)
        )
