"""Typed data models and input validation for the DemoBorsa ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from ledger.exceptions import InvalidPostingError

AccountType = Literal["asset", "liability", "equity"]
_VALID_ACCOUNT_TYPES: frozenset[str] = frozenset({"asset", "liability", "equity"})


def _parse_decimal_amount(value: Any) -> Decimal:
    """Validate and coerce a posting amount into a finite non-zero Decimal."""
    if isinstance(value, bool):
        raise InvalidPostingError("Posting amount cannot be a boolean")
    if isinstance(value, float):
        raise InvalidPostingError(
            "Float posting amounts are not allowed; use Decimal, int, or str"
        )

    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise InvalidPostingError("Posting amount string cannot be empty")
        try:
            parsed = Decimal(stripped)
        except InvalidOperation as exc:
            raise InvalidPostingError(f"Invalid decimal amount: {value!r}") from exc
    else:
        raise InvalidPostingError(
            f"Unsupported posting amount type: {type(value).__name__}"
        )

    if not parsed.is_finite():
        raise InvalidPostingError(f"Posting amount must be finite, got {value!r}")
    if parsed == Decimal("0"):
        raise InvalidPostingError("Posting amount cannot be zero")

    return parsed


def _require_non_empty_str(value: Any, field_name: str, exc_cls: type[Exception]) -> str:
    """Validate that a field is a non-empty string and return it stripped."""
    if not isinstance(value, str) or not value.strip():
        raise exc_cls(f"{field_name} must be a non-empty string")
    return value.strip()


@dataclass
class AccountSpec:
    """Specification for creating or updating a chart-of-accounts record."""

    code: str
    name: str
    account_type: AccountType
    category: str
    access_tier: str
    is_counterparty: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        self.code = _require_non_empty_str(self.code, "code", ValueError)
        self.name = _require_non_empty_str(self.name, "name", ValueError)
        if self.account_type not in _VALID_ACCOUNT_TYPES:
            raise ValueError(
                f"account_type must be one of {sorted(_VALID_ACCOUNT_TYPES)}, "
                f"got {self.account_type!r}"
            )
        self.category = _require_non_empty_str(self.category, "category", ValueError)
        self.access_tier = _require_non_empty_str(
            self.access_tier, "access_tier", ValueError
        )
        if not isinstance(self.is_counterparty, bool):
            raise ValueError("is_counterparty must be a boolean")
        if self.description is None:
            self.description = ""
        elif not isinstance(self.description, str):
            raise ValueError("description must be a string")


@dataclass
class PostingSpec:
    """A single double-entry leg in native asset units."""

    account_code: str
    asset: str
    amount: Decimal

    def __post_init__(self) -> None:
        self.account_code = _require_non_empty_str(
            self.account_code, "account_code", InvalidPostingError
        )
        raw_asset = _require_non_empty_str(
            self.asset, "asset", InvalidPostingError
        )
        self.asset = raw_asset.upper()
        self.amount = _parse_decimal_amount(self.amount)


@dataclass
class JournalEntrySpec:
    """Specification for an atomic, idempotent multi-leg journal entry."""

    idempotency_key: str
    entry_type: str
    event_time: datetime
    postings: list[PostingSpec]
    description: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.idempotency_key = _require_non_empty_str(
            self.idempotency_key, "idempotency_key", InvalidPostingError
        )
        self.entry_type = _require_non_empty_str(
            self.entry_type, "entry_type", InvalidPostingError
        )
        if (
            not isinstance(self.event_time, datetime)
            or self.event_time.tzinfo is None
            or self.event_time.utcoffset() is None
        ):
            raise InvalidPostingError("event_time must be a timezone-aware datetime")

        if not isinstance(self.postings, list):
            self.postings = list(self.postings)
        for posting in self.postings:
            if not isinstance(posting, PostingSpec):
                raise InvalidPostingError(
                    f"All postings must be PostingSpec instances, got {type(posting).__name__}"
                )

        if self.description is None:
            self.description = ""
        elif not isinstance(self.description, str):
            raise InvalidPostingError("description must be a string")

        if self.metadata is None:
            self.metadata = {}
        elif not isinstance(self.metadata, dict):
            raise InvalidPostingError("metadata must be a dict")


@dataclass
class RecordResult:
    """Outcome of recording a journal entry in the ledger."""

    entry_id: int
    created: bool
    idempotency_key: str
    event_time: datetime


@dataclass
class AccountBalance:
    """Aggregated balance for an account and asset pair."""

    account_code: str
    account_name: str
    account_type: str
    category: str
    access_tier: str
    is_counterparty: bool
    asset: str
    signed_balance: Decimal
    normal_balance: Decimal
