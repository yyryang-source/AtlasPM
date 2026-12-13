# Passive limit full-fill probability diagnostics

`atlaspm.research.passive_fill` estimates the historical proportion of
submitted passive limit orders that filled their **entire requested quantity
within a fixed horizon**. It supplies a two-sided 95% Wilson interval and
checks the fitted rate on a later, separate time window. This is a small
descriptive cohort estimator, not a queue model, exchange simulator or
execution permission. It never alters matching, inventory, cash or orders.

The existing `order_algorithms.match_execution_order` continues to model
only its conservative synthetic taker fills. Its `fill_probability` remains
`None`. The new result is a separate optional diagnostic; an unavailable
estimate is never replaced with zero, one, a guessed fill or an LLM number.

## Scope and statistical method

The history and query must agree exactly on typed instrument identity,
symbol, four-character venue identifier, USD and the protocol
`unchanged_passive_until_horizon`. Synthetic histories require
`security_id: SYN:<symbol>`; operator-reviewed histories require `conid:`
or `ISIN:`. These origins cannot be pooled or relabeled by a request.

Within that scope, matching requires the same side, explicitly supplied
regime, whole-share quantity, horizon (1–3,600 seconds), tick size, initial
spread in ticks, and passive price distance from the same-side touch.
A buy must be at or behind the bid, a sell at or behind the ask. Prices
must lie on the tick grid. Inside-spread and marketable submissions are
outside this version. No instrument or venue similarity is inferred.

Every retained order contributes to the denominator. Full fills are
successes; partial fills, zero fills and terminal rejects are failures.
The outcome observation must cover **exactly** the complete horizon,
including for orders that filled or were rejected early. Later fills
cannot be included in this quantity. Early cancellations/amendments and
incomplete observations make the report unavailable instead of silently
removing failures or treating censored orders as no-fills. A future
extension would need a separately defined cancellation/survival model.

The estimate is `training_full_fills / training_submitted_orders`.
For `p = k/n` and `z = 1.95996398454`, the Wilson center and half-width are
`(p + z²/(2n))/(1 + z²/n)` and
`z * sqrt(p(1-p)/n + z²/(4n²))/(1 + z²/n)` respectively. The interval
does not collapse at zero or all successes
([NIST confidence intervals](https://itl.nist.gov/div898/handbook/prc/section2/prc241.htm)).

Training needs at least 100 matching complete orders, later validation at
least 50. To avoid treating dense order bursts as independent evidence,
this bounded version refuses more than one matched order per UTC date
across these windows; it does not pick a favorable representative. Daily
separation does not prove independence or stationary probabilities.
The interval assumes a comparable Bernoulli cohort; no time-series or
cluster-robust coverage guarantee is claimed.

Validation compares its empirical rate to the unchanged training estimate.
The two Wilson intervals must overlap and the absolute rate difference
must be at most 0.15. These are fixed diagnostic acceptance rules, not a
proof of calibration. The report also gives the held-out Brier score.
Validation never refits the rate. Insufficient samples, stale validation
(over 30 days before the query) or failed validation yield `UNAVAILABLE`
with `fill_probability: null`. The complete lookback is bounded to 730 days.

## Exact input contracts

All inputs and the output remain under gitignored `local_data/`. No data
is downloaded and no history store is created. History is at most 16 MiB
and 10,000 rows; request/review/leg files at most 1 MiB each. The optional
existing OMS report is at most 16 MiB. JSON duplicate keys are rejected.

The history envelope has exactly these fields:

```json
{
  "schema":"atlaspm_passive_fill_v1", "origin":"operator_reviewed",
  "scope":{
    "security_id":"conid:123", "identifier":"AAA", "venue":"XNAS",
    "currency":"USD", "protocol":"unchanged_passive_until_horizon"
  },
  "scope_known_at":"2025-12-31T00:00:00Z",
  "coverage_start_at":"2026-01-01T00:00:00Z",
  "coverage_end_at":"2026-09-30T23:59:59Z",
  "orders":[]
}
```

`orders` must contain actual submitted outcomes, not only executions or
candidate orders. Each row has exactly these fields (one illustrative row;
not a sufficient dataset):

```json
{
  "order_id":"source-order-1", "submitted_at":"2026-01-02T15:00:00Z",
  "side":"BUY", "regime":"normal",
  "regime_available_at":"2026-01-02T14:59:00Z",
  "horizon_seconds":600, "quantity":100,
  "limit_price":100.00, "tick_size":0.01, "bid":100.00, "ask":100.01,
  "quote_at":"2026-01-02T15:00:00Z",
  "quote_available_at":"2026-01-02T15:00:00Z",
  "observed_until":"2026-01-02T15:10:00Z",
  "available_at":"2026-01-02T15:10:01Z",
  "filled_quantity":0, "terminal_status":"EXPIRED",
  "amended_or_canceled":false, "source_ref":"Actual source order and complete observation reference"
}
```

The initial quote must have been available at submission and no more than
five seconds old. Regime must also have been available at submission.
`observed_until` equals `submitted_at + horizon_seconds` and precedes
outcome `available_at`; all observations and publication times must be
inside the reviewed coverage, which ends no later than the query cutoff.
IDs are unique. `FILLED` requires full quantity, `REJECTED` zero quantity,
and `EXPIRED` less than the full quantity.

The request contains exactly:

```json
{
  "schema":"atlaspm_passive_fill_v1", "origin":"operator_reviewed",
  "scope":{
    "security_id":"conid:123", "identifier":"AAA", "venue":"XNAS",
    "currency":"USD", "protocol":"unchanged_passive_until_horizon"
  },
  "as_of":"2026-10-01T15:00:00Z",
  "training_start_at":"2026-01-01T00:00:00Z",
  "training_end_at":"2026-06-01T00:00:00Z",
  "validation_start_at":"2026-06-01T00:00:00Z",
  "validation_end_at":"2026-09-30T23:59:59Z",
  "query":{
    "submitted_at":"2026-10-01T15:00:00Z", "side":"BUY", "regime":"normal",
    "regime_available_at":"2026-10-01T14:59:00Z",
    "horizon_seconds":600, "quantity":100,
    "limit_price":100.00, "tick_size":0.01, "bid":100.00, "ask":100.01,
    "quote_at":"2026-10-01T15:00:00Z", "quote_available_at":"2026-10-01T15:00:00Z"
  }
}
```

Training must end before or at validation start; validation ends strictly
before query submission, which equals `as_of`. An order enters a window
only if submission and **outcome availability** both fit inside it. Late
training labels and cross-boundary orders are counted as excluded, never
borrowed from validation. The code checks temporal separation; it cannot
prove the operator selected or preregistered these windows before seeing
their outcomes (`out_of_sample_split_precommitted: false`).

Review requires exactly the following fields, binding the SHA-256 of the
actual history file bytes, including its scope and coverage claims:

```json
{
  "schema":"atlaspm_passive_fill_v1", "origin":"operator_reviewed",
  "history_sha256":"<SHA-256 of history file bytes>",
  "reviewed_at":"2026-10-01T14:59:00Z", "reviewer":"local-reviewer",
  "rights_reviewed":true, "complete_submitted_cohort_reviewed":true,
  "source_ref":"Actual provenance, rights and complete submission-ledger review reference"
}
```

This attests to including submitted failures and source completeness.
Review time must be at or after coverage end and no later than the query.
Hashes and attestations do not authenticate providers or independently
verify the completeness of an export. Those flags remain false. Synthetic
fixture data requires `origin: synthetic` consistently in all three files
and a synthetic identity; fixture results do not validate real fill rates.

## Callable path and existing OMS report join

```sh
python -m atlaspm.research.passive_fill \
  --request local_data/fill-request.json \
  --history local_data/submitted-orders.json \
  --review local_data/submitted-orders-review.json \
  --output local_data/fill-diagnostic.json
```

Omit history/review to obtain a structured unavailable diagnostic with
`fill_probability: null`. Invalid inputs produce a structured unavailable
CLI result and exit code 2. Outputs cannot overwrite existing files.
The Python APIs are `estimate`, `review_files` and `attach_to_simulation`.

For an existing synthetic OMS report, add both
`--simulation local_data/oms-report.json` and
`--leg local_data/exact-approved-leg.json`. The join validates the existing
unsigned audit chain, requires the same `LIMIT` order, side, quantity,
limit, execution window and submission time, and checks the initial
matched quote against the query. Amended/canceled orders are refused.
Operator-reviewed real identities cannot be attached to a synthetic OMS
run. The existing OMS has no authenticated venue/regime fields; the join
labels their association explicitly as operator supplied.

The resulting document contains the unchanged `simulation_report`, its
digest, and a separate `passive_fill_diagnostics` row keyed by `leg_id`.
The original fills, accounting, audit chain, risk results and default
`fill_probability: null` fields remain unchanged. This path consumes the
actual existing simulator report without rerunning or copying its matcher.

## Validation

`python -m unittest tests.research.test_passive_fill -v` exercises actual
existing OMS replay and a real module CLI subprocess, in addition to
independent numeric values, OOS failure, incomplete horizons, late-label
purging, denominator preservation, exact matching, origin/hash checks,
noncollapsed intervals, report integrity and no-overwrite behavior. All
histories in these tests are explicitly deterministic synthetic fixtures.
