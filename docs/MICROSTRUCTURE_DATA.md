# Retained trades and positional market depth

AtlasPM accepts bounded, explicitly authorized **local JSONL/CSV deliveries** of
trade ticks, bid/ask observations and positional depth. It stores them in the
existing `local_data/atlaspm_market.sqlite3`, exposes exact-stream incremental
queries through the unified data gateway, and computes descriptive liquidity
research from those retained observations. It does not open a TWS socket,
subscribe to live data or claim that a file came from an authenticated live feed.

## Provider boundary

The existing IBKR Client Portal adapter remains an L1 snapshot poller. L1
snapshots must not be relabelled as individual trades or L2 depth. IBKR's TWS
API exposes `reqTickByTickData` and `reqMktDepth`; the latter supplies positional
insert/update/delete callbacks. Its callback signatures have no source event
timestamp or exchange sequence number. Error 317 requires clearing the prior
book before applying fresh entries. Depth does not guarantee every quoted price
and excludes odd lots. See [IBKR's current depth documentation](https://www.interactivebrokers.com/docs/tws-api/doc/md/market-depth).

Actual subscriptions depend on the username's market-data entitlements and
available data lines; IBKR currently limits simultaneous tick subscriptions to
5% of total market-data lines. This adapter makes no subscription request and
does not independently verify any entitlement. See [IBKR's tick-data FAQ](https://www.interactivebrokers.com/support/faq/content/offer-tick-tick-data-via-29095915).
No hypothetical Web API depth endpoint is implemented.

## Delivery contract

Both input and manifest must be under ignored `local_data/`. A manifest binds
one security, capture session, stream kind and schema. `stream_id` is immutable:
changing identity, session, timestamp basis, quantity units or depth capacity
requires a new stream ID. Sequential file chunks can use the same stream and
session; their input hash and file format may differ.

The following is a **synthetic schema illustration**, not a real contract or
licensed market-data receipt. Replace the hash with SHA-256 of the exact input
bytes before using it:

```json
{
  "schema": "atlaspm_microstructure_delivery_v1",
  "provider": "synthetic",
  "synthetic_fixture": true,
  "security_id": "SYN:BOOK",
  "conid": 123,
  "asset_type": "stock",
  "currency": "USD",
  "quantity_unit": "shares",
  "price_unit": "currency_per_unit",
  "stream_id": "synthetic-book-session-1",
  "session_id": "synthetic-session-1",
  "stream_kind": "depth",
  "sequence_basis": "collector_local",
  "event_time_basis": "not_provided",
  "max_depth": 2,
  "input_sha256": "REPLACE_WITH_EXACT_64_HEX_SHA256",
  "format": "jsonl"
}
```

All fields shown are required; unexpected fields fail closed. Nonfixture
deliveries use `provider="ibkr"`, `synthetic_fixture=false`, and an exact typed
`security_id="conid:N"` matching the positive integer `conid`. The adapter does
not resolve symbols or independently authenticate that identity. Synthetic
deliveries require a `SYN:` identity and can never be relabelled as IBKR evidence.

Supported asset types are stock, ETF, option and bond. Quantity units are
respectively `shares`, `shares`, `contracts` and `face_value`. Price units are
`currency_per_unit`, or `percent_par` for bonds; the code does not infer dollar
notional from contract quantities. `currency` is an explicit three-letter code.

`stream_kind` is `ticks` or `depth`. The only accepted sequence basis is
`collector_local`: sequence gaps describe the delivered capture, not missing
exchange-native messages. TWS depth delivery requires
`event_time_basis="not_provided"` and `event_at=null`. Tick deliveries can
declare `source_reported` and carry source timestamps; these remain unverified.
Receipt time is a separate field and is never substituted for source time.

Every JSONL line has exactly these keys:

```json
{"sequence":1,"event_at":null,"received_at":"2026-12-01T15:00:00.123456Z","kind":"snapshot","data":{"bids":[{"price":100,"size":10,"venue":"TEST"}],"asks":[{"price":102,"size":20,"venue":"TEST"}]}}
```

Timestamps require UTC offsets and retain microsecond resolution. A supplied
source timestamp cannot exceed receipt time; a receipt cannot be in the future
at import. New sequence numbers must increase, and capture receipt timestamps
cannot go backwards. A complete retained duplicate is idempotent; reusing a
sequence number with different normalized contents rejects the whole delivery.

CSV has exactly `sequence,event_at,received_at,kind,data` columns, in any order.
`data` is a quoted JSON object; missing source time is an empty CSV field. Each
record occupies one physical UTF-8 line; embedded line breaks, extra columns,
duplicate JSON members, nonfinite values and unknown fields are rejected.

| Stream | Kind | Exact `data` fields |
|---|---|---|
| Either | `reset`, `disconnect` | `reason` (short nonsecret code) |
| ticks | `trade` | `price`, `size`, `venue`, `trade_type` (`Last` or `AllLast`) |
| ticks | `bid_ask` | `bid`, `ask`, `bid_size`, `ask_size` |
| depth | `snapshot` | `bids`, `asks` arrays of `{price,size,venue}` |
| depth | `insert`, `update` | `side` (`bid`/`ask`), zero-based `position`, `price`, `size`, `venue` |
| depth | `delete` | `side`, zero-based `position` |

Prices must be positive, sizes nonnegative, and trade size positive. Snapshot
levels retain provider positions and venues; equal prices may represent distinct
venues. Bids must descend and asks ascend. Insert shifts positions and truncates
the tail at `max_depth` (1–100). Update replaces a position; delete shifts the
remaining levels up. The adapter never invents a missing deeper level.

A gap, disconnect/reset, crossed or unordered book, or invalid position makes
the prior book unusable. An explicit snapshot is required to restore a lost
baseline. A snapshot can be empty or one-sided while reconstruction is underway;
research waits for two positive-quantity top levels. Zero-sized top levels are
diagnosed as `EMPTY_SIZE_BEST_LEVEL` and do not yield liquidity metrics. A fresh
delta does not refresh untouched levels: research tests the oldest retained
level's receipt age before using the complete delivered depth.

## Rights, transaction and resource limits

Nonfixture retention requires the existing provider policy:

```sh
ATLASPM_IBKR_MARKET_DATA_RIGHTS=NONSECRET_CONTRACT_REFERENCE
ATLASPM_IBKR_MARKET_DATA_RIGHTS_RETENTION=1
```

Set those environment variables using the shell or local launcher only after
reviewing applicable access and retention rights. A configured provider opt-out
still blocks the operation. This is operator attestation, not legal verification;
the database keeps only a hash of the nonsecret reference. Queries require the
same current rights reference and retention attestation. External AI, formal
training/backtest admission and all order permissions remain false.

The importer verifies the manifest hash before opening a write transaction. It then hashes the exact CSV or JSONL bytes it parses, including headers and line endings, and compares the result before commit. A single `BEGIN IMMEDIATE`
transaction inserts the delivery, events and final stream state. Hash changes,
malformed rows, sequence conflicts, row/storage limits or interruption roll back
the entire delivery; existing market data is not pruned. New processes resume
from the committed stream state and deduplicate overlaps. Read-only reconstruction
can rebuild the book at a returned cursor without mutating the stored state.

| Budget | Default | Hard maximum |
|---|---:|---:|
| Input file | 8 MiB | 32 MiB |
| Physical input line / manifest | 64 KiB | 64 KiB |
| Rows per delivery | 10,000 | 50,000 |
| Retained microstructure events | 250,000 | 1,000,000 |
| Existing database + WAL/SHM and transaction reserve | 512 MiB | 4 GiB |
| Streams / retained deliveries | 1,024 / 10,000 | same |
| Query rows / serialized page budget | 1,000 / 8 MiB | 10,000 / 8 MiB |
| Book reconstruction rows / bytes / source files | 25,000 / 32 MiB / 32 | same |

Database capacity checks include existing unrelated tables, WAL and SHM files,
plus a conservative transaction reserve; they can reject before the disk is
full. Cache spill is disabled for the bounded transaction, and logical page
growth is checked again before commit. This is an application resource limit,
not a filesystem quota for unrelated processes. At capacity, archive/review
through an explicit operator workflow; this adapter does not silently evict data.

## CLI and unified research

```sh
atlaspm market-db microstructure-import --file local_data/capture.jsonl --manifest local_data/capture.manifest.json
atlaspm market-db microstructure-query --dataset depth_events --stream-id capture-session-1 --as-of 2026-12-11T16:00:00Z --limit 1000
atlaspm market-db microstructure-query --dataset depth_events --stream-id capture-session-1 --as-of 2026-12-11T16:00:00Z --after-id 1000 --limit 1000
atlaspm system research --file local_data/liquidity-request.json --output local_data/liquidity-report.json
```

Use the actual manifest stream ID and an explicit observation cutoff. Continue
with the returned `next_after_id`, not an assumed row count. Keep the same cutoff
while paginating a snapshot. `has_more` exposes partial coverage.
`events_require_prior_baseline` marks delta pages; the returned `book` is the
reconstructed **end-of-page** state, not the baseline for applying that page.
`--without-book` reads deltas without reconstruction. Module CLI access is also
available through `python -m atlaspm.data.microstructure`.

The research request is:

```json
{"route":"microstructure","dataset":"depth_events","stream_id":"capture-session-1","as_of":"2026-12-11T16:00:00Z","limit":1000,"max_age_seconds":60}
```

`database`, `after_id`, `limit` and `max_age_seconds` are optional. Use
`dataset="trade_ticks"` for a tick stream. Python callers use
`unified.read_microstructure(...)` and `liquidity_research.review(...)`; ordinary
date-bar `iter_batches` explicitly redirects these datasets to exact-stream
access. `market-db infrastructure-status` lists the real storage/adapter route.

Queries require both captured receipt and actual database import time to precede
the cutoff. Backdating a historical file's capture time cannot make it available
before import. Reads cross-check canonical event hashes, manifest/delivery hashes,
typed scope and SQL sequence/time/source columns, including reconstruction rows.
Corruption fails closed; local checks are not independent provider certification.

Research reports observed page trade count, quantity and VWAP, plus a fresh valid
book's spread, midpoint and delivered-depth imbalance. Missing/stale/invalid book
metrics are null, never fabricated. The report includes file lineage, quality
counts, cursor coverage and a descriptive `risk`/`objective` research contract;
book evidence includes its preceding snapshot even when that snapshot is outside
the current delta page. `available_at` remains unknown, expected return and
direction are null, and numeric eligibility/execution permissions remain false.
No complete-tape volume, aggressor classification, hidden-depth estimate,
slippage forecast or calibrated prediction is asserted.

Validation uses synthetic fixtures only: `python -W error::ResourceWarning -m
unittest tests.data.test_microstructure -v` covers both formats, real SQLite
transactions, concurrent duplicate imports, reconstruction, corruption, budgets,
rights gating and the main CLI/research path. No live service was contacted.

## Explicit submission to the existing Central inbox

An operator can submit a reviewed descriptive observation to the existing
`alpha_inbox` and its single Central AI worker. Submission does not call a model.
The report alone is not an inbox receipt, an AI decision, or an order permission.
This route accepts nonfixture stock/ETF streams only; other asset types and
synthetic fixtures remain report-only because this inbox uses ticker universes.

The ticker must be corroborated against the delivered `conid:<integer>` using the
existing dated security identity ledger. A caller-provided symbol is insufficient.
Use the existing claim workflow with retained evidence files under `local_data/`:

```sh
atlaspm market-db hf-5m-security-ingest-v53 --claims local_data/identity-claims.jsonl --preview
atlaspm market-db hf-5m-security-ingest-v53 --claims local_data/identity-claims.jsonl --expected-sha256 REVIEWED_CLAIMS_SHA256
atlaspm market-db hf-5m-security-snapshot-v53 --as-of 2026-12-12 --trade-date 2026-12-12
```

An `IDENTITY` assertion includes `record_id`, `record_type`, `source_family`,
`source_url`, `evidence_path`, `evidence_sha256`, `known_date`, `reviewer`,
`state="ASSERTED"` and a payload with `security_id`, `symbol`, `exchange`,
`valid_from`, `valid_to`. The existing resolver requires corroboration from two
declared source families with distinct evidence hashes, an applicable validity
interval, no unresolved claims, and `known_date` strictly before the cutoff's UTC
date. Same-day claims are not visible because this ledger has date precision.
Sources and independence remain operator assertions, not independently verified
provider identity. Submission bounds this existing ledger to 5,000 claims / 16 MiB
of claim JSON and 128 referenced files / 64 MiB of source evidence. Source files
must remain available and unchanged for subsequent worker consumption.

Enable IBKR in the runtime configuration and attest retention rights as above.
Local AI processing requires its own explicit rights setting:

```sh
export ATLASPM_IBKR_LOCAL_AI_RIGHTS=1
```

Only set this after reviewing the applicable local processing rights. No external
AI processing right is inferred. Current provider, retention and local AI policy
are enforced again by the existing inbox writer and worker.

First save a request such as the following in `local_data/liquidity-preview.json`,
using the actual identity, stream ID and current explicit observation cutoff:

```json
{"route":"microstructure","dataset":"depth_events","stream_id":"capture-session-1","symbol":"AAA","as_of":"2026-12-12T16:00:00Z","limit":1000,"max_age_seconds":60}
```

```sh
atlaspm system research --file local_data/liquidity-preview.json --output local_data/liquidity-reviewed.json
```

Inspect the report and copy its `report_sha256` into the explicit submission
request. Keep the same cutoff and query parameters, including any nondefault
`database`, `after_id`, `limit` or freshness budget:

```json
{"route":"microstructure_submit","dataset":"depth_events","stream_id":"capture-session-1","symbol":"AAA","security_id":"conid:900001","as_of":"2026-12-12T16:00:00Z","limit":1000,"max_age_seconds":60,"expected_sha256":"COPY_THE_REVIEWED_REPORT_SHA256"}
```

```sh
atlaspm system research --file local_data/liquidity-submit.json --output local_data/liquidity-inbox-receipt.json
```

These identifiers and timestamps illustrate the schema; they are not a supplied
live dataset. The submit command recomputes the original report, compares the
exact hash, rechecks dated identity and file hashes, and refuses newly retained
events after the reviewed cursor. Empty, truncated (`has_more`), synthetic,
quality-flagged, expired and invalid-book reports cannot enter this route. Trade
pages require actual observed trades. Freshness is measured from the oldest
included trade receipt or oldest retained book level, not the time of submission.
Maximum freshness is 3,600 seconds; the default is 60 seconds.

The receipt contains the actual existing inbox `evidence_id`, retained report
hash, insertion count, receipt/expiry timestamps and
`central_decision_status="PENDING_EXISTING_ALPHA_INBOX_WORKER"`. The optional
`inbox_path` must remain under `local_data/`; leave it unset for the existing
worker's default store. Repeating a source/cursor submission, changing its cutoff
or increasing its freshness budget cannot renew the same evidence. An already
expired receipt returns `EXPIRED_WITHOUT_RENEWAL` and inserts no new row.

To explicitly run the existing configured local-model worker against the default
inbox, use its established entry point:

```sh
python -m atlaspm.research.alpha_inbox --symbol AAA --model YOUR_INSTALLED_LOCAL_MODEL --cycles 1
```

This last command performs actual local inference when eligible evidence exists;
the preview and submit commands do not. The worker rechecks the structured
observation before constructing model context and rechecks candidate evidence
after inference. A subsequent delivery/disconnect, changed identity ledger or
source file, revoked rights, corruption or expired receipt prevents the old
observation from supporting a new decision. An old `as_of` argument cannot revive
it. Checks are bounded by the existing 24-row selected context. Excluded rows
increase the context's `omitted` count, and empty valid context yields `NO_TRADE`.
Retain the same workspace and market database path for replay verification.

The structured observation contains hashes, typed identity, the original cutoff,
cursor, descriptive measurements and null expected return/direction. It carries
no numeric forecast, execution certification or permission. Central outputs
remain candidates only. Local mutation checks do not authenticate an IBKR wire,
prove complete market coverage, or replace execution-time market validation.

`python -W error::ResourceWarning -m unittest tests.research.test_liquidity_submission
tests.test_alpha_inbox -v` exercises real retained delivery, identity ledger,
inbox and decision records, plus CLI submission, deduplication, rights revocation,
identity changes, expired/historical replay, superseding events before/during
inference and report/receipt corruption. Its generated unverified deliveries and
fake local-model responses are test inputs only; no real model or service is used.
