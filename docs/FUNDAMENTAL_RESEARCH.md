# Deterministic fundamental research

`atlaspm.research.alpha_fundamentals` extends the existing SEC history reader;
it does not add a second data warehouse, AI decision maker or trade route.
The scheduled `once()` source now sends numeric research into the existing
`alpha_inbox`. The AI receives computed facts and explicit unavailable reasons.
It never supplies prices, share counts, forecasts or accounting arithmetic.
Unchanged statements renew at most once per UTC ordinal-week bucket rather
than once per poll. Valuation-bearing inbox records expire no later than the
five-day price freshness boundary; accounting-only records retain a 30-day TTL.

## Run

The following commands use the installed `atlaspm` package. On Windows, replace
`python` with the virtual environment's Python executable if necessary.

```sh
# Existing local CompanyFacts JSON: offline, explicitly unverified.
python -m atlaspm.research.alpha_fundamentals --companyfacts local_data/companyfacts.json --symbol AAA --cik 0000000001 --as-of 2025-05-02T12:00:00+00:00 --output local_data/fundamentals.json

# Current official SEC fetch. Gateway SEC identity/rate policies still apply.
python -m atlaspm.research.alpha_fundamentals --fetch-sec --symbol AAA --cik 0000000001 --valuation local_data/valuation.json --output local_data/current-fundamentals.json

# Add --ingest only when current SEC evidence should enter the local AI inbox.
# Optional --peers and --history accept reviewed JSON arrays described below.
```

`AAA`/CIK `0000000001` above are placeholders; use an actually reviewed issuer
mapping. `--fetch-sec` uses the real gateway receipt timestamp. Local files
require `--as-of` and cannot use `--ingest`, preventing fixture or unverified
file contents from being relabeled as official SEC ingestion. The output is
created exclusively: an existing output file is not overwritten.

The local file report includes selected facts and their accession/date lineage.
The online/inbox report includes the gateway response SHA-256, input facts hash,
filing lineage and numerical results. No mode certifies data, permits model
training, starts a formal backtest, places orders or enables live execution.

## Fiscal periods and restatements

The SEC CompanyFacts API aggregates standard-taxonomy facts across filings.
It is not a certified historical archive. SEC warns that fiscal periods can
vary and calendar frames need not have identical start/end dates. This reader
uses exact reported start/end dates, not frame or fiscal-year labels.
See [SEC API documentation](https://www.sec.gov/search-filings/edgar-application-programming-interfaces).

For each concept, unit and exact period, select the latest filing date strictly
before the cutoff's UTC date. Same-day facts are excluded because a filing date
alone does not establish intraday availability. Later amendments cannot affect
earlier cutoffs. Conflicting values on the same latest filing date are rejected.
A deterministic accession resolves equal-date, equal-value duplicate records.

Duration bands are inclusive: quarter 70–110 days, annual 350–380 days. Six- and
nine-month YTD statements are not treated as quarters. TTM uses either:

- a reported annual period;
- four exactly adjacent quarters covering 350–380 days;
- previous annual + current YTD − comparative prior-year YTD. Current and
  comparative YTD must have the same accession; annual end and current YTD start
  must be adjacent; comparable durations may differ by at most seven days.

Conflicting constructions for the same TTM period make that period unavailable.
No missing quarter, reporting value, debt component or zero balance is invented.
The implementation retains 1,200 days of eligible history for prior periods and
opening balances, limits each concept to 20,000 source observations and 512
exact periods, and does not designate statements older than 550 days as current.
Duration-based ratios require identical contributing filing/period signatures.

## Metric definitions

Every metric has `status: AVAILABLE` and a finite `value`, or
`status: UNAVAILABLE` with a reason. Negative earnings are preserved in margins
and returns; ratios requiring a positive denominator are unavailable when that
denominator is nonpositive. Quarterly returns on capital and valuation ratios
using quarterly income are not silently annualized.

| Metric | Implemented convention and required inputs |
| --- | --- |
| Gross margin | Gross profit / revenue; gross profit may be revenue − reported cost of revenue |
| Operating/net margin | Operating income/net income divided by same-period revenue |
| FCF | Operating cash flow − nonnegative cash PP&E capex |
| Earnings quality | CFO/net income and (net income − CFO)/average assets |
| ROE / ROA | Annual or TTM net income / average exact opening and closing equity/assets |
| ROIC accounting proxy | Operating income × (1 − effective tax rate) / average (debt + equity − cash); tax expense / positive pretax income must lie in [0, 1] |
| Financial leverage | Complete debt/equity, liabilities/assets, debt/annual-or-TTM EBITDA |
| Debt coverage | Operating income/interest expense; CFO/complete debt |
| Liquidity | Current assets/current liabilities; cash/current liabilities |
| Growth | Current/prior comparable annual, quarter or TTM amount − 1; prior amount must be positive; year separation 350–380 days, duration difference ≤7 days |
| PE / PB / PS | Reviewed common-equity market cap / net income, closing equity or annual/TTM revenue |
| FCF yield | Annual/TTM FCF / reviewed common-equity market cap |
| EV/Sales, EV/EBITDA | Reviewed full EV / annual/TTM revenue or (operating income + reported D&A) |
| Forward PE | Reviewed unadjusted price / reviewed positive next-twelve-month diluted EPS forecast |

Complete reported debt requires explicit current long-term debt, noncurrent
long-term debt and short-term borrowings. A missing component is not zero.
This conservative definition may exclude issuers with other taxonomies or
lease presentations; it does not purport to calculate a broker financing balance.
EV uses separately reviewed total debt, cash, preferred equity and noncontrolling
interest so omitted financing claims cannot silently disappear.

CFO less PP&E capex is a descriptive cash-flow measure, not a claim to compute
FCFF, FCFE or an intrinsic valuation. These measures need additional financing
and accounting adjustments; see [CFA free-cash-flow valuation discussion](https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/free-cash-flow-valuation).
ROIC is explicitly an accounting proxy; it does not normalize unusual taxes,
capitalize R&D or leases, or establish an issuer's economic cost of capital.

## Reviewed valuation input

This example is synthetic and illustrates the schema. Replace values and source
references with reviewed evidence; review flags are operator attestations, not
independent data certification. The identity must match `--symbol` and `--cik`.
All monetary values are USD. PE/PB require a reviewed common-equity-only issuer
basis; unsupported preferred/multiple non-equivalent share structures are rejected.

```json
{
  "symbol": "AAA", "cik": "0000000001", "security_id": "SYN:AAA",
  "currency": "USD", "identity_reviewed": true,
  "identity_source_ref": "fixture-identity", "common_equity_only": true,
  "price": {
    "value": 20, "as_of": "2025-05-01T20:00:00+00:00",
    "source_ref": "fixture-price", "reviewed": true, "basis": "unadjusted"
  },
  "shares": {
    "value": 10, "as_of": "2025-04-30T20:00:00+00:00",
    "source_ref": "fixture-shares", "reviewed": true,
    "corporate_actions_reviewed": true, "all_common_classes_equivalent": true
  },
  "enterprise": {
    "debt": 100, "cash": 60, "preferred_equity": 0,
    "noncontrolling_interest": 0, "as_of": "2025-03-31T20:00:00+00:00",
    "source_ref": "fixture-enterprise", "reviewed": true
  },
  "forward_eps": {
    "value": 5, "as_of": "2025-05-01T20:00:00+00:00",
    "source_ref": "fixture-forecast", "reviewed": true,
    "security_id": "SYN:AAA", "currency": "USD", "basis": "diluted",
    "period_start": "2025-05-02", "period_end": "2026-05-01"
  },
  "industry": {
    "classification": "fixture-sector", "as_of": "2025-01-01T00:00:00+00:00",
    "source_ref": "fixture-sector-map", "reviewed": true
  }
}
```

`enterprise`, `forward_eps`, and `industry` are optional; their absence produces
explicit unavailable EV multiples, forward PE, or industry comparisons.
Prices must be no more than five days old, shares no more than 120 days old and
not newer than the price, enterprise evidence no more than 180 days old, and
forecasts no more than 90 days old. Future timestamps are rejected. The forecast
must cover a 350–380-day period beginning within 31 days after the cutoff.
Adjusted prices and unreviewed corporate-action/share-class mappings are rejected.

## Industry and historical comparisons

`--peers` and `--history` contain arrays of this schema:

```json
[{
  "symbol": "BBB", "cik": "0000000002", "industry": "fixture-sector",
  "industry_as_of": "2025-01-01T00:00:00+00:00",
  "as_of": "2025-05-01T20:00:00+00:00", "reviewed": true,
  "source_ref": "fixture-reviewed-report", "currency": "USD",
  "basis": "ttm_common_equity", "metrics": {"pe": 15, "pb": 2},
  "valuation_inputs_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}]
```

Supported comparison metrics: PE, PB, PS, EV/Sales, EV/EBITDA and FCF yield.
Each row needs a reviewed source reference and input hash. Peers require at
least three distinct other issuers in the reviewed industry, with valuations
no more than 31 days old. History requires the same symbol/CIK and at least 20
distinct historical days strictly before the cutoff. No future industry
classification is allowed. Values use the same USD/TTM/common-equity convention.
Results report the median, relative difference from the peer median, and
midrank percentile `(below + 0.5 × equal) / n`. Nonpositive valuation multiples
are excluded; negative FCF yields remain valid. Insufficient observations are
unavailable rather than filled using a current universe or inferred history.

## Explicit boundaries

Supported software paths now cover the requested fundamental metric families,
but calculation requires suitable, comparable input evidence. IFRS/custom XBRL
concepts, economically adjusted NOPAT/capital, insolvency prediction models,
preferred/multiple non-equivalent share-class valuation, automated independent
forecast/industry certification and full intraday SEC acceptance-time mapping
remain outside this implementation. The SEC history pipeline and certification
controls continue to own formal data admission. These are research descriptors,
not claims of investment profitability or issuer creditworthiness.
