"""DemoBorsa limit and action engine (Hafta 5; FR-6, ADR-0004).

* `limits.config`  — `config/limits.yaml` loader and pure evaluation (hysteresis, staleness).
* `limits.store`   — `limit_breaches` / `action_requests` persistence (migration 0004).
* `limits.engine`  — streaming `limit-engine` (`python -m limits`): `metrics` + `approvals`
  under `cg:limits` -> PG -> `breaches`.
"""

from limits.config import (
    DEFAULT_LIMITS_CONFIG_PATH,
    ActionSpec,
    LimitConfigError,
    LimitsConfig,
    LimitSpec,
    MetricRef,
    MetricSpec,
    Observation,
    classify,
    load_limits_config,
    observe,
    parse_limits_config,
)
from limits.engine import LimitEngine, MetricsOutcome, ProcessResult
from limits.store import (
    ActionRecord,
    BreachRecord,
    LimitStore,
    apply_week5_migrations,
    derive_limit_status,
)

__all__ = [
    "DEFAULT_LIMITS_CONFIG_PATH",
    "ActionRecord",
    "ActionSpec",
    "BreachRecord",
    "LimitConfigError",
    "LimitEngine",
    "LimitSpec",
    "LimitStore",
    "LimitsConfig",
    "MetricRef",
    "MetricSpec",
    "MetricsOutcome",
    "Observation",
    "ProcessResult",
    "apply_week5_migrations",
    "classify",
    "derive_limit_status",
    "load_limits_config",
    "observe",
    "parse_limits_config",
]
