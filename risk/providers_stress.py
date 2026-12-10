"""Stress metric provider for the risk-engine (FR-5.4; SYSTEM_DESIGN §2.6, ADR-0002, ADR-0006).

`StressProvider` (kind ``"stress"``, schedule ``"hourly"``): runs every scenario of
`config/stress_scenarios.yaml` on the epoch's balance sheet (in-memory ledger balances +
`ValuationSnapshot`). Open `internal_transfers` are read like the LCR provider does
(read-only PG, a callable, or none); OVERDUE transfers freeze their risk owner and fire the
`frozen` counterparty-stress signal (SYSTEM_DESIGN Akış C step 3).

Payload = `StressReport.to_dict()` with top-level `worst_loss_to_equity`,
`worst_loss_try`, `worst_scenario` (signal-weighted, drives the early warning),
`worst_full_*` (unweighted), `insolvent_scenarios`, per-scenario results and
`open_transfers_source`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal

from risk.engine import MetricContext, MetricOutput, Schedule
from risk.liquidity import load_liquidity_config
from risk.liquidity_models import LiquidityConfig, OpenTransfer
from risk.providers_liquidity import LcrProvider
from risk.stress import load_stress_config, run_stress
from risk.stress_models import StressConfig


class StressProvider:
    """Hourly stress scenarios on the current balance sheet; payload = `StressReport`."""

    name = "stress"
    schedule: Schedule = "hourly"

    def __init__(
        self,
        *,
        dsn: str | None = None,
        config: StressConfig | None = None,
        liquidity_config: LiquidityConfig | None = None,
        frozen_counterparties: Iterable[str] = (),
        transfers_fetcher: Callable[[datetime], Iterable[OpenTransfer]] | None = None,
        rho_override: Decimal | None = None,
    ) -> None:
        self.config = config if config is not None else load_stress_config()
        self.liquidity_config = (
            liquidity_config if liquidity_config is not None else load_liquidity_config()
        )
        self.frozen_counterparties = tuple(sorted(frozen_counterparties))
        self.rho_override = rho_override
        # Reuse the LCR provider's open-transfer access (PG read-only / callable / none).
        self._transfers = LcrProvider(
            dsn=dsn,
            config=self.liquidity_config,
            transfers_fetcher=transfers_fetcher,
        )

    def close(self) -> None:
        self._transfers.close()

    def compute(self, ctx: MetricContext) -> MetricOutput:
        transfers, source = self._transfers.open_transfers(ctx.as_of)
        report = run_stress(
            ctx.mtm.get_account_balances(),
            ctx.snapshot,
            config=self.config,
            liquidity_config=self.liquidity_config,
            open_transfers=transfers,
            frozen_counterparties=self.frozen_counterparties,
            rho_override=self.rho_override,
        )
        payload = report.to_dict()
        payload["open_transfers_source"] = source
        payload["static_frozen_counterparties"] = list(self.frozen_counterparties)
        return MetricOutput(
            payload=payload,
            stale_inputs=frozenset(report.stale_inputs),
            partial=report.partial or ctx.snapshot.partial,
        )
