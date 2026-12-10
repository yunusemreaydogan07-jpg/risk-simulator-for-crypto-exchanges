"""Counterparty exposure and concentration (FR-5.3; SYSTEM_DESIGN §2.4, §2.6; RFC §5 note).

Pure, Decimal-only computation over in-memory ledger balances and one valuation snapshot:

* **Exposure per counterparty**, grouped by ``COALESCE(counterparty_ref, code)``. Money in
  ``assets:in_transit:<ref>`` is attributed to its risk owner (``counterparty_ref``), so when
  FTX freezes a withdrawal the FTX exposure does *not* fall on paper (Akış C).
  ``assets:in_transit:self`` (no risk owner) is never a counterparty.
* **Category breakdown** (``bank``, ``qualified_custodian``, ``market_maker``,
  ``offshore_exchange``) taken from the owner account's ``category``.
* **Largest counterparty share of total assets** (the naive 25 % rule the RFC warns about).
* **Exposure / house equity** per counterparty (Basel *Large Exposures* style): on the seed
  balance sheet FTX = 192.5 mn TL = **2.48x** the 77.75 mn TL house equity although it is only
  9.08 % of total assets.
* **HHI** over counterparty exposure (shares of total counterparty exposure) and over all
  asset locations (shares of total assets; in_transit grouped by risk owner, own in-transit
  as its own bucket).

Staleness: each counterparty carries the stale inputs of the assets it holds; the
family-level ``stale_inputs`` is the snapshot's, because shares, HHI and the equity
denominator depend on every price (SYSTEM_DESIGN §2.6 propagation).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from valuation.models import AccountBalanceState, ValuationSnapshot

if TYPE_CHECKING:  # pragma: no cover
    from risk.engine import MetricContext, MetricOutput

BASE_CURRENCY = "TRY"
IN_TRANSIT_CATEGORY = "in_transit"
UNKNOWN_CATEGORY = "unknown"
HHI_POINTS_SCALE = Decimal("10000")
_ZERO = Decimal("0")
_ONE = Decimal("1")


def _ratio(num: Decimal, den: Decimal) -> Decimal | None:
    return None if den <= _ZERO else num / den


def _opt(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def hhi(values: Iterable[Decimal]) -> Decimal | None:
    """Herfindahl–Hirschman index (0..1] of non-negative exposures; None if total <= 0."""
    vals = [v for v in values if v > _ZERO]
    total = sum(vals, _ZERO)
    if total <= _ZERO:
        return None
    return sum(((v / total) ** 2 for v in vals), _ZERO)


@dataclass(frozen=True)
class CounterpartyExposure:
    """Exposure to one risk owner (`COALESCE(counterparty_ref, code)`)."""

    counterparty: str
    category: str
    exposure_try: Decimal
    in_transit_try: Decimal
    by_location: dict[str, Decimal]
    by_asset: dict[str, Decimal]
    share_of_total_assets: Decimal | None
    share_of_counterparty_exposure: Decimal | None
    exposure_to_equity: Decimal | None
    stale_inputs: frozenset[str] = field(default_factory=frozenset)

    def to_dict(self) -> dict[str, Any]:
        return {
            "counterparty": self.counterparty,
            "category": self.category,
            "exposure_try": str(self.exposure_try),
            "in_transit_try": str(self.in_transit_try),
            "by_location": {k: str(v) for k, v in sorted(self.by_location.items())},
            "by_asset": {k: str(v) for k, v in sorted(self.by_asset.items())},
            "share_of_total_assets": _opt(self.share_of_total_assets),
            "share_of_counterparty_exposure": _opt(self.share_of_counterparty_exposure),
            "exposure_to_equity": _opt(self.exposure_to_equity),
            "stale": bool(self.stale_inputs),
            "stale_inputs": sorted(self.stale_inputs),
        }


@dataclass(frozen=True)
class CounterpartyReport:
    """Counterparty exposure and concentration at one epoch (kind ``counterparty``)."""

    total_assets_try: Decimal
    house_equity_try: Decimal
    counterparties: dict[str, CounterpartyExposure]
    by_category: dict[str, dict[str, Any]]
    total_counterparty_exposure_try: Decimal
    max_exposure_counterparty: str | None
    max_exposure_try: Decimal
    max_share_of_total_assets: Decimal | None
    max_exposure_to_equity: Decimal | None
    hhi: Decimal | None
    hhi_all_locations: Decimal | None
    stale_inputs: frozenset[str] = field(default_factory=frozenset)
    partial: bool = False

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    def to_dict(self) -> dict[str, Any]:
        cp_share = _ratio(self.total_counterparty_exposure_try, self.total_assets_try)
        return {
            "total_assets_try": str(self.total_assets_try),
            "house_equity_try": str(self.house_equity_try),
            "equity_non_positive": self.house_equity_try <= _ZERO,
            "total_counterparty_exposure_try": str(self.total_counterparty_exposure_try),
            "counterparty_share_of_total_assets": _opt(cp_share),
            "counterparties": {k: v.to_dict() for k, v in sorted(self.counterparties.items())},
            "by_category": {k: self.by_category[k] for k in sorted(self.by_category)},
            "max_exposure_counterparty": self.max_exposure_counterparty,
            "max_exposure_try": str(self.max_exposure_try),
            "max_share_of_total_assets": _opt(self.max_share_of_total_assets),
            "max_exposure_to_equity": _opt(self.max_exposure_to_equity),
            "hhi": _opt(self.hhi),
            "hhi_points": _opt(None if self.hhi is None else self.hhi * HHI_POINTS_SCALE),
            "hhi_all_locations": _opt(self.hhi_all_locations),
            "hhi_all_locations_points": _opt(
                None if self.hhi_all_locations is None
                else self.hhi_all_locations * HHI_POINTS_SCALE
            ),
            "effective_counterparties": _opt(
                None if not self.hhi else _ONE / self.hhi
            ),
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
        }


def compute_counterparty_exposure(
    balances: Iterable[AccountBalanceState],
    valuation: ValuationSnapshot,
    *,
    account_categories: Mapping[str, str] | None = None,
) -> CounterpartyReport:
    """Counterparty exposure, category breakdown, largest share, exposure/equity and HHI.

    * ``balances``: ledger balances at ``valuation.as_of`` (``get_account_balances()``).
    * ``valuation``: TRY prices (``by_asset[*].price_try``), stale flags, total assets and
      house equity.
    * ``account_categories``: ``code -> category`` of the chart of accounts, used when the
      risk owner itself holds no balance (only its in-transit account does). Falls back to
      the categories visible in ``balances``.
    """
    categories: dict[str, str] = dict(account_categories or {})
    bal_list = list(balances)
    for b in bal_list:
        categories.setdefault(b.account_code, b.category)

    exposure: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    in_transit: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    by_loc: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: _ZERO))
    by_asset: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: _ZERO))
    cp_stale: dict[str, set[str]] = defaultdict(set)
    location_buckets: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    partial = valuation.partial

    for b in sorted(bal_list, key=lambda x: (x.account_code, x.asset)):
        if b.account_type != "asset" or b.normal_balance == _ZERO:
            continue
        if b.asset == BASE_CURRENCY:
            price = _ONE
            stale: set[str] = set()
        else:
            av = valuation.by_asset.get(b.asset)
            if av is None or av.price_try <= _ZERO:
                price = _ZERO
                stale = {b.asset} | (set(av.stale_inputs) if av is not None else set())
                partial = True
            else:
                price = av.price_try
                stale = set(av.stale_inputs)
        value = b.normal_balance * price
        owner = b.counterparty_ref or b.account_code
        location_buckets[owner] += value
        if not (b.is_counterparty or b.counterparty_ref is not None):
            continue
        exposure[owner] += value
        by_loc[owner][b.account_code] += value
        by_asset[owner][b.asset] += value
        if b.account_code != owner:
            in_transit[owner] += value
        cp_stale[owner] |= stale

    total_assets = valuation.total_assets_try
    equity = valuation.house_equity_try
    total_cp = sum(exposure.values(), _ZERO)

    counterparties: dict[str, CounterpartyExposure] = {}
    for cp in sorted(exposure):
        category = categories.get(cp, UNKNOWN_CATEGORY)
        if category == IN_TRANSIT_CATEGORY:  # owner unknown to the chart: keep explicit
            category = UNKNOWN_CATEGORY
        counterparties[cp] = CounterpartyExposure(
            counterparty=cp,
            category=category,
            exposure_try=exposure[cp],
            in_transit_try=in_transit[cp],
            by_location=dict(by_loc[cp]),
            by_asset=dict(by_asset[cp]),
            share_of_total_assets=_ratio(exposure[cp], total_assets),
            share_of_counterparty_exposure=_ratio(exposure[cp], total_cp),
            exposure_to_equity=_ratio(exposure[cp], equity),
            stale_inputs=frozenset(cp_stale[cp]),
        )

    by_category: dict[str, dict[str, Any]] = {}
    for cat in sorted({c.category for c in counterparties.values()}):
        members = sorted(k for k, c in counterparties.items() if c.category == cat)
        cat_total = sum((counterparties[m].exposure_try for m in members), _ZERO)
        by_category[cat] = {
            "exposure_try": str(cat_total),
            "share_of_total_assets": _opt(_ratio(cat_total, total_assets)),
            "share_of_counterparty_exposure": _opt(_ratio(cat_total, total_cp)),
            "exposure_to_equity": _opt(_ratio(cat_total, equity)),
            "counterparties": members,
        }

    max_cp: str | None = None
    max_exp = _ZERO
    for cp in sorted(counterparties):  # deterministic tie-break: first code wins
        if max_cp is None or counterparties[cp].exposure_try > max_exp:
            max_cp, max_exp = cp, counterparties[cp].exposure_try

    return CounterpartyReport(
        total_assets_try=total_assets,
        house_equity_try=equity,
        counterparties=counterparties,
        by_category=by_category,
        total_counterparty_exposure_try=total_cp,
        max_exposure_counterparty=max_cp,
        max_exposure_try=max_exp,
        max_share_of_total_assets=(
            _ratio(max_exp, total_assets) if max_cp is not None else None
        ),
        max_exposure_to_equity=_ratio(max_exp, equity) if max_cp is not None else None,
        hhi=hhi(exposure.values()),
        hhi_all_locations=hhi(location_buckets.values()),
        stale_inputs=frozenset(valuation.stale_inputs),
        partial=partial,
    )


# ---------------------------------------------------------------------------
# risk-engine provider (kind "counterparty", every epoch)
# ---------------------------------------------------------------------------


class CounterpartyProvider:
    """FR-5.3 metric family ``counterparty`` computed every epoch (SYSTEM_DESIGN §2.6).

    Pure function of the epoch context: in-memory ledger balances + valuation snapshot.
    Account categories come from the MTM engine's chart of accounts when available so an
    owner whose balance moved fully in transit keeps its category.
    """

    name = "counterparty"
    schedule: Literal["epoch", "hourly"] = "epoch"

    def compute(self, ctx: MetricContext) -> MetricOutput:
        from risk.engine import MetricOutput

        accounts = getattr(ctx.mtm, "_accounts", None) or {}
        categories = {code: meta.category for code, meta in accounts.items()}
        report = compute_counterparty_exposure(
            ctx.mtm.get_account_balances(), ctx.snapshot, account_categories=categories
        )
        return MetricOutput(
            payload=report.to_dict(), stale_inputs=report.stale_inputs, partial=report.partial
        )
