# Independently reviewed historical cash replay

AtlasPM can run a bounded historical cash-equity backtest after an independent
operator signs a permit for the exact dataset, strategy, costs, risk limits and
evidence. Use `system backtest --request-id` or the dedicated module CLI. This
path reuses the existing next-open replay, execution simulation, cash settlement,
position exits, risk checks and daily attribution. It is distinct from exploratory
walk-forward reports and from synthetic lifecycle tests.

No external data was certified or backtested during the implementation tests.
The executable tests use `deterministic_test_fixture` sources and explicitly
report `real_data_backtest_performed: false`.

## Scope and limits

The current reviewed strategy ranks a single causal factor selected before the
run. It is not a trained-model forecast or a strategy-selection/tuning workflow.
The configuration is fixed in the signed request. The universe must be known
before the first session; symbols are keyed by `conid:` or `ISIN:` throughout
signals, simulated orders, trades and holdings. Source identifiers are preserved.

The bounded scope is 2–260 consecutive NYSE sessions within 366 calendar days,
2–20 securities, at most 128 features, and a 32 MiB JSON dataset. Actual
unadjusted opens and closes are required. Missing sessions or identities,
future sessions/decision cutoffs, future features, adjusted execution prices, unknown fields and nonfinite values
are rejected. Margin, derivatives, optimizers, trained-model artifact overrides,
and intervals containing corporate actions or delistings remain outside this
adapter. It does not invent adjustments or omit affected holdings.

A six-category review must establish data rights for **backtesting**, source
provenance, availability, historical identity, corporate-action coverage,
delisting coverage and data quality for the exact interval and universe. A
training approval cannot authorize a backtest, and a backtest approval cannot
authorize training. No execution, broker, Paper order, production-model or live
permission is granted. All legacy model and live-execution flags remain false.

## Dataset

All inputs, evidence, registry files and CLI reports belong under the ignored
`local_data/` tree. Symlinks are rejected by the admission file reader. The JSON
schema is:

```text
mode: "reviewed_backtest"
synthetic_fixture: false
data_origin: "external_data"
providers: [explicit provider names]
feature_names: [ordered causal feature names]
price_adjustment: "unadjusted"
universe_known_at: timezone-aware timestamp before the first session open
sectors: {"conid:...": "sector", "ISIN:...": "sector", ...}
sessions:
  - date: YYYY-MM-DD
    open_at: official NYSE session open, with timezone
    close_at: decision cutoff at/after official close, with timezone
    assets:
      - security_id: conid:<positive integer> or ISIN:<12-character identifier>
        source: one of providers
        observed_at: official NYSE session close, with timezone
        available_at: actual maximum availability of all feature inputs
        open: finite positive unadjusted execution mark
        close: finite positive unadjusted close mark
        volume: finite nonnegative completed-session share volume
        features: mapping with exactly feature_names
```

`close_at` is the decision cutoff, at most four hours after the actual session
close and on the same UTC date. Each feature's availability must be at or after
its observation and no later than that cutoff. The subsequent session's open is
the earliest simulated execution. Current-session volume never limits an order
at that same session's open: the kernel uses prior completed-session volume.

The [existing factor-panel exporter](REVIEWED_TRAINING.md) can now add
opening marks, share volume, sectors and prior-known universe evidence to
a separate replay dataset. Already prepared reviewed panels remain supported.

### Prepare a replay panel from the Gateway

Use only local HF regular-session 5-minute partitions with strict NYSE
calendar factors. Adjusted SQLite closes cannot provide an execution open.
This route accepts 2–20 securities, 2–260 NYSE sessions and 1–16 registered
features. The example dates and identifiers below describe the request
format. Replace every example with the actual reviewed scope.

Run the existing offline structural check after maintaining the selected
months. The output includes an `evidence_id` covering factor, bar, metadata
and lookback hashes. A changed source requires a fresh preflight and review.

```sh
python -m atlaspm.data.unified_pipeline factor-preflight --start-month 2020-01 --end-month 2020-01
```

Prepare `local_data/review/replay-scope.json` with the first and last actual
session dates. Reference the independent documentation of rights and
unadjusted execution prices. Only attest reviewed rights when established.

```json
{
  "start": "2020-01-02",
  "end": "2020-01-31",
  "data_origin": "external_data",
  "factor_lineage_id": "REPLACE_WITH_EXACT_PREFLIGHT_EVIDENCE_ID",
  "symbol_to_security_id": {"AAA": "conid:1", "BBB": "conid:2"},
  "sectors": {"conid:1": "Sector A", "conid:2": "Sector B"},
  "universe_known_at": "2019-12-31T19:00:00Z",
  "price_adjustment": "unadjusted",
  "volume_unit": "shares",
  "source_reference": "REPLACE_WITH_REVIEWED_PRICE_AND_LICENSE_RECORD",
  "backtest_rights_reviewed": true
}
```

Use the same availability CSV fields as training. Each timestamp must cover
the latest input used to compute that session's features and closing marks.
Prepare `local_data/review/export.json` and invoke the unified command.

```json
{
  "route": "backtest_panel",
  "source": "hf",
  "start": "2020-01-02",
  "end": "2020-01-31",
  "symbols": ["AAA", "BBB"],
  "features": ["intraday_return"],
  "availability_csv": "local_data/review/availability.csv",
  "backtest_scope": "local_data/review/replay-scope.json",
  "output": "local_data/review/replay.json"
}
```

```sh
atlaspm system research --file local_data/review/export.json
```

The exporter verifies fixed membership from the preceding UTC date of the
universe cutoff and again on each trading date. It recomputes stored factors
using the same algorithm, then reads exchange-calendar slots through the
Gateway in batches of 512. Each slot must cover five distinct minutes.
Opening and closing buckets require positive volume. The first bar provides
the open. Final price, total shares, counts and last timestamp must agree
with the factor partition. Gaps, fractional shares, out-of-order keys,
changed sources and explicit synthetic provenance on an external request
block publication.

The report preserves the original `UNVERIFIED_HF_RAW` metadata. Source
authenticity, the operator's price-basis statement, true availability,
coverage and legal rights still require independent review. The prepared
dataset has no authorization. Bind the scope file and the generated
`replay.lineage.json` in the signed evidence, for example as `data_rights`
and `quality_review` when the referenced records support those roles.
Supply the other four categories including the exact event assertions
below. A new export never replaces an existing file with different bytes.

Software fixtures must use `synthetic_fixture: true`,
`data_origin: "deterministic_test_fixture"`, and the single provider/source
`deterministic_test_fixture`. Fixture source tags cannot be submitted as external
market data. The software does not authenticate arbitrary provider names;
source authenticity remains the independent reviewer's responsibility.

## Configuration and evidence

A minimal configuration is:

```json
{"score_feature": "mom_5d", "top_k": 2}
```

The request expands and hashes all defaults: initial cash $100,000, 5 bps fee,
5 bps slippage, 10% cash reserve, rebalance every 5 sessions, settlement after
1 session, and descending factor score. Equal scores break ties by typed
security ID. Simulated fills use a 1% prior-volume cap, full requested fill
fraction subject to liquidity/cash caps, and 50 bps impact at full participation.
Risk limits are 25% drawdown, gross leverage 1, 20% equity shock and 25% stress
loss. Each cash buy is bounded against current equity and gross exposure after
all earlier child fills, including its actual fee, slippage and impact. Quantity
is reduced before recording a fill if the gross, stress or known-cost drawdown limit would be crossed;
protective sales remain available. Position exits use a 10% stop, 30% take profit and 20-session maximum hold.
A closed position cannot reenter within the same replay. Risk halts and partially
filled exits follow the existing replay logic. Final open positions are marked;
there is no assumed end-of-sample liquidation.

Supported scalar overrides are `initial_cash`, `fee_bps`, `slippage_bps`,
`cash_reserve`, `top_k`, `rebalance_sessions`, `settlement_sessions`, and
`score_direction` (`1` or `-1`). `risk_policy`, `execution_policy`, and
`position_lifecycle` overrides must provide every field shown by the normalized
request; unknown fields and unsupported policies fail closed.

An evidence mapping JSON must contain these six paths:

- `data_rights`: rights to use this exact data for historical replay and retain results.
- `point_in_time`: source availability receipts, revisions and causal factor derivation.
- `security_identity`: dated listing IDs and the prior-known fixed universe.
- `corporate_actions`: exact-interval, exact-universe no-event coverage.
- `delistings`: exact-interval, exact-universe no-event coverage and universe selection review.
- `quality_review`: completeness, prices, volume, anomalies and reconciliation.

Corporate-action and delisting evidence must additionally use this strict JSON
shape (replace the role and supply the actual reviewed scope):

```json
{
  "role": "corporate_actions",
  "start": "2024-01-02",
  "end": "2024-01-31",
  "security_ids": ["conid:123", "conid:456"],
  "assertion": "no_events_in_exact_scope",
  "events": [],
  "source_reference": "Evidence reference identifying the independently checked coverage"
}
```

Both endpoints and the sorted identity list must exactly match the dataset.
Any event, incomplete coverage or missing source reference rejects the request.
This declaration is not self-authenticating certification: the separate reviewer
must verify the referenced evidence. Do not remove actual events to satisfy the
schema; select a genuinely event-free scope or use a future adapter that accounts
for those events. Each evidence artifact is bounded to 16 MiB.

## Review and run

The workflow uses the same existing research SQLite registry as training.
Requests/reviews use its existing tables; completed backtests are registered as
`experiment` records. The backtest schema, purpose and signing root are separate.
Set `ATLASPM_BACKTEST_REVIEWER` and a reviewer-controlled 64-character lowercase
hex `ATLASPM_BACKTEST_REVIEW_KEY` only in the intended reviewer/verifier
processes. The application configures neither value and never self-approves.
The requester and reviewer identities must differ.

```sh
python -m atlaspm.research.reviewed_backtest request \
  --dataset local_data/review/replay.json \
  --config local_data/review/replay-config.json \
  --evidence local_data/review/replay-evidence.json \
  --requester researcher

python -m atlaspm.research.reviewed_backtest review-template REQUEST_ID \
  --reviewer independent-reviewer --decision APPROVE \
  --reason "Verified exact historical replay rights, scope and evidence" \
  --valid-days 7 > local_data/review/backtest-review.json

# The independently authorized reviewer inspects the request and evidence,
# then explicitly signs this exact review in their controlled environment.
python -m atlaspm.research.reviewed_backtest sign-review \
  --review local_data/review/backtest-review.json \
  > local_data/review/backtest-signature.json

python -m atlaspm.research.reviewed_backtest record-review \
  --review local_data/review/backtest-review.json \
  --signature-file local_data/review/backtest-signature.json

python -m atlaspm.research.reviewed_backtest status REQUEST_ID
python -m atlaspm.cli system backtest --request-id REQUEST_ID \
  --output local_data/review/backtest-report.json
```

For a nondefault registry, pass `--registry local_data/...sqlite3` before the
module's action, and use the same registry for `system backtest`. The dedicated
`run REQUEST_ID` action invokes the same runner without workstation configuration.
`system backtest` respects the existing operator pause control and rejects
`--synthetic`, `--exploratory` or `--file` overrides when a request ID is supplied.

Approval binds original and parsed dataset hashes, normalized configuration,
evidence hashes, replay/admission/registry/contract/risk/execution code hashes,
and relevant installed dependency versions. Every run verifies signature chain,
expiry, revocation, scope and content before computation and before returning a
result. Publication rechecks permission under the SQLite write transaction.
Changing inputs or code requires a new reviewed request. Exact retries reuse
the content-addressed result. Approval expires within 30 days. Use a signed
`REVOKE` review to close the request; a revoked request cannot be reapproved.
Previously saved reports are historical records, not proof of active permission.

The HMAC signature establishes local operator authority, not vendor authenticity,
nonrepudiation, financial validation or isolation from a malicious user who can
read the verifier's secret or alter local code. Keep reviewer authority separate
from research workers at the OS/process level, as with reviewed training.
A successful report's `formal_backtest_authorized` describes only this exact
reviewed research run. It does not claim profitable alpha, unbiased strategy
selection, complete corporate-action support or production readiness.
