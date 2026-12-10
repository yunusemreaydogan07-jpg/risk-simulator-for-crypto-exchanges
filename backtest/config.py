"""Backtest configuration (`backtest/config.yaml`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from events.envelope import parse_aware_utc

BACKTEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKTEST_DIR.parent
DEFAULT_BACKTEST_CONFIG_PATH = BACKTEST_DIR / "config.yaml"


def _opt_time(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return parse_aware_utc(value, name)
    return parse_aware_utc(datetime.fromisoformat(str(value)), name)


@dataclass(frozen=True)
class ScenarioBacktestSpec:
    name: str
    collapse_time: datetime | None = None
    collapse_label: str = ""
    secondary_time: datetime | None = None
    secondary_label: str = ""
    stress_signal_reference: str = "config"  # config | scenario_start
    success_criterion: bool = False
    # Optional derived scenario: `base_scenario` YAML re-windowed to [window_start, window_end)
    base_scenario: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    description: str = ""
    # Counterfactual: drop the scripted `frozen_accounts` of every shock (market-only test)
    remove_frozen_accounts: bool = False

    def __post_init__(self) -> None:
        if self.stress_signal_reference not in ("config", "scenario_start"):
            raise ValueError("stress_signal_reference must be 'config' or 'scenario_start'")

    @classmethod
    def from_dict(cls, name: str, data: Mapping[str, Any]) -> ScenarioBacktestSpec:
        return cls(
            name=name,
            collapse_time=_opt_time(data.get("collapse_time"), "collapse_time"),
            collapse_label=str(data.get("collapse_label") or ""),
            secondary_time=_opt_time(data.get("secondary_time"), "secondary_time"),
            secondary_label=str(data.get("secondary_label") or ""),
            stress_signal_reference=str(data.get("stress_signal_reference", "config")),
            success_criterion=bool(data.get("success_criterion", False)),
            base_scenario=(str(data["base_scenario"]) if data.get("base_scenario") else None),
            window_start=_opt_time(data.get("window_start"), "window_start"),
            window_end=_opt_time(data.get("window_end"), "window_end"),
            description=str(data.get("description") or ""),
            remove_frozen_accounts=bool(data.get("remove_frozen_accounts", False)),
        )


@dataclass(frozen=True)
class VarBacktestSpec:
    start: date = date(2021, 11, 1)
    end: date = date(2023, 3, 31)
    lookback_days: int = 250
    confidence: Decimal = Decimal("0.99")


@dataclass(frozen=True)
class BacktestConfig:
    admin_dsn: str = "postgresql://risk:riskpass@localhost:5432/postgres"
    database: str = "demoborsa_backtest"
    redis_url: str = "redis://localhost:6379/13"
    seed: int = 42
    cache_dir: Path = REPO_ROOT / "data" / "cache"
    allow_download: bool = True
    market_risk_profile: str | None = "replay"
    history_days: int = 32
    rebase_prices_to_seed: bool = True
    lead_time_target_hours: Decimal = Decimal("24")
    false_alarm_target_per_week: Decimal = Decimal("3")
    scenarios: Mapping[str, ScenarioBacktestSpec] = field(default_factory=dict)
    var_backtest: VarBacktestSpec = field(default_factory=VarBacktestSpec)

    def scenario(self, name: str) -> ScenarioBacktestSpec:
        return self.scenarios.get(name) or ScenarioBacktestSpec(name=name)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BacktestConfig:
        vb = data.get("var_backtest") or {}
        base = VarBacktestSpec()
        cache = Path(str(data.get("cache_dir", "data/cache")))
        return cls(
            admin_dsn=str(data.get("admin_dsn", cls.admin_dsn)),
            database=str(data.get("database", cls.database)),
            redis_url=str(data.get("redis_url", cls.redis_url)),
            seed=int(data.get("seed", 42)),
            cache_dir=cache if cache.is_absolute() else REPO_ROOT / cache,
            allow_download=bool(data.get("allow_download", True)),
            market_risk_profile=data.get("market_risk_profile", "replay"),
            history_days=int(data.get("history_days", 32)),
            rebase_prices_to_seed=bool(data.get("rebase_prices_to_seed", True)),
            lead_time_target_hours=Decimal(str(data.get("lead_time_target_hours", "24"))),
            false_alarm_target_per_week=Decimal(str(data.get("false_alarm_target_per_week", "3"))),
            scenarios={
                str(k): ScenarioBacktestSpec.from_dict(str(k), v or {})
                for k, v in (data.get("scenarios") or {}).items()
            },
            var_backtest=VarBacktestSpec(
                start=date.fromisoformat(str(vb.get("start", base.start))),
                end=date.fromisoformat(str(vb.get("end", base.end))),
                lookback_days=int(vb.get("lookback_days", base.lookback_days)),
                confidence=Decimal(str(vb.get("confidence", base.confidence))),
            ),
        )


def load_backtest_config(path: Path | str = DEFAULT_BACKTEST_CONFIG_PATH) -> BacktestConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return BacktestConfig.from_dict(data)
