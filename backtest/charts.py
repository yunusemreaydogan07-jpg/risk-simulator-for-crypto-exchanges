"""PNG charts for `backtest/results.md` (optional extra: `pip install .[backtest]`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from backtest.measures import AlarmEvent, SeriesPoint

COLOURS = {"YELLOW": "#d4a017", "RED": "#c0392b", "GREEN": "#2e8b57"}
PANELS: tuple[tuple[str, str, str], ...] = (
    ("lcr", "liquidity.lcr", "Kripto LCR"),
    ("stress_loss_to_equity", "stress.worst_loss_to_equity", "Stres kaybı / özsermaye"),
    (
        "cp_max_exposure_to_equity",
        "counterparty.max_exposure_to_equity",
        "En büyük karşı taraf / özsermaye",
    ),
)


def _plt() -> Any:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"figure.dpi": 110, "font.size": 9, "svg.hashsalt": "backtest"})
    return plt


def _xy(series: Sequence[SeriesPoint], key: str) -> tuple[list[datetime], list[float]]:
    xs, ys = [], []
    for p in series:
        v = p.get(key)
        if v is not None:
            xs.append(p.as_of)
            ys.append(float(v))
    return xs, ys


def scenario_chart(
    path: Path,
    *,
    title: str,
    series: Sequence[SeriesPoint],
    alarms: Sequence[AlarmEvent],
    thresholds: Mapping[str, Mapping[str, Any]],
    collapse_time: datetime | None = None,
    secondary_time: datetime | None = None,
) -> Path:
    """Three stacked panels (LCR, stress loss/equity, max counterparty/equity) with
    threshold lines, alarm markers (worsening transitions) and the collapse reference."""
    plt = _plt()
    fig, axes = plt.subplots(len(PANELS), 1, figsize=(10, 8), sharex=True)
    for ax, (key, limit_id, label) in zip(axes, PANELS):
        xs, ys = _xy(series, key)
        if xs:
            style = "-o" if key.startswith("stress") else "-"
            ax.plot(xs, ys, style, lw=1.2, ms=2.5, color="#34495e", label=label)
        th = thresholds.get(limit_id) or {}
        for colour in ("yellow", "red"):
            if th.get(colour) is not None:
                ax.axhline(
                    float(Decimal(th[colour])), ls="--", lw=0.9,
                    color=COLOURS[colour.upper()], label=f"{colour} eşiği {th[colour]}",
                )
        for ev in alarms:
            if ev.limit_id == limit_id and ev.worsened:
                ax.axvline(ev.as_of, color=COLOURS[ev.new_state], lw=1.0, alpha=0.8)
        if collapse_time is not None:
            ax.axvline(collapse_time, color="black", lw=1.4, label="çöküş referansı")
        if secondary_time is not None:
            ax.axvline(secondary_time, color="grey", lw=1.0, ls=":", label="ikincil referans")
        ax.set_ylabel(label)
        ax.grid(alpha=0.25)
        ax.legend(loc="upper left", fontsize=7)
    axes[0].set_title(title)
    fig.autofmt_xdate()
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, metadata={"Software": None})
    plt.close(fig)
    return path


def var_chart(path: Path, observations: Sequence[Any], *, title: str) -> Path:
    """Realised P&L vs −VaR (three methods) with exceedances and crisis days marked."""
    plt = _plt()
    fig, ax = plt.subplots(figsize=(11, 4.5))
    days = [o.day for o in observations]
    pnl = [float(o.pnl_try) / 1e6 for o in observations]
    ax.bar(days, pnl, width=1.0, color="#95a5a6", label="Gerçekleşen P&L (mn TL)")
    styles = {"historical": "#2c3e50", "parametric": "#2980b9", "parametric_ewma": "#8e44ad"}
    for m, colour in styles.items():
        xs = [o.day for o in observations if o.var_try.get(m) is not None]
        ys = [-float(o.var_try[m]) / 1e6 for o in observations if o.var_try.get(m) is not None]
        ax.plot(xs, ys, lw=1.0, color=colour, label=f"−VaR99 {m}")
    exc = [o for o in observations if o.exceeded("historical")]
    ax.scatter(
        [o.day for o in exc], [float(o.pnl_try) / 1e6 for o in exc], color="#c0392b",
        zorder=5, s=18, label="Aşım (historical)",
    )
    for o in observations:
        if o.crisis:
            ax.axvspan(o.day, o.day, color="#e74c3c", alpha=0.15, lw=3)
    ax.set_title(title)
    ax.set_ylabel("mn TL")
    ax.grid(alpha=0.25)
    ax.legend(loc="lower left", fontsize=7)
    fig.autofmt_xdate()
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, metadata={"Software": None})
    plt.close(fig)
    return path
