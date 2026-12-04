"""Idempotent genesis seed loader for DemoBorsa's initial balance sheet."""

from __future__ import annotations

import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from ledger.exceptions import InvalidPostingError
from ledger.models import AccountSpec, JournalEntrySpec, PostingSpec, RecordResult
from ledger.repository import LedgerRepository


def load_seed(
    repo: LedgerRepository,
    seed_path: Path | str = "seed.yaml",
) -> tuple[RecordResult, dict[str, Decimal]]:
    """Initialize schema, upsert accounts, record genesis postings, and return TRY valuation summary."""
    path = Path(seed_path)
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))

    repo.init_schema()

    for raw_account in data.get("accounts", []):
        repo.upsert_account(
            AccountSpec(
                code=raw_account["code"],
                name=raw_account["name"],
                account_type=raw_account["account_type"],
                category=raw_account["category"],
                access_tier=raw_account["access_tier"],
                is_counterparty=bool(raw_account.get("is_counterparty", False)),
                description=str(raw_account.get("description", "")),
            )
        )

    raw_event_time = data["seed_event_time"]
    if isinstance(raw_event_time, datetime):
        seed_dt = raw_event_time
    elif isinstance(raw_event_time, str):
        seed_dt = datetime.fromisoformat(raw_event_time)
    else:
        raise InvalidPostingError(
            f"Unsupported seed_event_time type: {type(raw_event_time).__name__}"
        )

    if seed_dt.tzinfo is None or seed_dt.utcoffset() is None:
        raise InvalidPostingError("seed_event_time must be timezone-aware")

    postings = [
        PostingSpec(
            account_code=raw_posting["account_code"],
            asset=raw_posting["asset"],
            amount=raw_posting["amount"],
        )
        for raw_posting in data["initial_postings"]
    ]

    exchange_name = str(data.get("exchange_name", "DemoBorsa"))
    result = repo.record_entry(
        JournalEntrySpec(
            idempotency_key=data["idempotency_key"],
            entry_type="genesis_seed",
            event_time=seed_dt,
            postings=postings,
            description=f"{exchange_name} genesis balance sheet seed",
            metadata={
                "version": str(data.get("version", "1.0")),
                "exchange_name": exchange_name,
                "base_currency": str(data.get("base_currency", "TRY")),
                "seed_file": path.name,
            },
        )
    )

    raw_prices: dict[str, Any] = data.get("reference_prices_try", {})
    prices_try: dict[str, Decimal] = {}
    for asset_code, raw_price in raw_prices.items():
        if isinstance(raw_price, (bool, float)):
            raise InvalidPostingError(
                f"Reference price for {asset_code!r} must be Decimal, int, or str"
            )
        prices_try[str(asset_code).strip().upper()] = Decimal(str(raw_price))

    balances = repo.get_balances()
    net_positions = repo.get_net_open_positions()

    total_assets_try = Decimal("0")
    customer_liabilities_try = Decimal("0")
    house_equity_try = Decimal("0")
    per_account_try: dict[str, Decimal] = {}

    for balance in balances:
        if balance.asset not in prices_try:
            raise InvalidPostingError(
                f"Missing reference TRY price for asset '{balance.asset}'"
            )
        value_try = balance.normal_balance * prices_try[balance.asset]
        account_key = f"account_{balance.account_code}_try"
        per_account_try[account_key] = (
            per_account_try.get(account_key, Decimal("0")) + value_try
        )

        if balance.account_type == "asset":
            total_assets_try += value_try
        elif balance.account_type == "liability":
            customer_liabilities_try += value_try
        elif balance.account_type == "equity":
            house_equity_try += value_try

    net_open_positions_try = Decimal("0")
    per_asset_net_try: dict[str, Decimal] = {}
    for asset_code, qty in net_positions.items():
        if asset_code not in prices_try:
            raise InvalidPostingError(
                f"Missing reference TRY price for asset '{asset_code}'"
            )
        net_try = qty * prices_try[asset_code]
        net_open_positions_try += net_try
        per_asset_net_try[f"net_position_{asset_code}_try"] = net_try

    summary: dict[str, Decimal] = {
        "total_assets_try": total_assets_try,
        "customer_liabilities_try": customer_liabilities_try,
        "house_equity_try": house_equity_try,
        "net_open_positions_try": net_open_positions_try,
        **per_asset_net_try,
        **per_account_try,
    }

    return result, summary


def main() -> None:
    """CLI entrypoint to load seed.yaml into the configured PostgreSQL ledger."""
    seed_file = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("seed.yaml")
    if not seed_file.exists():
        print(f"Seed file not found: {seed_file}", file=sys.stderr)
        sys.exit(1)

    repo = LedgerRepository()
    result, summary = load_seed(repo, seed_file)
    print(
        f"Seed loaded: entry_id={result.entry_id}, created={result.created}, "
        f"key={result.idempotency_key}, event_time={result.event_time.isoformat()}"
    )
    for key, val in summary.items():
        print(f"  {key}: {val:,.2f} TRY")


if __name__ == "__main__":
    main()
