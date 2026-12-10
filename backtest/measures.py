"""Pure alarm-timing and exposure measurements over replay output (FR-9.1, NFR-10).

Inputs are plain records collected by `backtest.replay`:

* `AlarmEvent`: one limit colour transition from the limit-engine (`limit_breaches`).
* `SeriesPoint`: per-epoch metric values (`None` when the metric was not computed in that
  epoch, e.g. hourly stress / VaR).

Everything is a deterministic function of those records; times are `as_of` (event time).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

SEVERITY: dict[str, int] = {"GREEN": 0, "YELLOW": 1, "RED": 2}
HOUR = Decimal("3600")
WEEK_HOURS = Decimal("168")


@dataclass(frozen=True)
class AlarmEvent:
    as_of: datetime
    limit_id: str
    previous_state: str
    new_state: str
    value: Decimal | None = None
    threshold: Decimal | None = None

    @property
    def worsened(self) -> bool:
        return SEVERITY[self.new_state] > SEVERITY[self.previous_state]

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "limit_id": self.limit_id,
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "value": None if self.value is None else str(self.value),
            "threshold": None if self.threshold is None else str(self.threshold),
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> AlarmEvent:
        return cls(
            as_of=datetime.fromisoformat(d["as_of"]),
            limit_id=d["limit_id"],
            previous_state=d["previous_state"],
            new_state=d["new_state"],
            value=None if d.get("value") is None else Decimal(d["value"]),
            threshold=None if d.get("threshold") is None else Decimal(d["threshold"]),
        )


@dataclass(frozen=True)
class SeriesPoint:
    as_of: datetime
    values: Mapping[str, Decimal | None] = field(default_factory=dict)

    def get(self, key: str) -> Decimal | None:
        return self.values.get(key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            **{k: (None if v is None else str(v)) for k, v in sorted(self.values.items())},
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> SeriesPoint:
        return cls(
            as_of=datetime.fromisoformat(d["as_of"]),
            values={
                k: (None if v is None else Decimal(v)) for k, v in d.items() if k != "as_of"
            },
        )


# --------------------------------------------------------------------------------------
# First alarms and lead times
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FirstAlarm:
    limit_id: str  # "*" = overall
    colour: str  # YELLOW (= first time >= YELLOW) | RED
    as_of: datetime
    value: Decimal | None
    at_start: bool  # already active at the first evaluated epoch (pre-existing condition)


def first_alarms(
    events: Iterable[AlarmEvent],
    *,
    start: datetime | None = None,
    exclude: Iterable[str] = (),
) -> dict[str, dict[str, FirstAlarm]]:
    """First time each limit reached >= YELLOW and RED; key "*" = across all limits.

    `start` is the first evaluated `as_of`: alarms raised there are flagged `at_start`.
    Limits in `exclude` (e.g. data-quality flags) are ignored for the overall "*".
    """
    excluded = set(exclude)
    out: dict[str, dict[str, FirstAlarm]] = {}
    for ev in sorted(events, key=lambda e: (e.as_of, e.limit_id)):
        if not ev.worsened:
            continue
        sev = SEVERITY[ev.new_state]
        targets = [ev.limit_id] + ([] if ev.limit_id in excluded else ["*"])
        for key in targets:
            slot = out.setdefault(key, {})
            for colour in ("YELLOW", "RED"):
                if sev >= SEVERITY[colour] and colour not in slot:
                    slot[colour] = FirstAlarm(
                        limit_id=key,
                        colour=colour,
                        as_of=ev.as_of,
                        value=ev.value,
                        at_start=start is not None and ev.as_of <= start,
                    )
    return out


def first_alarm_after_start(
    events: Iterable[AlarmEvent], colour: str, *, start: datetime, exclude: Iterable[str] = ()
) -> AlarmEvent | None:
    """First worsening transition to >= `colour` strictly after `start` (new episodes only)."""
    excluded = set(exclude)
    for ev in sorted(events, key=lambda e: (e.as_of, e.limit_id)):
        if ev.limit_id in excluded or not ev.worsened or ev.as_of <= start:
            continue
        if SEVERITY[ev.new_state] >= SEVERITY[colour]:
            return ev
    return None


def lead_hours(alarm_time: datetime | None, reference: datetime | None) -> Decimal | None:
    """Hours by which the alarm precedes the reference (negative = after)."""
    if alarm_time is None or reference is None:
        return None
    return (Decimal(int((reference - alarm_time).total_seconds())) / HOUR).quantize(
        Decimal("0.01")
    )


# --------------------------------------------------------------------------------------
# False alarms (normal days)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FalseAlarmStats:
    alarms: int  # GREEN -> YELLOW/RED transitions (new alarm episodes)
    escalations: int  # any worsening transition (incl. YELLOW -> RED)
    simulated_hours: Decimal
    per_week: Decimal
    by_limit: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "alarms": self.alarms,
            "escalations": self.escalations,
            "simulated_hours": str(self.simulated_hours),
            "per_week": str(self.per_week),
            "by_limit": dict(sorted(self.by_limit.items())),
        }


def false_alarms(
    events: Iterable[AlarmEvent],
    *,
    simulated_hours: Decimal,
    exclude: Iterable[str] = (),
) -> FalseAlarmStats:
    """On a normal (no-crisis) run every new alarm episode is a false alarm.

    Scaled to a week: ``alarms × 168 / simulated_hours`` (NFR-10 target ≤ 3/week).
    """
    excluded = set(exclude)
    alarms = 0
    escalations = 0
    by_limit: dict[str, int] = {}
    for ev in events:
        if ev.limit_id in excluded or not ev.worsened:
            continue
        escalations += 1
        if ev.previous_state == "GREEN":
            alarms += 1
            by_limit[ev.limit_id] = by_limit.get(ev.limit_id, 0) + 1
    per_week = (
        (Decimal(alarms) * WEEK_HOURS / simulated_hours).quantize(Decimal("0.01"))
        if simulated_hours > 0
        else Decimal("0")
    )
    return FalseAlarmStats(alarms, escalations, simulated_hours, per_week, by_limit)


# --------------------------------------------------------------------------------------
# Worst moments
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Extremum:
    key: str
    kind: str  # max | min
    value: Decimal | None
    as_of: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "value": None if self.value is None else str(self.value),
            "as_of": None if self.as_of is None else self.as_of.isoformat(),
        }


WORST_KEYS: tuple[tuple[str, str], ...] = (
    ("cp_max_exposure_to_equity", "max"),
    ("lcr", "min"),
    ("stress_loss_to_equity", "max"),
    ("stress_full_loss_to_equity", "max"),
    ("house_equity_try", "min"),
    ("es_to_equity", "max"),
)


def extremum(series: Sequence[SeriesPoint], key: str, kind: str) -> Extremum:
    best: tuple[Decimal, datetime] | None = None
    for p in series:
        v = p.get(key)
        if v is None:
            continue
        if best is None or (v > best[0] if kind == "max" else v < best[0]):
            best = (v, p.as_of)
    return Extremum(key, kind, best[0] if best else None, best[1] if best else None)


def worst_moments(series: Sequence[SeriesPoint]) -> dict[str, Extremum]:
    return {k: extremum(series, k, kind) for k, kind in WORST_KEYS}


def value_at(series: Sequence[SeriesPoint], key: str, at: datetime) -> Decimal | None:
    """Last non-null value of `key` at or before `at`."""
    last: Decimal | None = None
    for p in series:
        if p.as_of > at:
            break
        v = p.get(key)
        if v is not None:
            last = v
    return last
