# Bounded industry research

`atlaspm.research.industry_research.review` reads the existing Data Gateway's
`equity_daily` SQLite observations and dated local classification evidence.
The unified `system research` entry invokes it through `local_specialists`,
route `industry`. It computes descriptive research locally; it never fetches
provider data, runs an independent decision AI, creates an alpha candidate,
admits a model, or submits an order.

## Inputs and review

The supported scope is 4–32 explicitly identified USD stocks on the NYSE
session calendar, at most 366 calendar days and 253 price sessions. This
requires a single reviewed classification scheme and level. Labels are
supplied by the operator; the module has no licensed GICS feed and does not
infer a company's industry from its name. GICS itself has multiple levels
and periodically reviewed classifications, making a dated, consistent level
necessary ([MSCI GICS](https://www.msci.com/indexes/index-resources/gics)).

The existing local price store must contain every requested stock on every
session. Missing prices, mixed providers for a stock, identity changes,
unmapped history, and overlapping classification intervals fail closed.
There is no removal of missing constituents, forward-fill, new listing
admission, ticker remapping, or delisting-return model. Suspensions, actions
and adjusted-price revisions need source review; complete rows alone do not
establish valid economic returns. The operator must verify that the exact
adjusted-price vintage was actually available at the historical cutoffs.
`point_in_time_verified`, `source_authenticity_verified` and
`historical_security_identity_verified` remain false: timestamp and hash
checks cannot independently authenticate supplier claims.

All files must be under gitignored `local_data/`. Classification input is
bounded to 4 MiB and 1,000 rows, with these exact CSV columns:

```csv
symbol,industry,start_date,end_date,security_id,available_at
AAA,Technology,2019-01-01,,conid:1,2018-12-01T00:00:00Z
```

Dates are inclusive; empty `end_date` is open-ended. `security_id` must be
a typed `conid:` or `ISIN:` identifier. `available_at` must be no later than
each applicable historical session close. A new classification effective
on a session is first used for the following close-to-close return.

Price availability reuses the reviewed-export CSV contract:

```csv
symbol,trade_date,observed_at,available_at,decision_at
AAA,2020-01-02,2020-01-02T21:00:00Z,2020-01-02T21:01:00Z,2020-01-02T21:02:00Z
```

Each stock/session needs exactly one row. `observed_at` equals the calendar's
actual close; `observed_at <= available_at <= decision_at <= as_of`, and the
decision remains on the session's UTC date. These are evidence supplied by
the operator, never timestamps inferred from a file modification time.

First run with `evidence: null`. If the raw data is structurally complete,
the report returns `UNAVAILABLE` with
`EXACT_PRICE_VINTAGE_AND_IDENTITY_REVIEW_REQUIRED` and `observed_evidence`:
SHA-256 of the exact selected price rows including provider, the
classification CSV bytes, and the availability CSV bytes. After reviewing
their provenance, rights, historical identities and adjusted-price vintage,
supply a bounded 1 MiB JSON evidence file with these exact fields:

```json
{
  "schema": "atlaspm_industry_research_v1",
  "price_rows_sha256": "<observed price rows hash>",
  "classification_sha256": "<observed classification hash>",
  "availability_sha256": "<observed availability hash>",
  "universe_known_at": "2019-01-01T00:00:00Z",
  "identity": {"AAA":"conid:1","BBB":"conid:2","CCC":"conid:3","DDD":"conid:4"},
  "price_basis": "point_in_time_adjusted_close",
  "rights_reviewed": true,
  "pit_reviewed": true,
  "source_ref": "Reference to the actual dated review and source vintage",
  "data_origin": "external_data",
  "universe_scope": {
    "asset_type":"stock", "currency":"USD", "calendar":"XNYS",
    "classification_scheme":"Operator's actual taxonomy and single level"
  }
}
```

The universe must have been known before the first session opened. Identity
must map all requested stocks one-to-one. Fixture sources require
`data_origin: deterministic_test_fixture` and cannot be relabeled external.
The evidence file's own hash binds its identity and scope declarations in
the final report. Every calculation uses captured bounded file bytes and
the selected Gateway rows; the hashes must match on each invocation.

## Unified entry

This route needs the `calendar` extra (`pandas_market_calendars`) for the
actual NYSE schedule and the `lake` extra (`duckdb`) for existing factor V3
normalization. Install with `pip install -e '.[calendar,lake]'` in the
project environment. A missing dependency produces an inner `UNAVAILABLE`
report naming the module and this install command, without a traceback.

Save this request as `local_data/industry-request.json`, adapting the dates
and paths to reviewed data already in the existing market database:

```json
{
  "route":"local_specialists",
  "as_of":"2020-04-30T22:00:00Z",
  "tasks":[{
    "route":"industry",
    "params":{
      "start":"2020-01-02", "end":"2020-04-30",
      "symbols":["AAA","BBB","CCC","DDD"],
      "industry_csv":"local_data/industry.csv",
      "availability_csv":"local_data/availability.csv",
      "evidence":"local_data/industry-evidence.json",
      "portfolio":null
    }
  }]
}
```

```sh
atlaspm system research --config local_data/atlaspm.toml --file local_data/industry-request.json
```

All seven `params` fields are required, including explicit `null` when
review evidence or portfolio weights are unavailable. A task's
`LOCAL_REVIEW_COMPLETED` means the function ran; inspect its inner report's
`status` and per-metric availability. Invalid schemas produce a blocked
task. Missing evidence produces an explicit `UNAVAILABLE` report.

`price_move`, `position_risk` and `index_change` local event bindings can
associate the task with a stock. The existing `specialist_decision_receipt`
and `joint_specialist_review` then require the symbol and typed identity to
match the evidence manifest and at least one available industry return.
The central research contract records category `industry` with `NO_TRADE`,
zero eligible numeric forecasts and no execution permission. Unavailable
reports, wrong identities, ETFs and options create no industry coverage.
There is no automatic binding, alpha-inbox insertion or paid fallback.

## Calculations and limits

For session `t`, the stock return is `P[t]/P[t-1] - 1`. An industry's
return is the arithmetic mean over the members classified in that industry
at the **prior close**; at least two members are required each day. The
entire declared universe remains fixed. Industry membership may change
only through its supplied dated classifications. These are daily
equal-weight descriptive baskets, with no transaction costs or market-cap
weights; equal weighting differs from capitalization weighting
([S&P index mathematics](https://www.spglobal.com/spdji/en/methodology/article/index-mathematics-methodology/)).
They are not published provider indexes or executable strategy returns.

| Output | Definition / unavailable condition |
| --- | --- |
| 5/21/63-session strength | Product of daily `(1 + industry_return)` minus one; requires every interval and at least two members throughout |
| Relative strength | Industry growth factor divided by the declared universe's daily equal-weight growth factor, minus one; no external benchmark is invented |
| 21-session volatility | Sample standard deviation of daily industry returns times `sqrt(252)`; a convention, not a volatility forecast |
| Breadth | Fraction of current members with positive latest daily return; requires at least two current members |
| Rotation | Rank improvement between two nonoverlapping 21-session windows, restricted to industries complete in both; minimum two comparable industries; competition ties have ranks `1,1,3` |
| Industry-neutral momentum | Existing factor V3's 1% cross-sectional winsorization, current-industry demeaning and cross-sectional sample z-score of stock 21-session momentum; groups below two, total usable below four or zero residual variance are unavailable |
| Capital flows | Always `UNAVAILABLE`: no observed fund creation/redemption or holdings-flow evidence in this dataset |
| Volume-price flow proxy | Always `UNAVAILABLE`: this source has no volume or signed trade flow; price strength is never labeled money flow |

Strength and rotation are retrospective, not expected returns, calibrated
probabilities or evidence of future leadership. A tiny supplied universe
does not establish market-wide sector strength. Numerical underflow and
nonfinite relative returns receive explicit unavailable reasons.

Optional `portfolio` is an exact object containing `as_of`, `weights`
(typed security ID to nonnegative account equity weight), `cash_weight`,
`industry_limit` (positive and at most one), `equity_only: true`,
`reviewed: true`, and a nonempty `source_ref` of 8–1,000 characters. It is
the operator's reviewed holdings/valuation snapshot, not a broker import.
Stock plus cash weights must sum to one. The snapshot must be no more
than 24 hours old at `as_of`, on the final classification date. Unmapped
holdings or stale/mismatched dates make concentration unavailable.

Account industry weights are summed without hiding cash. Risky-sleeve HHI
is `sum((industry_weight / total_stock_weight)^2)`; effective industry
count is its reciprocal. An all-cash snapshot reports no risky-sleeve
HHI, with an explicit reason. The largest account industry weight and
industries exceeding the operator's limit are observations only; they do
not satisfy or override the pretrade risk gate. Shorts, derivatives,
fund look-through, FX exposure and hierarchical sector aggregation are
outside this bounded contract.

## Validation

```sh
.venv/bin/python -m unittest discover -s tests/research -p test_industry_research.py -v
```

The suite uses marked deterministic stocks in an actual temporary market
SQLite database through the production Gateway, actual V3 neutralization,
and the unified CLI. It independently checks compounded returns, relative
strength, rotation, HHI, dated reclassification, missing-price refusal,
late classifications, hash changes, identity/scope/rights bounds and
central `NO_TRADE` behavior. No real-market performance or licensed
classification availability is claimed by these fixture tests.
