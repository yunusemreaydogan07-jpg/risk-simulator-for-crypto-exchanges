"""Custom exception hierarchy for the DemoBorsa double-entry ledger."""


class LedgerError(Exception):
    """Base exception for all ledger errors."""


class UnbalancedEntryError(LedgerError):
    """Raised when a journal entry fails per-asset zero-sum conservation."""


class InvalidPostingError(LedgerError):
    """Raised when a posting, timestamp, or entry specification is invalid."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency key is reused with different entry details."""
