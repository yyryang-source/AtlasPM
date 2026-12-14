# Workstation runtime and offline acceptance

`atlaspm system` operates existing AtlasPM stores and research services through
one bounded foreground worker. It never submits broker orders or grants model
or dataset approval. All runtime state remains under the current working
directory's ignored `local_data/` directory.

```sh
python -m pip install -e ".[portfolio,calendar]"
atlaspm system setup
atlaspm system doctor
atlaspm system research
atlaspm system train --synthetic
atlaspm system backtest --synthetic
atlaspm system paper --synthetic
atlaspm system offline
atlaspm system monitor
atlaspm system status
atlaspm system stop
atlaspm system recover
atlaspm system resume
```

Setup initializes the existing market, disclosure-job and alpha-inbox SQLite
schemas and writes `local_data/atlaspm.toml` only when missing. It preserves
existing settings and operator pause state. The offline command uses explicitly
synthetic resources bundled in the wheel and works outside a source checkout.
It does not load a production dataset or contact a provider.

The public CLI retains its existing top-level commands; the following system
subactions connect to the existing business implementations:

| Subaction | Actual path and boundary |
| --- | --- |
| `data-sync` | One configured source-adapter pass; excludes AI and local queue drain; network sources require `--allow-network` |
| `research` | Current persisted research, or bounded local request with `--file`; no network |
| `train --request-id ID` | Exact signed dataset/configuration admission through `reviewed_training`; `--registry` selects the existing research registry |
| `train --synthetic` | Actual numerical training, saved artifacts, central decision, simulation and matured feedback on packaged synthetic data |
| `backtest --request-id ID` | Exact, independently signed cash-equity replay through `reviewed_backtest` |
| `backtest --synthetic` | Existing continuous synthetic research/replay with its configured checkpoint |
| `backtest --exploratory --file REQUEST` | Existing historical walk-forward on a bounded local CSV; no formal data/backtest certification |
| `paper --synthetic` | Existing event-to-flat synthetic OMS cycle with independent risk and reconciled attribution |
| `paper --allow-network --dedicated-session` | Existing read-only IBKR Paper runtime, never order submission; requires a reviewed market-plan file, 1–20 cycles and a 65–300 second interval |

`--output local_data/report.json` saves the returned report. Monitor and
read-only Paper accept `--cycles` and `--interval` overrides. Stop/takeover blocks
new research, training, replay and Paper work. Resume grants no new permissions.
Doctor and status expose the actual route inventory and its admission boundaries.

Local research request examples (save under `local_data/`; replace identifiers,
dates and paths with reviewed inputs):

```json
{
  "route": "fundamentals",
  "companyfacts": "local_data/companyfacts.json",
  "symbol": "AAA",
  "cik": "0000000001",
  "as_of": "2025-01-01T00:00:00Z"
}
```

This route calls the existing dated quarterly/annual/TTM accounting and
valuation engine. Optional `valuation`, `peers` and `valuation_history` objects
use the contracts in [FUNDAMENTAL_RESEARCH.md](FUNDAMENTAL_RESEARCH.md). A local
file remains explicitly unauthenticated and is not ingested as official SEC data.
Missing inputs produce unavailable metrics. Run it with
`atlaspm system research --file local_data/research-request.json`.

The `local_specialists` route accepts exactly `route`, `tasks` and `as_of`;
tasks use the existing specialist dispatcher contracts. The `training_panel`
route accepts `source`, `start`, `end`, `symbols`, `features`, `availability_csv`
and `output`, plus optional `max_rows`, `memory` and `threads`. It exports the
existing factor gateway and dated identity evidence into a typed panel with a
lineage sidecar, pending independent review. See
[REVIEWED_TRAINING.md](REVIEWED_TRAINING.md) for source availability receipts,
the six evidence categories and the exact signed admission workflow. Neither
export nor a configuration flag certifies the data or approves training.

The `backtest_panel` route requires the same request fields with `source`
set to `hf` and a local `backtest_scope` path. Strict factor reconciliation,
exchange-session coverage, prior identities and actual opening/volume
evidence are required. See [cash replay preparation](REVIEWED_BACKTEST.md).
Neither panel route accepts a fixture override or authorizes a run.

See [industry rotation](INDUSTRY_RESEARCH.md) for the `local_specialists`
industry task and [retained trades and depth](MICROSTRUCTURE_DATA.md) for
the distinct `microstructure` and `microstructure_submit` requests.
The latter explicitly references a reviewed preview and its exact digest.
It cannot enable a network call or grant a trading permission.

For a custom synthetic numerical training request, use
`atlaspm system train --synthetic --file local_data/training-request.json`.
The object contains exactly `payload` (the existing explicitly synthetic
training-panel contract) and `configuration` (the reviewed trainer's validated
tabular configuration). Results and numerical artifacts use the selected
research registry. A signed real-data request cannot be combined with synthetic
mode or configuration overrides.

An exploratory historical request contains exactly `prices_file` (a CSV under
`local_data/`, at most 64 MiB) and `configuration` (existing walk-forward options
such as `lookback_days`, `rebalance_days`, costs and leverage). Without explicit
synthetic or exploratory mode, the unified backtest route refuses to bypass
formal data admission. Numerical metrics are descriptive research results.

Read-only Paper example:

```sh
atlaspm system paper --file local_data/reviewed-market-plan.json --allow-network --dedicated-session --cycles 1 --interval 65
```

The market plan uses the existing orchestrator fields `assets`,
`available_lines`, `selection`, `move_threshold` and `enqueue_events`.
Authentication, market-data rights and dedicated session checks still apply.
Actual order submission remains solely in the previously reviewed,
human-confirmed IBKR Paper workflow.

Copy `.env.example` to the ignored `.env` file, populate locally authorized
credentials and rights references, then use `--env-file .env` on doctor or
monitor. Values are parsed as literal data without shell execution or variable
expansion; existing OS or vault environment variables take precedence. Secret
values are never included in reports. This loader refuses order or external-AI
enablement. IBKR account authentication and explicitly confirmed Paper orders
retain their existing separate safety workflow.

The default configuration enables only the local event queue. To poll public
SEC/Fed disclosures, enable the appropriate `sources` entries and run:

```sh
atlaspm system monitor --env-file .env --allow-network
```

The `research` section schedules existing Treasury, FRED, options-flow, credit,
licensed news/report delivery and SEC fundamental adapters. Each source is
explicitly selected; paid feeds still require their existing rights, credentials
and request budgets. Credit requests use
`scope:identifier_type:identifier:reviewed_ticker`; institutional requests use
`stable_typed_subject=reviewed_ticker`. Invalid identifiers are rejected before
scheduling. Doctor checks configuration and local integrity without network
calls; configured credentials are never reported as authenticated connections.

For local AI, set `local_ai.enabled`, `model` and the reviewed universe JSON path,
then add `--allow-local-ai`. The worker processes one bounded universe batch at
a time through the existing loopback model adapter and central alpha inbox.
Use both opt-in flags if the configuration also polls external data. The worker
does not download a model, select an executable options contract or place orders.

The worker owns an OS file lock, rejects another runtime worker, records a
heartbeat and rotates metadata logs. Each service has an independent bounded
backoff. Stop and manual takeover are checked between calls and during waits;
an active HTTP call finishes or reaches its existing timeout. Memory and the
market/inbox/disclosure SQLite capacity budgets are checked between calls,
including SQLite sidecars. These checks are not OS memory or GPU isolation;
archived raw disclosure documents require a separate retention policy. Recovery
uses fenced disclosure-job leases, never resubmits orders and never resumes the
system automatically. An abandoned OS lock releases on process death.

Run reproducible offline endurance and installation acceptance with:

```sh
python scripts/maintenance/verify_runtime.py --cycles 60
python scripts/maintenance/verify_runtime.py --cycles 600 --accelerated
python scripts/maintenance/verify_wheel.py --integrated
```

The paced runner uses actual elapsed time, force-kills an actual child lock
owner, recovers pending events and an interrupted OMS prefix, and exercises
deduplicated queue/inbox persistence in a disposable directory. Inbox inputs are
explicitly labelled synthetic SEC-schema fixtures; the NO_TRADE response is a
deterministic test response. Network calls are forbidden. It reports wall time,
CPU time, process-lifetime peak RSS, traced Python allocations, stored bytes and
actual record counts. Accelerated mode advances virtual scheduler time and is
not a wall-clock soak. Neither mode establishes production throughput, real
provider acceptance or unattended multi-day reliability.

Measured on the development macOS workstation for 60 paced cycles: PASS,
64.388 s wall, 5.030 s CPU, 42,336,256 B process peak RSS, 8,654,566 B traced
allocation peak and 345,561 B temporary state. The run processed 60 events,
60 inbox records, 60 deterministic decisions and rejected 120 duplicates;
all 12 checks passed. These measurements describe this fixture and host only.
The clean installed-wheel offline and actual trained synthetic lifecycle also
passed outside the checkout. GitHub's workstation workflow repeats regression,
paced runtime and installed-wheel acceptance on Linux, macOS and Windows;
inspect the current commit's job results before declaring cross-platform CI
complete.

The runtime workflow for commit `8c737d9ddb2a2f897b5abd689165d10b2bbdf5d1`
passed on all three operating systems, including the paced workload and clean
installed-wheel acceptance. Evidence: [GitHub run 46313144180](https://github.com/yyryang-source/AtlasPM/actions/runs/46313144180).
This is evidence for that exact commit; later changes require fresh CI.
