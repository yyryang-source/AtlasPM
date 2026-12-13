# AtlasPM

**Open-source, local-first portfolio research for cash and margin accounts.** AtlasPM includes stock screening, experimental AI risk models, historical backtesting, portfolio risk audits, and a local end-of-day rebalance workbench for cash equities.

> **Status: v0.7.0 research preview.** Broker operations are scoped to read-only account capture and an explicitly approved IBKR Paper workflow for a dedicated USD cash-equity account. Historical backtests are research results. Authenticated Paper account, What-If and order-lifecycle acceptance are tracked in [TODO.md](docs/TODO.md).

The `integration/final-system-release` branch and
[PR #123](https://github.com/yyryang-source/AtlasPM/pull/123) integrate the
workstation runtime, dated fundamental and industry research, retained trades
and depth, independently reviewed training and cash replay, and the synthetic
portfolio and order lifecycle. This branch remains a development candidate.
**SOFTWARE_COMPLETE remains false**. Synthetic validation, configured
credentials, source certification, model approval and broker permission are
separate states. See [release evidence and remaining scope](ATLASPM_FINAL_RELEASE_REPORT.md).

## Unified workstation entry point

Install Python 3.13 and the required extras in an isolated environment. On
Windows use `.\.venv\Scripts\python.exe` and `.\.venv\Scripts\atlaspm.exe`
in place of `.venv/bin/python` and `.venv/bin/atlaspm` below.

```sh
python -m venv .venv
.venv/bin/python -m pip install -e ".[portfolio,calendar,lake,research-io,research-ml,research-deep,institutional-pdf]"
.venv/bin/atlaspm system setup
.venv/bin/atlaspm system doctor
.venv/bin/atlaspm system offline
.venv/bin/atlaspm system train --synthetic
.venv/bin/atlaspm system backtest --synthetic
.venv/bin/atlaspm system paper --synthetic
.venv/bin/atlaspm system status
```

The unified worker runs with `atlaspm system monitor`; `system stop`,
`takeover`, `recover` and `resume` use the same local operator controls. The
default configuration processes the local queue only. Online adapters require
explicit configuration and network opt-in. Installed wheels include isolated
synthetic resources and work outside a source checkout. No example is
substituted for missing production data.

[Workstation operations](docs/WORKSTATION_RUNTIME.md) ·
[API configuration](docs/API_CONFIGURATION.md) ·
[Reviewed training and factor export](docs/REVIEWED_TRAINING.md) ·
[Fundamental inputs and formulas](docs/FUNDAMENTAL_RESEARCH.md) ·
[Industry research](docs/INDUSTRY_RESEARCH.md) ·
[Trades, depth and liquidity review](docs/MICROSTRUCTURE_DATA.md) ·
[Reviewed cash replay and Gateway preparation](docs/REVIEWED_BACKTEST.md) ·
[Quote-driven synthetic execution](docs/quant/PAPER_OMS.md) ·
[Cash entry through model feedback](docs/NEW_EQUITY_ENTRY.md) ·
[Historical passive fill estimates](docs/PASSIVE_FILL_RESEARCH.md) ·
[Locked installation](docs/DEPENDENCIES.md)

## Start here (Windows PowerShell)

```powershell
git clone https://github.com/yyryang-source/AtlasPM.git
cd AtlasPM
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[ml,native,calendar]"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m atlaspm.cli --help
.\.venv\Scripts\python.exe -m atlaspm.cli analyze --file examples\portfolio.json
```

For existing clones, run `git pull --ff-only origin main` instead of cloning again. Optional market data ingestion needs `pip install -e ".[market]"` (or include `market` with the extras above).

## Local research and rebalance workbench

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[workbench]"
.\.venv\Scripts\python.exe -m streamlit run .\src\atlaspm\research_dashboard.py --server.headless true
```

Open the local workbench to run equity screening, compare equal-weight and Quant backtests, read historical option and Treasury reports, and review cash-equity rebalance drafts. [Workbench guide](docs/quant/RESEARCH_WORKBENCH.md) · [Close and Paper workflow](docs/quant/MARKET_CLOSE_REBALANCE.md)

## Where things live

```text
src/atlaspm/
  cli.py            # public entry point (offline research)
  commands/         # focused CLI adapters and domain dispatch
  framework/        # registry, bounded workstation runtime and offline lifecycle
  data/            # stock quotes, history, universe and quality (migrated)
  research/        # AI ranking, model validation and walk-forward (migrated)
  strategies/
    equity/         # stock screener, candidate gate, monthly strategy (migrated)
    options/        # historical listed-option replay and protective puts
    bonds/          # historical Treasury marks and cash-flow replay
  risk/             # risk models, stress scenarios and margin controls (migrated)
  execution/        # synthetic OMS, read-only IBKR and ledger (migrated)
  monitoring/       # historical reports, audits and local dashboard (migrated)
  portfolio/        # reserved: root portfolio.py legacy module takes precedence
  hedging/          # historical stock, Treasury and protective-put comparisons
  quant/            # compatible legacy import aliases
  selection/        # compatible legacy import aliases
tests/
  quant/            # quantitative/risk regression tests
  selection/        # research ranking/data-quality regression tests
scripts/selection/  # canonical Windows PowerShell runners
docs/
  quant/            # portfolio, finance and risk methods
  selection/        # stock selection, data quality and ranking
examples/           # synthetic inputs only
```

**Source code is now reclassified by domain**, with old import paths retained
as compatibility aliases. See [complete source map](docs/CODE_LAYOUT.md).
This code organization does **not** implement portfolio/hedging/options/bonds
engines or enable live broker execution.

39 unused-in-tree deprecated import paths have been retired; 59 compatibility aliases remain. **Use canonical domain imports** (for example, `atlaspm.engine.backtest` instead of `atlaspm.backtest`). The original CLI commands remain available alongside the `system` entry point. See the [retirement inventory and migration guidance](docs/maintenance/SHIM_USAGE_STAGE3.md).

## Local market database

An offline, gitignored SQLite warehouse now accepts the existing equity adjusted-close CSV, Massive option contract/day/5m/1m candle CSVs and US Treasury FiscalData auction CSVs. Use `python -m atlaspm.cli market-db init`, then `market-db import-stocks`, and inspect `market-db status`. See [Windows market database guide](docs/MARKET_DATABASE.md). No real market data are uploaded to GitHub; no live trading is enabled.

## Unified factor database (research-only)

The local Parquet factor mart computes 12 daily equity factors from the existing
Hugging Face 5-minute bars or a separate SQLite adjusted-close feed without
mixing their price conventions. It includes a factor catalog, materialization,
incremental batches, audits and bounded queries; no new downloads or training
permissions are implied. Start with `market-db factor-catalog` and
`market-db factor-build --month 2026-03 --dry-run`. See the
[Windows factor database guide](docs/FACTOR_DATABASE.md).

## Factor V3 (experimental, local-only)

`market-db factor-v3-analyze --start 2000-02-01 --end 2000-03-31 --factors mom_5d mom_21d --exploratory` performs per-date winsorized z-scoring, dated-industry neutralization (only with a complete local effective-dated CSV), cross-sectional factor correlations, redundancy filtering, dated IC stability and research-only composite scoring. `--weighting ic_train` requires a chronological holdout and purges immature training labels. **Historical ticker identities, corporate actions and vendor rights remain unverified; no training or live-trading approval.** Read [Factor V3 guide](docs/FACTOR_V3.md).

## Factor Evaluation V2 (exploratory)

`market-db factor-evaluate --start 2000-02-01 --end 2000-03-31 --factors mom_5d --horizons 1 5 --exploratory` computes strictly dated, non-overlapping Rank IC and quintile diagnostics on **already materialized** local factor files. Unverified source rights, ticker identities and corporate actions mean scores are **not** approved for model training, selection handoff, or live trading. See [V2 factor evaluation guide](docs/FACTOR_EVALUATION_V2.md).

## Primary workflows

| Goal | Entry point | Scope |
| --- | --- | --- |
| Explore portfolio risk | `atlaspm analyze --file examples/portfolio.json` | Cash / margin **research** |
| Run historical backtests | `atlaspm backtest --help` | Simulated, not executed |
| Train native risk models | `atlaspm atlas-native-backtest --help` | Offline, 0–1× cash exposure |
| Research US stock candidates | `atlaspm stock-screen --help` | Data-quality dependent |
| Train stock ranking models | `atlaspm stock-ai-train-v2 --help` | Experimental; not approved alpha |
| Month-end candidate research | `scripts/selection/Invoke-MonthlyStockResearch.ps1` | No orders or handoff |
| Audit corporate-action data | `atlaspm stock-split-reconcile --help` | Raw file preserved |
| Simulate IBKR risk | `atlaspm ibkr-stress --help` | Offline / synthetic |

**Current evidence limits:** The expanded current-listed US dataset has about 5,830 cached symbols, but it is not a historical point-in-time universe; it is vulnerable to survivorship bias. In the first full-market LightGBM V2 experiment, held-out Rank IC was **-0.01774** versus **+0.11176** for a simple momentum baseline, and Top-10 scores tied across decision dates. This model is **not eligible for automatic trading**. The separate RiskNet/FusionNet historical results have also been examined repeatedly and require independent validation.

## Complete trading lifecycle (seven-phase integration framework)

The [complete trading lifecycle](docs/TRADING_LIFECYCLE.md) maps the seven
phases from investment mandate through data, strategy, risk, execution,
position management and exit, to attribution and model review. Inspect its
21-step offline review contract with `python -m atlaspm.framework.trading_lifecycle`.
The framework does not execute trades or verify declared evidence; existing
manual Paper behavior and the eight-stage research registry are unchanged.

## Standard quantitative workflow (research specification)

The target architecture is **Data & governance → Alpha research →
independent validation → equity / options / bonds sleeves →
cross-asset portfolio optimization + hedging + continuous risk →
pretrade controls → OMS & reconciliation → monitoring + research feedback**.

The [GitHub Mermaid flowchart](docs/QUANT_WORKFLOW.md) and read-only
`python -m atlaspm.framework --format json` command show the current
research and deployment boundaries. Separate historical option, Treasury, and hedge models support local replay. A unified cross-asset optimizer and real-time execution are pending.

## Documentation

- [Architecture and safety boundaries](docs/ARCHITECTURE.md)
- [Standard quantitative trading flowchart](docs/QUANT_WORKFLOW.md)
- [Command interface and module layout](docs/CLI.md)
- [Canonical source-code map](docs/CODE_LAYOUT.md)
- [Documentation index](docs/README.md)
- [Stock selection and ranking](docs/selection/AI_STOCK_RANKER_V2.md)
- [Market data coverage](docs/selection/US_MARKET_DATA_EXPANSION.md)
- [Hugging Face 1m stocks to 5m local Parquet (rights & PowerShell)](docs/HF_STOCK5M.md) — includes NYSE audits and resumable all-market 2000–2026 bulk runner
- [Split reconciliation](docs/selection/CORPORATE_ACTION_PRICE_RECONCILIATION.md)
- [Research-only alpha eligibility](docs/selection/ALPHA_ELIGIBILITY_GATE.md)
- [Native risk models](docs/quant/ATLAS_FUSIONNET_V1.md)
- [Current development roadmap](docs/ROADMAP.md)
- [Security guidelines](SECURITY.md)

## Privacy and contributions

Market data, brokerage snapshots, credentials, training outputs and model artifacts must remain in ignored local folders such as `local_data/`; do **not** commit them. The Git repository contains only code, synthetic fixtures, reproducible tests, documented assumptions and approved small research manifests.

Run `python -m unittest discover -s tests -v` before proposing changes. GitHub Actions runs Linux and Windows checks; no live broker access is needed. Changes to ranking, margin risk or order-preflight behavior must preserve fail-closed defaults. MIT licensed; see [LICENSE](LICENSE).


## Autonomous Alpha research (stage 4, incremental)

See [Autonomous Alpha Engine](docs/AUTONOMOUS_ALPHA_ENGINE.md) for implemented synthetic research, safety boundaries, CLI and remaining validation. Run `python -m atlaspm.cli autonomous-alpha --file local_data/alpha_request.json`. Production admission and live execution remain disabled.
