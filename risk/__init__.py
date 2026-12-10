"""DemoBorsa risk metric modules (Hafta 4+): market, liquidity and counterparty risk.

Modules are pure computation over `valuation` snapshots / ledger balances and are
wired into the streaming `risk-engine` (`risk.engine`, `python -m risk`) through the
`MetricProvider` plug-in interface (SYSTEM_DESIGN.md §2.2, §2.6).
"""

from risk.market import (
    compute_market_risk,
    compute_var,
    ewma_volatility,
    load_market_risk_config,
    net_open_positions,
)
from risk.market_models import (
    EwmaVolatility,
    MarketRiskConfig,
    MarketRiskReport,
    NetOpenPosition,
    NetOpenPositionReport,
    VarResult,
)
from risk.engine import (
    EpochResult,
    MetricContext,
    MetricOutput,
    MetricProvider,
    PriceHistoryBuffer,
    RiskEngine,
    default_providers,
)
from risk.counterparty import (
    CounterpartyExposure,
    CounterpartyProvider,
    CounterpartyReport,
    compute_counterparty_exposure,
)
from risk.store import MetricStore, apply_week4_migrations

__all__ = [
    "CounterpartyExposure",
    "CounterpartyProvider",
    "CounterpartyReport",
    "compute_counterparty_exposure",
    "EpochResult",
    "EwmaVolatility",
    "MarketRiskConfig",
    "MarketRiskReport",
    "MetricContext",
    "MetricOutput",
    "MetricProvider",
    "MetricStore",
    "NetOpenPosition",
    "NetOpenPositionReport",
    "PriceHistoryBuffer",
    "RiskEngine",
    "VarResult",
    "apply_week4_migrations",
    "compute_market_risk",
    "compute_var",
    "default_providers",
    "ewma_volatility",
    "load_market_risk_config",
    "net_open_positions",
]
