"""Week 6 backtest package (FR-9.1–9.3): crisis replays, alarm timing, VaR backtest, report.

* `backtest.replay`       end-to-end in-process replay (simulator → ledger-writer →
                          risk-engine → limit-engine) on an isolated DB / run_id.
* `backtest.measures`     pure alarm-timing / false-alarm / worst-moment measurements.
* `backtest.var_backtest` daily 99 % VaR vs realised P&L, Kupiec POF, Basel zones.
* `backtest.report`       `backtest/results.md` + PNG charts; `python -m backtest`.
"""

from backtest.config import BacktestConfig, ScenarioBacktestSpec, load_backtest_config

__all__ = ["BacktestConfig", "ScenarioBacktestSpec", "load_backtest_config"]
