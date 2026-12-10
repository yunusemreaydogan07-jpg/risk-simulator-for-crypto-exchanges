"""Limit definitions (``config/limits.yaml``) and pure evaluation rules (FR-6.1, ADR-0004).

Everything here is deterministic and Decimal-only:

* ``load_limits_config`` validates the YAML (unique ids, threshold order per direction,
  action types, approval-requiring actions only under ``red``).
* ``observe`` extracts one limit's value from a ``metrics`` message payload
  (``payload.metrics.<kind>.<dotted.path>``, optional denominator) together with its
  staleness. Missing values return ``None`` -> the caller must not transition.
* ``classify`` maps a value to a colour with hysteresis on improvement and the
  "stale may worsen, never improve" rule (SYSTEM_DESIGN §2.6).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIMITS_CONFIG_PATH = REPO_ROOT / "config" / "limits.yaml"

Colour = Literal["GREEN", "YELLOW", "RED"]
Direction = Literal["above", "below", "flag"]
ActionType = Literal["alert", "hedge_suggestion", "withdrawal_slowdown", "stop_new_transfers"]

COLOURS: tuple[Colour, ...] = ("GREEN", "YELLOW", "RED")
SEVERITY: dict[str, int] = {"GREEN": 0, "YELLOW": 1, "RED": 2}
ACTION_TYPES: frozenset[str] = frozenset(
    {"alert", "hedge_suggestion", "withdrawal_slowdown", "stop_new_transfers"}
)
# Only alerts run automatically; everything that would move money or limit customers
# needs a human decision (ADR-0004, NFR-9).
AUTOMATIC_ACTION_TYPES: frozenset[str] = frozenset({"alert"})
MESSAGE_KIND = "_message"
_ZERO = Decimal("0")


class LimitConfigError(ValueError):
    """Invalid `config/limits.yaml`."""


def severity(colour: str) -> int:
    return SEVERITY[colour]


def worst(a: str, b: str) -> str:
    return a if SEVERITY[a] >= SEVERITY[b] else b


def _dec(value: Any, where: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise LimitConfigError(f"{where}: use a decimal string, not {type(value).__name__}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise LimitConfigError(f"{where}: invalid decimal {value!r}") from exc
    if not d.is_finite():
        raise LimitConfigError(f"{where}: must be finite")
    return d


@dataclass(frozen=True)
class MetricRef:
    """``kind`` + dotted ``path`` into ``metrics[kind]`` (or the message for ``_message``)."""

    kind: str
    path: str

    @property
    def ref(self) -> str:
        return f"{self.kind}.{self.path}"


@dataclass(frozen=True)
class MetricSpec:
    numerator: MetricRef
    denominator: MetricRef | None = None

    @property
    def kind(self) -> str:
        return self.numerator.kind

    @property
    def path(self) -> str:
        if self.denominator is None:
            return self.numerator.path
        return f"{self.numerator.path}/{self.denominator.ref}"

    @property
    def kinds(self) -> tuple[str, ...]:
        ks = [self.numerator.kind]
        if self.denominator is not None and self.denominator.kind not in ks:
            ks.append(self.denominator.kind)
        return tuple(ks)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.numerator.kind, "path": self.numerator.path}
        if self.denominator is not None:
            d["denominator"] = {"kind": self.denominator.kind, "path": self.denominator.path}
        return d


@dataclass(frozen=True)
class ActionSpec:
    key: str
    type: str
    template: str
    target: str | None = None
    target_from: str | None = None

    @property
    def requires_approval(self) -> bool:
        return self.type not in AUTOMATIC_ACTION_TYPES

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "type": self.type,
            "requires_approval": self.requires_approval,
            "template": self.template,
            "target": self.target,
            "target_from": self.target_from,
        }


@dataclass(frozen=True)
class LimitSpec:
    id: str
    description: str
    metric: MetricSpec
    direction: Direction
    yellow: Decimal | None
    red: Decimal | None
    owner: str
    hysteresis: Decimal = _ZERO
    flag_state: Colour = "YELLOW"
    actions: Mapping[str, tuple[ActionSpec, ...]] = field(default_factory=dict)

    def threshold(self, colour: str) -> Decimal | None:
        if colour == "YELLOW":
            return self.yellow
        if colour == "RED":
            return self.red
        return None

    def actions_for(self, colour: str) -> tuple[ActionSpec, ...]:
        return tuple(self.actions.get(colour, ()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "metric": self.metric.to_dict(),
            "direction": self.direction,
            "thresholds": {
                "yellow": None if self.yellow is None else str(self.yellow),
                "red": None if self.red is None else str(self.red),
            },
            "flag_state": self.flag_state if self.direction == "flag" else None,
            "hysteresis": str(self.hysteresis),
            "owner": self.owner,
            "actions": {
                c.lower(): [a.to_dict() for a in self.actions_for(c)] for c in ("YELLOW", "RED")
            },
        }


@dataclass(frozen=True)
class LimitsConfig:
    version: str
    limits: tuple[LimitSpec, ...]

    def by_id(self) -> dict[str, LimitSpec]:
        return {lim.id: lim for lim in self.limits}

    def get(self, limit_id: str) -> LimitSpec | None:
        return self.by_id().get(limit_id)


def _metric_ref(raw: Any, where: str) -> MetricRef:
    if not isinstance(raw, Mapping):
        raise LimitConfigError(f"{where}: must be a mapping with kind/path")
    kind = str(raw.get("kind") or "").strip()
    path = str(raw.get("path") or "").strip()
    if not kind or not path:
        raise LimitConfigError(f"{where}: kind and path are required")
    return MetricRef(kind=kind, path=path)


def _parse_limit(raw: Mapping[str, Any], default_hysteresis: Decimal) -> LimitSpec:
    lid = str(raw.get("id") or "").strip()
    if not lid:
        raise LimitConfigError("limit without id")
    metric_raw = raw.get("metric")
    num = _metric_ref(metric_raw, f"{lid}.metric")
    den = None
    if isinstance(metric_raw, Mapping) and metric_raw.get("denominator") is not None:
        den = _metric_ref(metric_raw["denominator"], f"{lid}.metric.denominator")
    direction = str(raw.get("direction") or "").strip()
    if direction not in ("above", "below", "flag"):
        raise LimitConfigError(f"{lid}: direction must be above|below|flag")
    owner = str(raw.get("owner") or "").strip()
    if not owner:
        raise LimitConfigError(f"{lid}: owner (sorumlu kişi) is required")

    yellow = red = None
    flag_state = str(raw.get("flag_state") or "YELLOW").strip().upper()
    if direction == "flag":
        if flag_state not in ("YELLOW", "RED"):
            raise LimitConfigError(f"{lid}: flag_state must be YELLOW or RED")
        if den is not None:
            raise LimitConfigError(f"{lid}: flag limits cannot have a denominator")
    else:
        th = raw.get("thresholds") or {}
        if "yellow" not in th or "red" not in th:
            raise LimitConfigError(f"{lid}: thresholds.yellow and thresholds.red are required")
        yellow = _dec(th["yellow"], f"{lid}.thresholds.yellow")
        red = _dec(th["red"], f"{lid}.thresholds.red")
        if direction == "above" and not yellow < red:
            raise LimitConfigError(f"{lid}: direction above requires yellow < red")
        if direction == "below" and not yellow > red:
            raise LimitConfigError(f"{lid}: direction below requires yellow > red")

    hysteresis = (
        _dec(raw["hysteresis"], f"{lid}.hysteresis")
        if raw.get("hysteresis") is not None
        else default_hysteresis
    )
    if not (_ZERO <= hysteresis < Decimal("1")):
        raise LimitConfigError(f"{lid}: hysteresis must be in [0, 1)")

    actions: dict[str, tuple[ActionSpec, ...]] = {}
    raw_actions = raw.get("actions") or {}
    if not isinstance(raw_actions, Mapping):
        raise LimitConfigError(f"{lid}.actions must be a mapping yellow/red -> list")
    for level, items in raw_actions.items():
        colour = str(level).strip().upper()
        if colour not in ("YELLOW", "RED"):
            raise LimitConfigError(f"{lid}.actions: unknown level {level!r}")
        specs: list[ActionSpec] = []
        keys: set[str] = set()
        for item in items or []:
            key = str(item.get("key") or item.get("type") or "").strip()
            atype = str(item.get("type") or "").strip()
            if atype not in ACTION_TYPES:
                raise LimitConfigError(f"{lid}.actions.{level}: unknown action type {atype!r}")
            if key in keys:
                raise LimitConfigError(f"{lid}.actions.{level}: duplicate action key {key!r}")
            keys.add(key)
            if "requires_approval" in item and bool(item["requires_approval"]) != (
                atype not in AUTOMATIC_ACTION_TYPES
            ):
                raise LimitConfigError(
                    f"{lid}.{key}: requires_approval is fixed by type (only alerts are automatic)"
                )
            if colour != "RED" and atype not in AUTOMATIC_ACTION_TYPES:
                raise LimitConfigError(
                    f"{lid}.{key}: approval-requiring actions are only allowed under red"
                )
            template = str(item.get("template") or "").strip()
            if not template:
                raise LimitConfigError(f"{lid}.{key}: template is required")
            specs.append(
                ActionSpec(
                    key=key,
                    type=atype,
                    template=template,
                    target=(str(item["target"]).strip() if item.get("target") else None),
                    target_from=(
                        str(item["target_from"]).strip() if item.get("target_from") else None
                    ),
                )
            )
        actions[colour] = tuple(specs)

    return LimitSpec(
        id=lid,
        description=str(raw.get("description") or "").strip(),
        metric=MetricSpec(numerator=num, denominator=den),
        direction=direction,  # type: ignore[arg-type]
        yellow=yellow,
        red=red,
        owner=owner,
        hysteresis=hysteresis,
        flag_state=flag_state,  # type: ignore[arg-type]
        actions=actions,
    )


def parse_limits_config(data: Mapping[str, Any]) -> LimitsConfig:
    defaults = data.get("defaults") or {}
    default_h = _dec(defaults.get("hysteresis", "0"), "defaults.hysteresis")
    limits = tuple(_parse_limit(raw, default_h) for raw in (data.get("limits") or []))
    ids = [lim.id for lim in limits]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise LimitConfigError(f"duplicate limit ids: {dupes}")
    return LimitsConfig(
        version=str(data.get("version") or "1.0"),
        limits=tuple(sorted(limits, key=lambda lim: lim.id)),
    )


def load_limits_config(path: Path | str = DEFAULT_LIMITS_CONFIG_PATH) -> LimitsConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return parse_limits_config(data)


# ---------------------------------------------------------------------------
# Value extraction
# ---------------------------------------------------------------------------


def resolve_path(obj: Any, path: str) -> Any:
    """Follow a dotted path through nested mappings; None when any hop is missing."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    return cur


def to_decimal(value: Any) -> Decimal | None:
    """Decimal from a Decimal/int/decimal string; None for missing/unparseable/float/bool."""
    if value is None or isinstance(value, bool) or isinstance(value, float):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _kind_payload(message: Mapping[str, Any], kind: str) -> Mapping[str, Any] | None:
    if kind == MESSAGE_KIND:
        return message
    metrics = message.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    payload = metrics.get(kind)
    return payload if isinstance(payload, Mapping) else None


def _kind_stale_inputs(message: Mapping[str, Any], kind: str) -> set[str] | None:
    """Stale inputs of one metric family (None if the family does not report staleness)."""
    if kind == MESSAGE_KIND:
        return set()
    payload = _kind_payload(message, kind)
    if payload is None:
        return None
    raw = payload.get("stale_inputs")
    if isinstance(raw, (list, tuple, set, frozenset)):
        out = {str(x) for x in raw}
        if not out and payload.get("stale") is True:
            out = {f"{kind}:stale"}
        return out
    if isinstance(payload.get("stale"), bool):
        return {f"{kind}:stale"} if payload["stale"] else set()
    return None


@dataclass(frozen=True)
class Observation:
    """One limit's value extracted from one `metrics` message."""

    value: Decimal | None
    stale_inputs: frozenset[str]
    infinite: bool = False  # ratio with denominator <= 0 and positive numerator
    flag: bool | None = None

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    @property
    def present(self) -> bool:
        return self.value is not None or self.infinite or self.flag is not None


def observe(spec: LimitSpec, message: Mapping[str, Any]) -> Observation | None:
    """Extract the limit's value from a `metrics` payload; None when the metric is missing.

    Staleness = stale inputs of every metric family the value depends on; a family that
    does not report its own staleness falls back to the message-level `stale_inputs`.
    """
    stale: set[str] = set()
    for kind in spec.metric.kinds:
        if _kind_payload(message, kind) is None:
            return None
        ks = _kind_stale_inputs(message, kind)
        if ks is None:
            raw = message.get("stale_inputs") or []
            ks = {str(x) for x in raw} if isinstance(raw, (list, tuple)) else set()
        stale |= ks

    num_raw = resolve_path(_kind_payload(message, spec.metric.numerator.kind), spec.metric.numerator.path)
    if spec.direction == "flag":
        if not isinstance(num_raw, bool):
            return None
        return Observation(value=Decimal(int(num_raw)), stale_inputs=frozenset(stale), flag=num_raw)

    num = to_decimal(num_raw)
    if num is None:
        return None
    den_ref = spec.metric.denominator
    if den_ref is None:
        return Observation(value=num, stale_inputs=frozenset(stale))
    den = to_decimal(resolve_path(_kind_payload(message, den_ref.kind), den_ref.path))
    if den is None:
        return None
    if den <= _ZERO:
        if num > _ZERO:
            return Observation(value=None, stale_inputs=frozenset(stale), infinite=True)
        return None  # 0 / non-positive: undefined, treat as missing
    return Observation(value=num / den, stale_inputs=frozenset(stale))


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _raw_colour(spec: LimitSpec, value: Decimal, yellow: Decimal, red: Decimal) -> str:
    if spec.direction == "above":
        if value >= red:
            return "RED"
        if value >= yellow:
            return "YELLOW"
        return "GREEN"
    if value <= red:
        return "RED"
    if value <= yellow:
        return "YELLOW"
    return "GREEN"


def raw_colour(spec: LimitSpec, obs: Observation) -> str:
    """Colour from the raw thresholds (no hysteresis, no staleness rule)."""
    if spec.direction == "flag":
        return spec.flag_state if obs.flag else "GREEN"
    if obs.infinite:
        return "RED" if spec.direction == "above" else "GREEN"
    assert obs.value is not None and spec.yellow is not None and spec.red is not None
    return _raw_colour(spec, obs.value, spec.yellow, spec.red)


def _relaxed(spec: LimitSpec, t: Decimal) -> Decimal:
    band = abs(t) * spec.hysteresis
    return t - band if spec.direction == "above" else t + band


@dataclass(frozen=True)
class Classification:
    colour: str
    raw: str
    held_by_stale: bool = False
    held_by_hysteresis: bool = False


def classify(spec: LimitSpec, obs: Observation, current: str) -> Classification:
    """New colour for `obs` given the `current` colour.

    * Worsening (raw colour more severe than current): immediate, also with stale data.
    * Improving: thresholds are relaxed by the hysteresis band, i.e. the value must clear
      a boundary by `hysteresis x |threshold|` before the colour drops below it.
    * A stale observation never improves the colour (SYSTEM_DESIGN §2.6).
    """
    raw = raw_colour(spec, obs)
    if severity(raw) >= severity(current):
        return Classification(colour=raw, raw=raw)
    if obs.stale:
        return Classification(colour=current, raw=raw, held_by_stale=True)
    if spec.direction == "flag" or obs.value is None or spec.hysteresis == _ZERO:
        return Classification(colour=raw, raw=raw)
    assert spec.yellow is not None and spec.red is not None
    relaxed = _raw_colour(spec, obs.value, _relaxed(spec, spec.yellow), _relaxed(spec, spec.red))
    colour = relaxed if severity(relaxed) < severity(current) else current
    # never better than the raw colour, never worse than current
    if severity(colour) < severity(raw):
        colour = raw
    return Classification(colour=colour, raw=raw, held_by_hysteresis=colour != raw)


def crossed_threshold(spec: LimitSpec, previous: str, new: str) -> Decimal | None:
    """Boundary associated with a transition: the new colour's threshold when worsening,
    the left colour's threshold when improving (None for flags)."""
    if spec.direction == "flag":
        return None
    if severity(new) > severity(previous):
        return spec.threshold(new)
    return spec.threshold(previous)
