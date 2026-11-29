# Workstation runtime and offline acceptance

`atlaspm system` operates existing AtlasPM stores and research services through
one bounded foreground worker. It never submits broker orders or grants model
or dataset approval. All runtime state remains under the current working
directory's ignored `local_data/` directory.

```sh
python -m pip install -e ".[portfolio,calendar]"
atlaspm system setup
atlaspm system doctor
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
