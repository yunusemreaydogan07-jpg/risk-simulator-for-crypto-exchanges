"""Shared Week 3 simulator models, protocols, and YAML scenario loader."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import yaml

from events.envelope import EventEnvelope, parse_aware_utc, parse_decimal_str

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCENARIOS_DIR = REPO_ROOT / "config" / "scenarios"

ScenarioMode = Literal["normal", "crisis"]
_VALID_SCENARIO_MODES: frozenset[str] = frozenset({"normal", "crisis"})


@dataclass(frozen=True)
class ScenarioShock:
    """Behavioral shock window layered on top of prices during a scenario."""

    label: str
    start_offset_minutes: int
    end_offset_minutes: int | None = None
    withdrawal_multiplier: Decimal = Decimal("1")
    deposit_multiplier: Decimal = Decimal("1")
    frozen_accounts: tuple[str, ...] = ()
    bank_transfer_halted: bool = False
    liquidity_spread_multiplier: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("ScenarioShock.label must be a non-empty string")
        object.__setattr__(self, "label", self.label.strip())

        if self.start_offset_minutes < 0:
            raise ValueError("start_offset_minutes must be >= 0")
        if (
            self.end_offset_minutes is not None
            and self.end_offset_minutes <= self.start_offset_minutes
        ):
            raise ValueError("end_offset_minutes must be > start_offset_minutes")

        for fname, val in (
            ("withdrawal_multiplier", self.withdrawal_multiplier),
            ("deposit_multiplier", self.deposit_multiplier),
            ("liquidity_spread_multiplier", self.liquidity_spread_multiplier),
        ):
            parsed = parse_decimal_str(val, fname, allow_zero=True)
            if parsed < Decimal("0"):
                raise ValueError(f"{fname} must be >= 0, got {parsed}")
            object.__setattr__(self, fname, parsed)

        if not isinstance(self.bank_transfer_halted, bool):
            raise ValueError("bank_transfer_halted must be a boolean")

        normalized_frozen = tuple(str(a).strip() for a in self.frozen_accounts if str(a).strip())
        object.__setattr__(self, "frozen_accounts", normalized_frozen)

    def is_active(self, offset_minutes: int) -> bool:
        if offset_minutes < self.start_offset_minutes:
            return False
        if self.end_offset_minutes is not None and offset_minutes >= self.end_offset_minutes:
            return False
        return True


@dataclass(frozen=True)
class ScenarioConfig:
    """Declarative normal-day or crisis replay scenario loaded from YAML."""

    name: str
    description: str
    mode: ScenarioMode
    start_time: datetime
    end_time: datetime
    epoch_seconds: int = 60
    assets: tuple[str, ...] = ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT", "TRY")
    archive_pairs: dict[str, str] = field(default_factory=dict)
    fallback_prices_usdt: dict[str, Decimal] = field(default_factory=dict)
    base_events_per_day: int = 10000
    shocks: tuple[ScenarioShock, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("ScenarioConfig.name must be a non-empty string")
        object.__setattr__(self, "name", self.name.strip())

        if self.mode not in _VALID_SCENARIO_MODES:
            raise ValueError(f"mode must be one of {sorted(_VALID_SCENARIO_MODES)}, got {self.mode!r}")

        start_utc = parse_aware_utc(self.start_time, "start_time")
        end_utc = parse_aware_utc(self.end_time, "end_time")
        if end_utc <= start_utc:
            raise ValueError("end_time must be strictly after start_time")
        object.__setattr__(self, "start_time", start_utc)
        object.__setattr__(self, "end_time", end_utc)

        if self.epoch_seconds <= 0:
            raise ValueError("epoch_seconds must be > 0")
        if self.base_events_per_day < 0:
            raise ValueError("base_events_per_day must be >= 0")

        norm_assets = tuple(str(a).strip().upper() for a in self.assets if str(a).strip())
        object.__setattr__(self, "assets", norm_assets)

        norm_pairs = {str(k).strip().upper(): str(v).strip().upper() for k, v in self.archive_pairs.items()}
        object.__setattr__(self, "archive_pairs", norm_pairs)

        norm_fallback: dict[str, Decimal] = {}
        for pair_key, raw_price in self.fallback_prices_usdt.items():
            parsed = parse_decimal_str(raw_price, f"fallback_prices_usdt[{pair_key}]", allow_zero=False)
            if parsed <= Decimal("0"):
                raise ValueError(f"fallback_prices_usdt[{pair_key}] must be > 0")
            norm_fallback[str(pair_key).strip().upper()] = parsed
        object.__setattr__(self, "fallback_prices_usdt", norm_fallback)

    def offset_minutes(self, epoch_time: datetime) -> int:
        ts = parse_aware_utc(epoch_time, "epoch_time")
        return int((ts - self.start_time).total_seconds() // 60)

    def active_shocks(self, epoch_time: datetime) -> list[ScenarioShock]:
        offset_min = self.offset_minutes(epoch_time)
        return [shock for shock in self.shocks if shock.is_active(offset_min)]

    def effective_multipliers(self, epoch_time: datetime) -> tuple[Decimal, Decimal]:
        """Return effective (withdrawal_multiplier, deposit_multiplier) at `epoch_time`."""
        withdrawal_mult = Decimal("1")
        deposit_mult = Decimal("1")
        for shock in self.active_shocks(epoch_time):
            withdrawal_mult *= shock.withdrawal_multiplier
            deposit_mult *= shock.deposit_multiplier
        return withdrawal_mult, deposit_mult

    def frozen_accounts_at(self, epoch_time: datetime) -> frozenset[str]:
        frozen: set[str] = set()
        for shock in self.active_shocks(epoch_time):
            frozen.update(shock.frozen_accounts)
        return frozenset(frozen)

    def is_bank_halted(self, epoch_time: datetime) -> bool:
        return any(shock.bank_transfer_halted for shock in self.active_shocks(epoch_time))

    def total_epochs(self) -> int:
        span_seconds = int((self.end_time - self.start_time).total_seconds())
        return span_seconds // self.epoch_seconds

    def iter_epochs(self, max_epochs: int | None = None) -> Iterator[datetime]:
        count = self.total_epochs()
        if max_epochs is not None:
            if max_epochs < 0:
                raise ValueError("max_epochs must be >= 0")
            count = min(count, max_epochs)
        step = timedelta(seconds=self.epoch_seconds)
        for idx in range(count):
            yield self.start_time + idx * step


@dataclass(frozen=True)
class PriceFrame:
    """Point-in-time market prices for a single simulation epoch."""

    epoch_time: datetime
    prices: dict[tuple[str, str], Decimal]
    derived_pairs: frozenset[tuple[str, str]] = frozenset()
    source: str = "sim_archive"

    def __post_init__(self) -> None:
        object.__setattr__(self, "epoch_time", parse_aware_utc(self.epoch_time, "epoch_time"))
        clean_prices: dict[tuple[str, str], Decimal] = {}
        for (asset, quote), val in self.prices.items():
            parsed = parse_decimal_str(val, f"prices[{asset}/{quote}]", allow_zero=False)
            if parsed <= Decimal("0"):
                raise ValueError(f"Price for {asset}/{quote} must be > 0")
            clean_prices[(str(asset).strip().upper(), str(quote).strip().upper())] = parsed
        object.__setattr__(self, "prices", clean_prices)


@dataclass
class EpochBundle:
    """All events generated for a single simulation epoch across input streams."""

    epoch_time: datetime
    price_events: list[EventEnvelope] = field(default_factory=list)
    transfer_events: list[EventEnvelope] = field(default_factory=list)
    trade_events: list[EventEnvelope] = field(default_factory=list)


@dataclass
class ReplayStats:
    """Execution summary returned by SimulatorRunner.run()."""

    run_id: str
    scenario: str
    mode: str
    seed: int
    epochs_emitted: int = 0
    price_events: int = 0
    transfer_events: int = 0
    trade_events: int = 0
    barriers_emitted: int = 0
    frozen_transfers_initiated: int = 0
    max_watermark_lag_epochs: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "scenario": self.scenario,
            "mode": self.mode,
            "seed": self.seed,
            "epochs_emitted": self.epochs_emitted,
            "price_events": self.price_events,
            "transfer_events": self.transfer_events,
            "trade_events": self.trade_events,
            "barriers_emitted": self.barriers_emitted,
            "frozen_transfers_initiated": self.frozen_transfers_initiated,
            "max_watermark_lag_epochs": self.max_watermark_lag_epochs,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
        }


@runtime_checkable
class PriceSeriesProvider(Protocol):
    """Protocol implemented by cached and synthetic epoch price providers."""

    def get_frame(self, epoch_time: datetime) -> PriceFrame:
        ...


@runtime_checkable
class EpochEventGenerator(Protocol):
    """Protocol implemented by deterministic per-epoch traffic generators."""

    frozen_transfers_initiated: int

    def generate_epoch(
        self,
        epoch_time: datetime,
        price_frame: PriceFrame,
    ) -> EpochBundle:
        ...


def _parse_shock(raw: Mapping[str, Any]) -> ScenarioShock:
    return ScenarioShock(
        label=str(raw["label"]),
        start_offset_minutes=int(raw["start_offset_minutes"]),
        end_offset_minutes=(
            int(raw["end_offset_minutes"])
            if raw.get("end_offset_minutes") is not None
            else None
        ),
        withdrawal_multiplier=raw.get("withdrawal_multiplier", "1"),
        deposit_multiplier=raw.get("deposit_multiplier", "1"),
        frozen_accounts=tuple(raw.get("frozen_accounts") or ()),
        bank_transfer_halted=bool(raw.get("bank_transfer_halted", False)),
        liquidity_spread_multiplier=raw.get("liquidity_spread_multiplier", "1"),
    )


def load_scenario(
    name_or_path: str | Path,
    scenarios_dir: Path | str = DEFAULT_SCENARIOS_DIR,
) -> ScenarioConfig:
    """Load a ScenarioConfig from a scenario name (e.g. 'ftx') or explicit YAML path."""
    candidate = Path(name_or_path)
    if candidate.exists() and candidate.is_file():
        path = candidate
    else:
        raw_name = str(name_or_path).strip()
        filename = raw_name if raw_name.endswith((".yaml", ".yml")) else f"{raw_name}.yaml"
        path = Path(scenarios_dir) / filename

    if not path.exists():
        raise FileNotFoundError(f"Scenario YAML not found: {path}")

    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_shocks = data.get("shocks") or []
    shocks = tuple(_parse_shock(item) for item in raw_shocks)

    return ScenarioConfig(
        name=str(data.get("name") or path.stem),
        description=str(data.get("description") or ""),
        mode=str(data["mode"]),  # type: ignore[arg-type]
        start_time=data["start_time"],
        end_time=data["end_time"],
        epoch_seconds=int(data.get("epoch_seconds", 60)),
        assets=tuple(data.get("assets") or ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT", "TRY")),
        archive_pairs=dict(data.get("archive_pairs") or {}),
        fallback_prices_usdt=dict(data.get("fallback_prices_usdt") or {}),
        base_events_per_day=int(data.get("base_events_per_day", 10000)),
        shocks=shocks,
    )
